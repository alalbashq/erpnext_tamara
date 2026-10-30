"""Tamara webhooks and order notifications.

- Authenticated by a JWT (HS256, signed with the merchant's Notification Token), sent both as
  `Authorization: Bearer <jwt>` and as `?tamaraToken=<jwt>`.
- Body: {order_id, order_reference_id, event_type | order_status, data}.
- Treated as notifications only: the order is re-read from the API in a background job.
- Unknown order → 404 so Tamara retries; answer 200 fast otherwise.
"""

import hashlib
import json

import frappe
import jwt

from .utils import PAYMENT_DOCTYPE, account_for, all_accounts, dumps, get_secret, get_settings, normalize_status

WEBHOOK_PATH = "/api/method/tamara.payments.webhook.handle"
LEEWAY_SECONDS = 60
MAX_BODY_BYTES = 256 * 1024


def _respond(status_code: int, text: str):
	frappe.local.response["http_status_code"] = status_code
	return text


def is_valid_token(token: str | None, account) -> bool:
	secret = get_secret(account, "notification_token")
	if not token or not secret:
		return False
	try:
		jwt.decode(token, secret, algorithms=["HS256"], leeway=LEEWAY_SECONDS, options={"verify_aud": False})
	except jwt.InvalidTokenError:
		return False
	return True


def _bearer_token() -> str | None:
	parts = (frappe.get_request_header("Authorization") or "").split()
	return parts[1] if len(parts) == 2 and parts[0].lower() == "bearer" else None


def authenticate_webhook():
	"""auth_hooks. Frappe answers 401 to any bearer token it does not know, before the handler runs,
	and accepts only a non-Guest user here. So a request to this one path with a correctly signed
	token runs as Administrator; `handle` is all it can reach. Anything else is left for Frappe to refuse."""
	if frappe.request.path != WEBHOOK_PATH or frappe.request.method != "POST":
		return
	token = _bearer_token()
	if any(is_valid_token(token, account) for account in all_accounts()):
		frappe.set_user("Administrator")


def _token() -> str | None:
	return _bearer_token() or frappe.request.args.get("tamaraToken")


@frappe.whitelist(allow_guest=True, methods=["POST"])
def handle():
	settings = get_settings()
	token = _token()
	if not any(is_valid_token(token, account) for account in all_accounts(settings)):
		return _respond(401, "unauthorized")
	if not settings.get("enabled"):
		return _respond(503, "disabled")
	raw = frappe.request.get_data() or b"{}"
	if len(raw) > MAX_BODY_BYTES:
		return _respond(413, "too large")
	try:
		data = json.loads(raw)
	except ValueError:
		return _respond(400, "invalid json")
	if not isinstance(data, dict):
		return _respond(400, "invalid payload")

	order_id = data.get("order_id")
	event = normalize_status(data.get("event_type") or data.get("order_status"))
	fingerprint = hashlib.sha256(raw).hexdigest()
	if frappe.db.exists("Tamara Webhook Log", {"fingerprint": fingerprint, "processing_status": "Processed"}):
		return "ok"  # a repeat of an event already handled
	log = frappe.get_doc(
		{
			"doctype": "Tamara Webhook Log",
			"order_id": order_id,
			"event_type": event,
			"fingerprint": fingerprint,
			"payload": dumps(data),
			"processing_status": "Queued",
		}
	).insert(ignore_permissions=True)

	tamara_payment = order_id and frappe.db.get_value(PAYMENT_DOCTYPE, {"order_id": order_id}, "name")
	if not tamara_payment:
		log.db_set("processing_status", "Unknown Order", update_modified=False)
		frappe.db.commit()
		# Non-200 makes Tamara retry: the order may not be committed yet on our side.
		return _respond(404, "unknown order")

	# The token must be of the account that owns this order, not just of some account on this site.
	company = frappe.db.get_value(PAYMENT_DOCTYPE, tamara_payment, "company")
	if not is_valid_token(token, account_for(company, settings)):
		log.db_set("processing_status", "Failed", update_modified=False)
		frappe.db.commit()
		return _respond(401, "unauthorized")

	log.db_set("tamara_payment", tamara_payment, update_modified=False)
	frappe.enqueue(
		"tamara.payments.service.sync_payment_job",
		queue="short",
		tamara_payment=tamara_payment,
		webhook_log=log.name,
		enqueue_after_commit=True,
	)
	return "ok"
