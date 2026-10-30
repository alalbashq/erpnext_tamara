"""Tamara Event: every notification received, and every try at processing it.

A receipt is never edited or removed. Processing re-reads the order from Tamara, so repeats and events
out of order cannot do harm, and failures back off until a terminal Dead state a manager can retry.
"""

import hashlib

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, now_datetime

from .service import sync_payment_as_system
from .utils import PAYMENT_DOCTYPE, account_for, dumps, get_int_setting, get_settings, normalize_status, sanitize

EVENT_DOCTYPE = "Tamara Event"
ATTEMPT_DOCTYPE = "Tamara Event Attempt"
BATCH_SIZE = 50


def receive(data: dict, raw: bytes, token, settings, respond):
	from .webhook import is_valid_token

	order_id = data.get("order_id")
	fingerprint = hashlib.sha256(raw).hexdigest()
	existing = frappe.db.get_value(EVENT_DOCTYPE, {"fingerprint": fingerprint}, ["name", "processing_status"], as_dict=True)
	if existing and existing.processing_status == "Processed":
		return "ok"  # a repeat of an event already handled

	tamara_payment = order_id and frappe.db.get_value(
		PAYMENT_DOCTYPE, {"order_id": order_id}, ["name", "company"], as_dict=True
	)
	# The token must be of the account that owns this order, not just of some account on this site.
	if tamara_payment and not is_valid_token(token, account_for(tamara_payment.company, settings)):
		return respond(401, "unauthorized")

	name = existing.name if existing else _record(data, raw, fingerprint, tamara_payment)
	frappe.db.commit()
	if not tamara_payment:
		_set(name, processing_status="Unknown Order", next_retry=add_to_date(now_datetime(), minutes=5))
		frappe.db.commit()
		# Non-200 makes Tamara retry too: the order may not be committed yet on our side.
		return respond(404, "unknown order")
	frappe.enqueue(
		"tamara.payments.events.process_event",
		queue="short",
		# Not named "event": frappe.enqueue keeps a keyword of that name for itself.
		tamara_event=name,
		triggered_by="Webhook",
		enqueue_after_commit=True,
	)
	return "ok"


def _record(data, raw, fingerprint, tamara_payment) -> str:
	event = frappe.get_doc(
		{
			"doctype": EVENT_DOCTYPE,
			"event_type": normalize_status(data.get("event_type") or data.get("order_status")),
			"event_source": "Webhook",
			"order_id": data.get("order_id"),
			"company": tamara_payment.company if tamara_payment else None,
			"tamara_payment": tamara_payment.name if tamara_payment else None,
			"validation_outcome": "Signature verified",
			"processing_status": "Pending",
			"fingerprint": fingerprint,
			"payload_hash": hashlib.sha256(raw).hexdigest(),
			"correlation_id": data.get("order_reference_id"),
			"payload": dumps(sanitize(data)),
		}
	)
	event.flags.from_events = True
	event.insert(ignore_permissions=True)
	return event.name


def _set(name, **values):
	frappe.db.set_value(EVENT_DOCTYPE, name, values, update_modified=False)


def process_event(tamara_event: str, triggered_by: str = "System"):
	"""Idempotent: all it does is sync the order, under the payment's row lock."""
	event = tamara_event
	row = frappe.db.get_value(
		EVENT_DOCTYPE, event, ["name", "order_id", "attempts", "processing_status"], as_dict=True
	)
	if not row or row.processing_status == "Processed":
		return
	attempt = cint(row.attempts) + 1
	started = now_datetime()
	tamara_payment = frappe.db.get_value(PAYMENT_DOCTYPE, {"order_id": row.order_id}, ["name", "company"], as_dict=True)
	outcome, error = "Processed", None
	if not tamara_payment:
		outcome, error = "Unknown Order", _("No Tamara Payment has this order id yet.")
	else:
		try:
			sync_payment_as_system(tamara_payment.name, source="webhook")
			frappe.db.commit()
		except Exception:
			frappe.db.rollback()
			outcome, error = "Failed", frappe.get_traceback()[-2000:]
			frappe.log_error(title="Tamara event processing failed", message=error)

	limit = get_int_setting("max_attempts", 5)
	values = {"attempts": attempt, "last_attempt": started, "last_error": error, "next_retry": None}
	if tamara_payment:
		values.update(tamara_payment=tamara_payment.name, company=tamara_payment.company)
	if outcome == "Processed":
		values.update(processing_status="Processed", processed_at=now_datetime())
	elif attempt >= limit:
		values.update(processing_status="Dead")
	else:
		values.update(
			processing_status=outcome, next_retry=add_to_date(now_datetime(), minutes=min(5 * 2**attempt, 24 * 60))
		)
	_set(event, **values)
	frappe.get_doc(
		{
			"doctype": ATTEMPT_DOCTYPE,
			"event": event,
			"attempt": attempt,
			"triggered_by": triggered_by,
			"started_at": started,
			"finished_at": now_datetime(),
			"outcome": values["processing_status"],
			"error": error,
		}
	).insert(ignore_permissions=True)
	frappe.db.commit()


def retry_due_events():
	if not get_settings().get("enabled"):
		return
	names = frappe.get_all(
		EVENT_DOCTYPE,
		filters={
			"processing_status": ["in", ["Pending", "Failed", "Unknown Order"]],
			"next_retry": ["<=", now_datetime()],
		},
		pluck="name",
		limit=BATCH_SIZE,
	)
	for name in names:
		process_event(name, triggered_by="Scheduler")


def retry_manually(event: str):
	status = frappe.db.get_value(EVENT_DOCTYPE, event, "processing_status")
	if status == "Processed":
		frappe.throw(_("This event is already processed."))
	if status == "Dead":
		# Gives it one more try without erasing the count: the attempts remain on record.
		frappe.db.set_value(EVENT_DOCTYPE, event, "processing_status", "Failed", update_modified=False)
	process_event(event, triggered_by=frappe.session.user)
	return frappe.db.get_value(EVENT_DOCTYPE, event, ["processing_status", "attempts", "last_error"], as_dict=True)
