"""Scheduled reconciliation — the fallback when a webhook is missed or delayed."""

import frappe
from frappe.utils import add_days, add_to_date, get_datetime, now_datetime

from .client import TamaraAPIError
from .service import log_api_error, sync_payment
from .utils import (
	APPROVED,
	AUTHORISED,
	EXPIRED,
	FULLY_CAPTURED,
	NEW,
	PARTIALLY_CAPTURED,
	PAYMENT_DOCTYPE,
	account_for,
	get_secret,
	get_settings,
	is_sandbox,
)

BATCH_SIZE = 50


def poll_pending():
	"""Every few minutes: re-check open / uncaptured orders, unsettled captures, undetermined requests."""
	settings = get_settings()
	if not settings.get("enabled"):
		return
	statuses = [NEW, APPROVED, AUTHORISED] if settings.get("auto_capture") else [NEW, APPROVED]
	cutoff = add_to_date(now_datetime(), minutes=-1)
	names = frappe.get_all(
		PAYMENT_DOCTYPE,
		filters={"status": ["in", statuses], "modified": ["<", cutoff]},
		pluck="name",
		order_by="modified asc",
		limit=BATCH_SIZE,
	)
	# Refunds whose answer never reached us.
	names += frappe.get_all(
		"Tamara Payment Refund",
		filters={"state": ["in", ["Pending", "Unknown"]], "modified": ["<", cutoff]},
		pluck="parent",
		limit=BATCH_SIZE,
	)
	if settings.get("create_payment_entry"):
		# Settlement normally happens during the sync that sees the capture; this is the retry.
		names += frappe.get_all(
			PAYMENT_DOCTYPE,
			filters={
				"erp_posting_state": "Failed",
				"next_posting_retry": ["<=", now_datetime()],
			},
			pluck="name",
			order_by="modified asc",
			limit=BATCH_SIZE,
		)
		# A capture whose invoice has been submitted since, or a sync that never finished.
		names += frappe.get_all(
			PAYMENT_DOCTYPE,
			filters={
				"status": ["in", [PARTIALLY_CAPTURED, FULLY_CAPTURED]],
				"erp_posting_state": ["in", ["", "Pending"]],
				"modified": ["<", add_to_date(now_datetime(), minutes=-30)],
			},
			pluck="name",
			order_by="modified asc",
			limit=BATCH_SIZE,
		)
	from .events import retry_due_events

	retry_due_events()
	for name in dict.fromkeys(names):
		row = frappe.db.get_value(PAYMENT_DOCTYPE, name, ["company", "is_test"], as_dict=True)
		account = account_for(row.company, settings)
		# Orders of the other environment cannot be read with this account's token.
		if not get_secret(account, "api_token") or bool(row.is_test) != is_sandbox(account):
			continue
		try:
			sync_payment(name, source="scheduler")
			frappe.db.commit()
		except TamaraAPIError as e:
			frappe.db.rollback()
			if not (e.status_code == 404 and _expire_unknown_session(name)):
				log_api_error("Tamara scheduled sync failed", e, {"tamara_payment": name})
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title="Tamara scheduled sync failed", message=frappe.get_traceback())


def _expire_unknown_session(name) -> bool:
	"""A never-paid session that Tamara no longer knows (after a day) is closed locally so it is
	not polled forever. Orders with money are never touched."""
	row = frappe.db.get_value(PAYMENT_DOCTYPE, name, ["status", "creation"], as_dict=True)
	if not row or row.status != NEW or get_datetime(row.creation) > add_days(now_datetime(), -1):
		return False
	frappe.db.set_value(
		PAYMENT_DOCTYPE, name, {"status": EXPIRED, "last_sync_source": "scheduler: unknown at Tamara"}
	)
	frappe.db.commit()
	return True


def notify_unsettled():
	"""Daily: alert managers about uncaptured orders (not settled by Tamara) and unrecorded money."""
	if not get_settings().get("enabled"):
		return
	cutoff = add_days(now_datetime(), -1)
	stuck = frappe.get_all(
		PAYMENT_DOCTYPE,
		filters={"status": ["in", [APPROVED, AUTHORISED]], "creation": ["<", cutoff]},
		pluck="name",
	)
	stuck += frappe.get_all(
		PAYMENT_DOCTYPE,
		filters={
			"status": ["in", [PARTIALLY_CAPTURED, FULLY_CAPTURED]],
			"payment_entry": ["is", "not set"],
			"settled_in_invoice": 0,
			"creation": ["<", cutoff],
		},
		pluck="name",
	)
	if not stuck:
		return

	users = {
		row.parent
		for row in frappe.get_all(
			"Has Role",
			filters={"role": ["in", ["Accounts Manager", "Tamara Manager"]], "parenttype": "User"},
			fields=["parent"],
		)
		if row.parent not in ("Administrator", "Guest")
	}
	if not users:
		return

	from frappe.desk.doctype.notification_log.notification_log import enqueue_create_notification

	for name in stuck[:20]:
		enqueue_create_notification(
			list(users),
			{
				"type": "Alert",
				"document_type": PAYMENT_DOCTYPE,
				"document_name": name,
				"subject": f"Tamara payment {name} needs attention (not captured or not recorded in accounts)",
			},
		)
