"""Desk API (cashiers, sales users, accountants). Every method checks permissions."""

import frappe
from frappe import _
from frappe.utils import flt, format_datetime, get_datetime, now_datetime

from . import service
from .client import TamaraAPIError, TamaraClient
from .utils import (
	CHANNEL_QR,
	CHANNEL_SMS,
	COUNTRY_BY_CURRENCY,
	IN_STORE_CHANNELS,
	NEW,
	PAYMENT_DOCTYPE,
	PAYMENT_METHOD_NAME,
	SETTINGS_DOCTYPE,
	SUPPORTED_CURRENCIES,
	WEBHOOK_EVENTS,
	all_accounts,
	get_int_setting,
	get_logo,
	get_secret,
	get_settings,
	get_webhook_url,
	has_branch_field,
	is_sandbox,
	store_for,
)

MANAGER_ROLES = ("System Manager", "Accounts Manager", "Tamara Manager")
STATUS_REFRESH_SECONDS = 3
POLL_SECONDS = 5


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
	channel: str = CHANNEL_QR,
	phone: str | None = None,
	amount: float | str | None = None,
	lang: str | None = None,
	pos_profile: str | None = None,
	device_id: str | None = None,
):
	"""Start an in-store session: a QR on the screen, or a payment link Tamara texts to the customer."""
	if channel not in IN_STORE_CHANNELS:
		frappe.throw(_("Channel must be {0} or {1}.").format(CHANNEL_QR, CHANNEL_SMS))
	_check_reference(reference_doctype, reference_name, "write")
	amount = None if amount in (None, "") else flt(amount)
	return service.start_session(
		reference_doctype,
		reference_name,
		channel,
		amount=amount,
		phone=phone,
		lang=lang,
		pos_profile=pos_profile,
		device_id=device_id,
	)


@frappe.whitelist()
def get_pos_config(pos_profile: str | None = None):
	"""What a cashier / sales app needs to offer Tamara (no secrets). With a POS Profile, Tamara is
	off when Tamara Settings turn it off for that POS Profile or its branch."""
	settings = get_settings()
	enabled = bool(settings.get("enabled"))
	if enabled and pos_profile:
		company = frappe.db.get_value("POS Profile", pos_profile, "company")
		enabled = not store_for(company, pos_profile, settings=settings).disabled
	config = {"enabled": enabled}
	if enabled:
		config.update(
			{
				"mode_of_payment": settings.get("mode_of_payment"),
				"label": PAYMENT_METHOD_NAME,
				"currencies": SUPPORTED_CURRENCIES,
				# QR cannot start without the platform value Tamara gives the account.
				"enable_qr": bool(settings.get("enable_qr") and settings.get("qr_platform")),
				"enable_sms": bool(settings.get("enable_sms")),
				"poll_seconds": get_int_setting("poll_interval_seconds", POLL_SECONDS, settings),
				"logo": get_logo(settings),
				"test_mode": is_sandbox(settings),
				"realtime_event": service.REALTIME_EVENT,
			}
		)
	return config


@frappe.whitelist()
def get_payment_status(tamara_payment: str, refresh: int = 1):
	tp = _get_payment_for(tamara_payment)
	stale = (
		not tp.last_synced_at
		or (now_datetime() - get_datetime(tp.last_synced_at)).total_seconds() >= STATUS_REFRESH_SECONDS
	)
	if int(refresh or 0) and stale and service.compute_outcome(tp.status, tp.channel) == "pending":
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
	"""Ask for a refund. It goes out at once or waits for approval, by the company's refund rules."""
	from . import refunds

	return refunds.request_refund(tamara_payment, amount, reason, credit_note)


@frappe.whitelist()
def get_return_plan(invoice: str):
	"""For a counter starting a return: how much of it must go back through Tamara."""
	frappe.get_doc("Sales Invoice", invoice).check_permission("read")
	from . import refunds

	return {"mode_of_payment": get_settings().get("mode_of_payment"), "refundable": refunds.refundable_on_invoice(invoice)}


@frappe.whitelist(methods=["POST"])
def refund_pos_return(credit_note: str):
	from . import refunds

	return refunds.refund_pos_return(credit_note)


@frappe.whitelist(methods=["POST"])
def approve_refund(request: str, note: str | None = None):
	from . import refunds

	return refunds.approve(request, note)


@frappe.whitelist(methods=["POST"])
def reject_refund(request: str, note: str | None = None):
	from . import refunds

	return refunds.reject(request, note)


@frappe.whitelist(methods=["POST"])
def retry_posting(tamara_payment: str):
	_only_managers()
	return service.summarize(service.retry_posting(tamara_payment))


@frappe.whitelist(methods=["POST"])
def retry_event(event: str):
	_only_managers()
	from . import events

	return events.retry_manually(event)


