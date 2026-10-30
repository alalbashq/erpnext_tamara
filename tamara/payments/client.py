"""Thin HTTP client for the Tamara API.

Branch on `TamaraAPIError.status_code` / `.error_type`, never on the message text.
Tamara's capture, refund and cancel calls carry no idempotency key: they are never repeated
automatically. After a timeout the order is read back to see whether the call went through.
"""

import json
import time

import frappe
import requests
from frappe import _
from frappe.utils import cint

from .utils import get_api_base_url, get_api_token, get_settings, is_sandbox

DEFAULT_TIMEOUT = 30
MAX_RETRIES = 2
MAX_RETRY_WAIT = 5  # seconds
SERVER_ERRORS = (500, 502, 503, 504)


class TamaraAPIError(frappe.ValidationError):
	def __init__(self, message, status_code=None, error_type=None, response=None):
		super().__init__(message)
		self.status_code = status_code
		self.error_type = error_type
		self.response = response or {}

	@property
	def is_connection_error(self):
		return self.error_type in ("timeout", "network")


class TamaraClient:
	def __init__(self, account=None):
		account = account or get_settings()
		settings = get_settings()
		if not is_sandbox(account) and not settings.get("go_live_approved"):
			frappe.throw(_("Tamara Production is not approved yet in Tamara Settings."))
		self.timeout = cint(settings.get("http_timeout")) or DEFAULT_TIMEOUT
		self.base_url = get_api_base_url(account)
		self._token = get_api_token(account)

	def _request(self, method, path, *, safe_to_retry=False, **kwargs):
		"""429 is always retried (nothing was processed). 5xx / network errors only for reads."""
		for attempt in range(MAX_RETRIES + 1):
			try:
				return self._send(method, path, **kwargs)
			except TamaraAPIError as e:
				retryable = e.status_code == 429 or (
					safe_to_retry and (e.status_code in SERVER_ERRORS or e.is_connection_error)
				)
				if not retryable or attempt == MAX_RETRIES:
					raise
				time.sleep(min(2**attempt, MAX_RETRY_WAIT))

	def _send(self, method, path, *, body=None, params=None, headers=None, timeout=None):
		headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json", **(headers or {})}
		data = None
		if body is not None:
			headers["Content-Type"] = "application/json"
			data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
		try:
			resp = requests.request(
				method, f"{self.base_url}{path}", data=data, params=params, headers=headers, timeout=timeout or self.timeout
			)
		except requests.Timeout:
			raise TamaraAPIError(_("Tamara did not respond in time."), error_type="timeout")
		except requests.RequestException:
			raise TamaraAPIError(_("Could not connect to Tamara."), error_type="network")

		try:
			payload = resp.json() if resp.content else {}
		except ValueError:
			payload = {"raw": resp.text[:2000]}

		if resp.status_code >= 400:
			payload = payload if isinstance(payload, dict) else {"raw": str(payload)[:2000]}
			detail = payload.get("message") or payload.get("errors") or payload.get("raw") or ""
			raise TamaraAPIError(
				_("Tamara API error {0}: {1}").format(resp.status_code, detail),
				status_code=resp.status_code,
				error_type=f"http_{resp.status_code}",
				response=payload,
			)
		return payload

	# Checkout
	def create_checkout(self, payload: dict) -> dict:
		return self._request("POST", "/checkout", body=payload)

	def create_instore_qr(self, payload: dict, device_id: str) -> dict:
		return self._request("POST", "/checkout/in-store", body=payload, headers={"X-Device-Id": device_id})

	def create_instore_sms(self, payload: dict) -> dict:
		return self._request("POST", "/checkout/in-store-session", body=payload)

	def void_session(self, checkout_id: str, order_id: str, store_code: str | None = None) -> dict:
		params = {"order_id": order_id}
		if store_code:
			params["store_code"] = store_code
		return self._request("POST", f"/checkout/{checkout_id}/void", params=params)

	def get_payment_types(self, country: str, currency: str | None = None):
		params = {"country": country, "currency": currency} if currency else {"country": country}
		return self._request("GET", "/checkout/payment-types", params=params, safe_to_retry=True)

	def check_eligibility(self, payload: dict, timeout_ms: int) -> dict:
		"""A single short try: the checkout page never waits on it."""
		return self._send("POST", "/pre-checkout/v1/eligibility", body=payload, timeout=timeout_ms / 1000)

	# Orders
	def get_order(self, order_id: str) -> dict:
		return self._request("GET", f"/orders/{order_id}", safe_to_retry=True)

	def get_order_by_reference(self, reference_id: str) -> dict:
		"""From Tamara's SDK; recovers an order whose creation response never reached us."""
		return self._request("GET", f"/merchants/orders/reference-id/{reference_id}", safe_to_retry=True)

	def authorise(self, order_id: str) -> dict:
		# Repeating it is harmless: an order that is already authorised is only refused.
		return self._request("POST", f"/orders/{order_id}/authorise", safe_to_retry=True)

	def update_reference_id(self, order_id: str, reference_id: str) -> dict:
		body = {"order_reference_id": reference_id}
		return self._request("PUT", f"/orders/{order_id}/reference-id", body=body, safe_to_retry=True)

	def cancel(self, order_id: str, payload: dict) -> dict:
		return self._request("POST", f"/orders/{order_id}/cancel", body=payload)

	# Payments
	def capture(self, payload: dict) -> dict:
		return self._request("POST", "/payments/capture", body=payload)

	def refund(self, order_id: str, amount: dict, comment: str, merchant_refund_id: str) -> dict:
		body = {"total_amount": amount, "comment": comment, "merchant_refund_id": merchant_refund_id}
		return self._request("POST", f"/payments/simplified-refund/{order_id}", body=body)

	# Webhooks
	def register_webhook(self, url: str, events: list) -> dict:
		return self._request("POST", "/webhooks", body=_webhook_body(url, events))

	def update_webhook(self, webhook_id: str, url: str, events: list) -> dict:
		return self._request("PUT", f"/webhooks/{webhook_id}", body=_webhook_body(url, events))


def _webhook_body(url: str, events: list) -> dict:
	return {"type": "order", "events": list(events), "url": url}
