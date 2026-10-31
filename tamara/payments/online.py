"""API for online checkouts (website, customer mobile apps).

`create_checkout` / `get_status` need a logged-in user who may see the order. Apps that create orders
server-side for guests should call `tamara.payments.service.start_session(...)` directly instead.
"""

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import flt

from . import service
from .client import TamaraAPIError, TamaraClient
from .payload import build_eligibility_payload
from .utils import (
	CHANNEL_APP,
	CHANNEL_ONLINE,
	PAYMENT_METHOD_NAME,
	SUPPORTED_CURRENCIES,
	get_int_setting,
	get_logo,
	get_settings,
	is_sandbox,
	tamara_lang,
)


def _check_access(doc):
	if frappe.session.user == "Guest":
		raise frappe.PermissionError(_("Please log in to pay with Tamara."))
	if frappe.has_permission(doc.doctype, "read", doc) or frappe.has_website_permission(doc):
		return
	raise frappe.PermissionError(_("Not permitted"))


@frappe.whitelist(allow_guest=True)
def get_config(lang: str | None = None):
	"""Public values for checkout pages. Never exposes the tokens."""
	settings = get_settings()
	enabled = bool(settings.get("enabled") and settings.get("enable_online"))
	lang = tamara_lang(lang)
	config = {"enabled": enabled, "lang": lang, "payment_method_name": PAYMENT_METHOD_NAME[lang]}
	if enabled:
		config.update(
			{
				"public_key": settings.get("public_key"),
				"logo": get_logo(settings),
				"currencies": SUPPORTED_CURRENCIES,
				"test_mode": is_sandbox(settings),
			}
		)
	return config


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=60, seconds=600)
def check_eligibility(amount: float, currency: str, phone: str | None = None, email: str | None = None):
	"""is_eligible false greys Tamara out. No answer in time is not a refusal: Tamara stays offered."""
	settings = get_settings()
	if not settings.get("enabled") or not settings.get("enable_online"):
		return {"available": False, "status": "disabled"}
	currency = (currency or "").upper()
	if currency not in SUPPORTED_CURRENCIES or flt(amount) <= 0:
		return {"available": False, "status": "unsupported"}
	timeout_ms = get_int_setting("eligibility_timeout_ms", 200, settings)
	try:
		result = TamaraClient(settings).check_eligibility(
			build_eligibility_payload(amount, currency, phone, email), timeout_ms
		)
	except TamaraAPIError as e:
		if not e.is_connection_error:
			service.log_api_error("Tamara eligibility check failed", e)
		return {"available": True, "status": "unknown"}
	eligible = result.get("is_eligible", True) is not False
	return {"available": eligible, "status": "eligible" if eligible else "not_eligible"}


@frappe.whitelist(methods=["POST"])
def create_checkout(
	reference_doctype: str,
	reference_name: str,
	lang: str | None = None,
	success_url: str | None = None,
	cancel_url: str | None = None,
	failure_url: str | None = None,
	source: str = "web",
):
	"""Create the checkout when the customer clicks "Place order". Open `checkout_url` in the same
	window (web) or a Custom Tab / ASWebAuthenticationSession (app)."""
	settings = get_settings()
	if not settings.get("enabled") or not settings.get("enable_online"):
		frappe.throw(_("Tamara online checkout is not enabled."))
	_check_access(frappe.get_doc(reference_doctype, reference_name))
	result = service.start_session(
		reference_doctype,
		reference_name,
		CHANNEL_APP if source == "app" else CHANNEL_ONLINE,
		lang=lang,
		return_urls={"success": success_url, "cancel": cancel_url, "failure": failure_url},
	)
	result.pop("qr_code", None)
	return result


@frappe.whitelist()
def get_status(order_id: str):
	"""Confirmed-by-backend status for apps and pages that poll after the checkout closes."""
	tp = service.get_tamara_payment(order_id)
	_check_access(frappe.get_doc(tp.reference_doctype, tp.reference_name))
	if service.compute_outcome(tp.status, tp.channel) == "pending":
		try:
			tp = service.sync_payment(tp.name, source="client")
		except TamaraAPIError as e:
			service.log_api_error("Tamara status check failed", e, {"tamara_payment": tp.name})
	result = service.summarize(tp)
	result.pop("qr_code", None)
	return result