@frappe.whitelist()
def get_customer_payments(customer: str, limit: int = 20):
	"""A customer's Tamara history for the counter, within what this user may see."""
	if not frappe.has_permission("Customer", "read", customer):
		raise frappe.PermissionError
	rows = frappe.get_all(
		PAYMENT_DOCTYPE,
		filters={"customer": customer},
		pluck="name",
		order_by="creation desc",
		limit=min(int(limit or 20), 100),
	)
	results = []
	for name in rows:
		tp = frappe.get_doc(PAYMENT_DOCTYPE, name)
		if frappe.has_permission(tp.reference_doctype, "read", tp.reference_name):
			summary = service.summarize(tp)
			summary.pop("qr_code", None)
			summary.pop("buyer_phone", None)
			summary["creation"] = tp.creation
			results.append(summary)
	return results


# Settings ------------------------------------------------------------------


@frappe.whitelist(methods=["POST"])
def test_connection():
	"""Token, API, Notification Token, webhook registration and accounts (read-only at Tamara)."""
	_only_managers()
	settings = frappe.get_doc(SETTINGS_DOCTYPE)
	problems = []
	for account in all_accounts(settings):
		label = account.get("company") or _("Default account")
		if not get_secret(account, "api_token"):
			# A company's row replaces the default account, so without a token its payments cannot start.
			if account.get("company"):
				problems.append(_("{0}: this company's row has no API Token, so its payments cannot start.").format(label))
			continue
		try:
			TamaraClient(account).get_payment_types(COUNTRY_BY_CURRENCY["SAR"], "SAR")
		except TamaraAPIError as e:
			problems.append(_("{0}: the API refused the token or could not be reached: {1}").format(label, e))
		if not get_secret(account, "notification_token"):
			problems.append(_("{0}: Notification Token is missing, so its webhooks are refused.").format(label))
		if not account.get("webhook_id"):
			problems.append(_("{0}: the webhook is not registered yet.").format(label))
	if not settings.mode_of_payment:
		problems.append(_("Mode of Payment is not set."))
	if settings.enable_qr and not settings.qr_platform:
		problems.append(_("QR Platform is not set."))
	problems.extend(_branches_without_store(settings))
	status = "\n".join(problems) or _("Connected")
	frappe.db.set_single_value(
		SETTINGS_DOCTYPE, {"connection_status": status, "last_connection_check": now_datetime()}
	)
	return {"ok": not problems, "status": status, "checked_on": format_datetime(now_datetime())}


def _branches_without_store(settings) -> list:
	"""Branches of enabled POS Profiles that take Tamara but resolve to no store code at all."""
	if not settings.mode_of_payment or not has_branch_field("POS Profile"):
		return []
	profiles = frappe.get_all(
		"POS Profile",
		filters={"disabled": 0, "branch": ["is", "set"]},
		fields=["name", "company", "branch"],
		order_by="name",
	)
	taking = set(
		frappe.get_all(
			"POS Payment Method", filters={"parenttype": "POS Profile", "mode_of_payment": settings.mode_of_payment}, pluck="parent"
		)
	)
	missing = {}
	for profile in profiles:
		if profile.name not in taking:
			continue
		store = store_for(profile.company, profile.name, settings=settings)
		if not store.disabled and not store.store_code:
			missing.setdefault(profile.branch, []).append(profile.name)
	return [
		_("Branch {0} (POS Profile {1}) has no store code, and no default to fall back on.").format(branch, ", ".join(names))
		for branch, names in missing.items()
	]


@frappe.whitelist(methods=["POST"])
def register_webhook():
	"""Register the webhook for every account with a token, or update the one already registered."""
	frappe.only_for("System Manager")
	settings = frappe.get_doc(SETTINGS_DOCTYPE)
	url = get_webhook_url()
	if not url.startswith("https://"):
		frappe.throw(_("Tamara requires an HTTPS webhook URL. Current URL: {0}").format(url))
	results, failed, by_token = [], [], {}
	for account in all_accounts(settings):
		token = get_secret(account, "api_token")
		if not token:
			continue
		label = account.get("company") or _("Default account")
		# Two rows with the same token are one Tamara merchant, and Tamara keeps one webhook per
		# merchant: the second row shares the first one's webhook instead of registering it again.
		key = (account.get("environment"), token)
		webhook_id = by_token.get(key)
		if not webhook_id:
			webhook_id = account.get("webhook_id")
			try:
				client = TamaraClient(account)
				if webhook_id:
					client.update_webhook(webhook_id, url, WEBHOOK_EVENTS)
				else:
					webhook_id = client.register_webhook(url, WEBHOOK_EVENTS).get("webhook_id")
			except (TamaraAPIError, frappe.ValidationError) as e:
				failed.append(_("{0}: {1}").format(label, e))
				continue
			by_token[key] = webhook_id
		if webhook_id and webhook_id != account.get("webhook_id"):
			if account.doctype == SETTINGS_DOCTYPE:
				frappe.db.set_single_value(SETTINGS_DOCTYPE, "webhook_id", webhook_id)
			else:
				frappe.db.set_value(account.doctype, account.name, "webhook_id", webhook_id)
		results.append({"company": account.get("company"), "webhook_id": webhook_id, "url": url})
	frappe.clear_document_cache(SETTINGS_DOCTYPE, SETTINGS_DOCTYPE)
	if failed:
		# The accounts that did register stay registered; the rest are named.
		frappe.db.commit()
		frappe.throw("<br>".join([_("The webhook could not be registered for:"), *failed]), title=_("Tamara webhook"))
	return results
