"""Desk API (cashiers, sales users, accountants). Every method checks permissions."""

import frappe
from frappe import _
from frappe.utils import flt, format_datetime, get_datetime, now_datetime

from . import service
from .client import TamaraAPIError, TamaraClient
from .utils import (
	COUNTRY_BY_CURRENCY,
	NEW,
	PAYMENT_DOCTYPE,
	SETTINGS_DOCTYPE,
	WEBHOOK_EVENTS,
	get_secret,
	get_settings,
	get_webhook_url,
)

MANAGER_ROLES = ("System Manager", "Accounts Manager", "Tamara Manager")
STATUS_REFRESH_SECONDS = 3


def _check_reference(reference_doctype: str, reference_name: str, ptype: str = "read"):
	doc = frappe.get_doc(reference_doctype, reference_name)
	doc.check_permission(ptype)
	return doc


def _get_payment_for(tamara_payment: str, ptype: str = "read"):
	tp = service.get_tamara_payment(tamara_payment)
	_check_reference(tp.reference_doctype, tp.reference_name, ptype)
	return tp


def _only_managers():
	frappe.only_for(MANAGER_ROLES)


@frappe.whitelist(methods=["POST"])
def start_payment(
	reference_doctype: str,
	reference_name: str,
	phone: str | None = None,
	amount: float | str | None = None,
	lang: str | None = None,
):
	"""Start an in-store session: Tamara texts the customer a payment link, and the screen shows it as a QR."""
	_check_reference(reference_doctype, reference_name, "write")
	amount = None if amount in (None, "") else flt(amount)
	return service.start_session(reference_doctype, reference_name, amount=amount, phone=phone, lang=lang)


@frappe.whitelist()
def get_payment_status(tamara_payment: str, refresh: int = 1):
	tp = _get_payment_for(tamara_payment)
	stale = (
		not tp.last_synced_at
		or (now_datetime() - get_datetime(tp.last_synced_at)).total_seconds() >= STATUS_REFRESH_SECONDS
	)
	if int(refresh or 0) and stale and service.compute_outcome(tp.status) == "pending":
		try:
			tp = service.sync_payment(tp.name, source="status")
		except TamaraAPIError as e:
			service.log_api_error("Tamara status check failed", e, {"tamara_payment": tp.name})
	return service.summarize(tp)


@frappe.whitelist(methods=["POST"])
def cancel_payment(tamara_payment: str):
	tp = _get_payment_for(tamara_payment, "write")
	return service.summarize(service.cancel_session(tp.name))


@frappe.whitelist()
def get_reference_payments(reference_doctype: str, reference_name: str):
	_check_reference(reference_doctype, reference_name)
	return [
		service.summarize(frappe.get_doc(PAYMENT_DOCTYPE, row.name))
		for row in service.get_reference_payments(reference_doctype, reference_name)
	]


@frappe.whitelist()
def get_open_payment(reference_doctype: str, reference_name: str):
	"""The open session for a document, so a reopened screen can resume waiting."""
	_check_reference(reference_doctype, reference_name)
	name = frappe.db.get_value(
		PAYMENT_DOCTYPE,
		{"reference_doctype": reference_doctype, "reference_name": reference_name, "status": NEW},
		"name",
		order_by="creation desc",
	)
	return service.summarize(frappe.get_doc(PAYMENT_DOCTYPE, name)) if name else None


# Manager operations -------------------------------------------------------


@frappe.whitelist(methods=["POST"])
def sync_payment(tamara_payment: str):
	_only_managers()
	return service.summarize(service.sync_payment(tamara_payment, source="manual"))


@frappe.whitelist(methods=["POST"])
def capture_payment(tamara_payment: str):
	_only_managers()
	return service.summarize(service.capture_payment(tamara_payment))


@frappe.whitelist(methods=["POST"])
def cancel_order(tamara_payment: str):
	_only_managers()
	return service.summarize(service.cancel_order(tamara_payment))


@frappe.whitelist(methods=["POST"])
def refund_payment(
	tamara_payment: str | None = None,
	amount: float | str | None = None,
	reason: str | None = None,
	credit_note: str | None = None,
):
	"""Refund a captured order, optionally linked to a credit note (creates the refund Payment Entry)."""
	_only_managers()
	amount = None if amount in (None, "") else flt(amount)
	if credit_note:
		_check_reference("Sales Invoice", credit_note)
		tamara_payment = tamara_payment or service.find_payment_for_credit_note(credit_note)
		if not amount:
			note = frappe.db.get_value(
				"Sales Invoice", credit_note, ["rounded_total", "grand_total"], as_dict=True
			)
			amount = abs(flt(note.rounded_total) or flt(note.grand_total))
	if not tamara_payment:
		frappe.throw(_("Select the Tamara payment to refund."))
	return service.summarize(service.refund_payment(tamara_payment, amount, reason, credit_note))


# Settings ------------------------------------------------------------------


@frappe.whitelist(methods=["POST"])
def test_connection():
	"""Token, API, Notification Token, webhook registration and accounts (read-only at Tamara)."""
	_only_managers()
	settings = frappe.get_doc(SETTINGS_DOCTYPE)
	problems = []
	try:
		TamaraClient(settings).get_payment_types(COUNTRY_BY_CURRENCY["SAR"], "SAR")
	except TamaraAPIError as e:
		problems.append(_("The API refused the token or could not be reached: {0}").format(e))
	if not get_secret(settings, "notification_token"):
		problems.append(_("Notification Token is missing: every webhook will be refused."))
	if not settings.webhook_id:
		problems.append(_("The webhook is not registered yet."))
	if not settings.mode_of_payment:
		problems.append(_("Mode of Payment is not set."))
	status = "\n".join(problems) or _("Connected")
	frappe.db.set_single_value(
		SETTINGS_DOCTYPE, {"connection_status": status, "last_connection_check": now_datetime()}
	)
	return {"ok": not problems, "status": status, "checked_on": format_datetime(now_datetime())}


@frappe.whitelist(methods=["POST"])
def register_webhook():
	"""Register the webhook with the current token, or update the one already registered."""
	frappe.only_for("System Manager")
	settings = frappe.get_doc(SETTINGS_DOCTYPE)
	url = get_webhook_url()
	if not url.startswith("https://"):
		frappe.throw(_("Tamara requires an HTTPS webhook URL. Current URL: {0}").format(url))
	client = TamaraClient(settings)
	if settings.webhook_id:
		client.update_webhook(settings.webhook_id, url, WEBHOOK_EVENTS)
	else:
		settings.webhook_id = client.register_webhook(url, WEBHOOK_EVENTS).get("webhook_id")
		frappe.db.set_single_value(SETTINGS_DOCTYPE, "webhook_id", settings.webhook_id)
	return {"webhook_id": settings.webhook_id, "url": url}
