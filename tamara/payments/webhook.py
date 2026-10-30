"""Tamara webhooks and order notifications.

- Authenticated by a JWT (HS256, signed with the merchant's Notification Token), sent both as
  `Authorization: Bearer <jwt>` and as `?tamaraToken=<jwt>`.
- Body: {order_id, order_reference_id, event_type | order_status, data}.
- Treated as notifications only (see events.py): the order is re-read from the API in a background job.
"""

import json

import frappe
import jwt

from . import events
from .utils import all_accounts, get_secret, get_settings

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

	return events.receive(data, raw, token, settings, _respond)
