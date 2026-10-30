"""Tamara payment lifecycle — the only module that changes Tamara Payment records.

Source of truth is always `GET /merchants/orders/{id}`; webhooks, redirects and polling are only
triggers to call it.

Order flow: new -> approved (customer finished) -> authorised (our call; until then the order is not
settled) -> captured (our call, on fulfilment; Tamara settles captured orders only) -> refunded.
"""

import frappe
from frappe import _
from frappe.utils import flt, get_url, now_datetime

from . import accounting
from .client import TamaraAPIError, TamaraClient
from .payload import (
	build_cancel_payload,
	build_capture_payload,
	build_checkout_payload,
	build_instore_payload,
	document_total,
	money,
)
from .utils import (
	APPROVED,
	AUTHORISED,
	CANCELED,
	CHANNEL_INSTORE,
	CHANNELS,
	DECLINED,
	KNOWN_STATUSES,
	LOST_STATUSES,
	NEW,
	PAID_STATUSES,
	PARTIALLY_CAPTURED,
	PAYMENT_DOCTYPE,
	PENDING_STATUSES,
	SUPPORTED_REFERENCE_DOCTYPES,
	as_administrator,
	clip,
	dumps,
	ensure_enabled,
	from_tamara_datetime,
	get_session_minutes,
	get_settings,
	is_sandbox,
	make_qr_data_uri,
	message,
	normalize_status,
	safe_return_url,
	tamara_lang,
)

REALTIME_EVENT = "tamara_payment_update"


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested)
# ---------------------------------------------------------------------------


def compute_outcome(status) -> str:
	"""What a cashier / customer screen should show: pending, paid, cancelled or failed."""
	status = normalize_status(status)
	if status in PAID_STATUSES:
		return "paid"
	if status == DECLINED:
		return "failed"
	if status in LOST_STATUSES:
		return "cancelled"
	return "pending"


def next_status(current, remote) -> str:
	"""Tamara's status wins, except that a session we ended stays ended until money shows up."""
	current, remote = normalize_status(current), normalize_status(remote)
	if remote not in KNOWN_STATUSES:
		return current
	if current in LOST_STATUSES and remote == NEW:
		return current
	return remote


def _amount(value) -> float:
	"""Tamara amounts are {"amount": 10.5, "currency": "SAR"}."""
	return flt((value or {}).get("amount"), 2) if isinstance(value, dict) else flt(value, 2)


# ---------------------------------------------------------------------------
# Lookups
# ---------------------------------------------------------------------------


def get_tamara_payment(name_or_order_id: str):
	if frappe.db.exists(PAYMENT_DOCTYPE, name_or_order_id):
		return frappe.get_doc(PAYMENT_DOCTYPE, name_or_order_id)
	name = frappe.db.get_value(PAYMENT_DOCTYPE, {"order_id": name_or_order_id}, "name")
	if not name:
		frappe.throw(_("Tamara Payment {0} not found").format(name_or_order_id), frappe.DoesNotExistError)
	return frappe.get_doc(PAYMENT_DOCTYPE, name)


def get_reference_payments(reference_doctype: str, reference_name: str) -> list:
	return frappe.get_all(
		PAYMENT_DOCTYPE,
		filters={"reference_doctype": reference_doctype, "reference_name": reference_name},
		fields=[
			"name",
			"order_id",
			"status",
			"amount",
			"captured_amount",
			"refunded_amount",
			"canceled_amount",
			"payment_entry",
			"settled_in_invoice",
		],
		order_by="creation desc",
	)


def confirmed_amount(row) -> float:
	"""Money Tamara has confirmed on an order and not given back."""
	if row.status not in PAID_STATUSES:
		return 0.0
	return max(flt(row.amount) - flt(row.canceled_amount) - flt(row.refunded_amount), 0.0)


def unsettled_tamara_amount(reference_doctype: str, reference_name: str) -> float:
	"""Tamara money approved for this document but not yet visible in its outstanding amount."""
	total = 0.0
	for row in get_reference_payments(reference_doctype, reference_name):
		if row.payment_entry or row.settled_in_invoice:
			continue
		# An approved order is about to be authorised: its money is spoken for too.
		total += flt(row.amount) if row.status == APPROVED else confirmed_amount(row)
	return flt(total, 2)


def get_payable_amount(doc, requested=None) -> float:
	if doc.doctype not in SUPPORTED_REFERENCE_DOCTYPES:
		frappe.throw(_("Tamara payments are not supported for {0}.").format(_(doc.doctype)))
	if doc.docstatus == 2:
		frappe.throw(_("{0} {1} is cancelled.").format(_(doc.doctype), doc.name))
	if doc.get("is_return"):
		frappe.throw(_("Use a Tamara refund for return documents."))

	if doc.doctype == "Sales Order":
		if doc.docstatus != 1:
			frappe.throw(_("Submit the Sales Order before requesting a Tamara payment."))
		if doc.status in ("Closed", "Completed", "On Hold"):
			frappe.throw(_("Sales Order {0} is {1}.").format(doc.name, _(doc.status)))
		due = document_total(doc) - flt(doc.advance_paid)
	elif doc.docstatus == 1:
		due = flt(doc.outstanding_amount)
	else:
		# Draft invoice: the cashier adds the Tamara row after the payment succeeds.
		due = document_total(doc)

	due = flt(due - unsettled_tamara_amount(doc.doctype, doc.name), 2)
	if due <= 0:
		frappe.throw(_("Nothing is left to pay on {0} {1}.").format(_(doc.doctype), doc.name))
	if requested not in (None, "", 0, "0"):
		requested = flt(requested, 2)
		if requested <= 0 or requested > due + 0.005:
			frappe.throw(_("Tamara amount must be between 0 and {0}.").format(due))
		return requested
	return due


def get_merchant_urls(settings) -> dict:
	return {
		"success": settings.get("success_url") or get_url("/tamara/success"),
		"cancel": settings.get("cancel_url") or get_url("/tamara/cancel"),
		"failure": settings.get("failure_url") or get_url("/tamara/failure"),
		"notification": get_url("/api/method/tamara.payments.webhook.handle"),
	}


# ---------------------------------------------------------------------------
# Session creation
# ---------------------------------------------------------------------------


def start_session(
	reference_doctype: str,
	reference_name: str,
	channel: str = CHANNEL_INSTORE,
	*,
	amount=None,
	phone=None,
	lang=None,
	return_urls: dict | None = None,
) -> dict:
	"""Create a fresh Tamara order for a document. Safe to call from other apps.

	`return_urls` (online / mobile): {"success": ..., "cancel": ..., "failure": ...} where the
	customer is sent after our verification pages.
	"""
	settings = get_settings()
	ensure_enabled(settings)
	if channel not in CHANNELS:
		frappe.throw(_("Unknown Tamara channel {0}.").format(channel))
	if reference_doctype not in SUPPORTED_REFERENCE_DOCTYPES:
		frappe.throw(_("Tamara payments are not supported for {0}.").format(_(reference_doctype)))

	# Serialize per document: one click == one session, even with two cashiers.
	frappe.db.get_value(reference_doctype, reference_name, "name", for_update=True)
	doc = frappe.get_doc(reference_doctype, reference_name)
	lang = tamara_lang(lang)
	return_urls = {k: safe_return_url(v, settings) for k, v in (return_urls or {}).items() if v}

	def build(pay_amount):
		if channel == CHANNEL_INSTORE:
			return build_instore_payload(doc, amount=pay_amount, lang=lang, settings=settings, phone=phone)
		return build_checkout_payload(
			doc,
			amount=pay_amount,
			channel=channel,
			lang=lang,
			settings=settings,
			merchant_urls=get_merchant_urls(settings),
			phone=phone,
		)

	# Validate everything before touching an open session the customer may be using.
	pay_amount = get_payable_amount(doc, amount)
	payload = build(pay_amount)

	# Sessions are disposable — end any open one first. If the customer completed it meanwhile, the
	# amount still due changes (or nothing is left: get_payable_amount throws).
	if cancel_open_sessions(reference_doctype, reference_name):
		# Ending a session the customer had paid records the money, so `doc` may be out of date.
		doc.reload()
		recomputed = get_payable_amount(doc, amount)
		if recomputed != pay_amount:
			pay_amount, payload = recomputed, build(recomputed)

	client = TamaraClient(settings)
	try:
		if channel == CHANNEL_INSTORE:
			response = client.create_instore_session(payload)
		else:
			response = client.create_checkout(payload)
	except TamaraAPIError as e:
		log_api_error(
			"Tamara session creation failed", e, {"reference": f"{reference_doctype} {reference_name}"}
		)
		frappe.throw(_unavailable_message(lang), title=_("Tamara unavailable"))

	checkout_url = response.get("checkout_deeplink") or response.get("checkout_url")
	if not response.get("order_id") or not checkout_url:
		frappe.log_error(title="Tamara session without a link", message=dumps(response), defer_insert=True)
		frappe.throw(message("unavailable", lang), title=_("Tamara unavailable"))

	tp = frappe.get_doc(
		{
			"doctype": PAYMENT_DOCTYPE,
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"company": doc.company,
			"customer": doc.get("customer"),
			"channel": channel,
			"lang": lang,
			"order_id": response["order_id"],
			"checkout_id": response.get("checkout_id"),
			"status": NEW,
			"amount": pay_amount,
			"currency": payload["total_amount"]["currency"],
			"is_test": 1 if is_sandbox(settings) else 0,
			"payment_type": payload.get("payment_type"),
			"checkout_url": checkout_url,
			"qr_code": make_qr_data_uri(checkout_url) if channel == CHANNEL_INSTORE else None,
			"buyer_phone": payload.get("phone_number") or payload.get("consumer", {}).get("phone_number"),
			"success_return_url": return_urls.get("success"),
			"cancel_return_url": return_urls.get("cancel"),
			"failure_return_url": return_urls.get("failure"),
		}
	)
	tp.insert(ignore_permissions=True)
	after_change(tp)
	return summarize(tp)


def cancel_open_sessions(reference_doctype: str, reference_name: str):
	open_sessions = frappe.get_all(
		PAYMENT_DOCTYPE,
		filters={"reference_doctype": reference_doctype, "reference_name": reference_name, "status": NEW},
		pluck="name",
	)
	for name in open_sessions:
		try:
			cancel_session(name)
		except TamaraAPIError as e:
			log_api_error("Tamara session cancel failed", e, {"tamara_payment": name})
	return open_sessions


def _unavailable_message(lang) -> str:
	"""Plain message for cashiers; Tamara's raw response is in the Error Log (log_api_error)."""
	text = message("unavailable", lang)
	if "System Manager" in frappe.get_roles():
		text += "<br><small>" + _("Details are in the Error Log.") + "</small>"
	return text


# ---------------------------------------------------------------------------
# Verification and processing
# ---------------------------------------------------------------------------


def _lock(tp):
	"""Serialize syncs of one payment (see mysys_tabby.tabby.service._lock for the snapshot details)."""
	tp.flags.for_update = True
	try:
		tp.load_from_db()
	finally:
		tp.flags.for_update = False
	tp.flags.ignore_links = True
	return tp


def apply_order_data(tp, data: dict):
	"""Copy an order object from Tamara onto the local record."""
	if not data:
		return
	tp.status = next_status(tp.status, data.get("status"))
	if _amount(data.get("total_amount")) > 0:
		tp.amount = _amount(data.get("total_amount"))
	if data.get("payment_type"):
		tp.payment_type = data.get("payment_type")
	if data.get("order_expiry_time"):
		tp.expires_at = from_tamara_datetime(data.get("order_expiry_time"))
	transactions = data.get("transactions") or {}
	_merge_rows(tp, "captures", "capture_id", transactions.get("captures") or [])
	_merge_rows(tp, "refunds", "refund_id", transactions.get("refunds") or [])
	# The rows can be ahead of the totals for a moment right after a capture or refund call.
	tp.captured_amount = max(_amount(data.get("captured_amount")), _rows_total(tp.captures))
	tp.refunded_amount = max(_amount(data.get("refunded_amount")), _rows_total(tp.refunds))
	tp.canceled_amount = _amount(data.get("canceled_amount"))
	if not tp.paid_at and compute_outcome(tp.status) == "paid":
		tp.paid_at = now_datetime()
	tp.raw_order = dumps(data)


def _rows_total(rows) -> float:
	return flt(sum(flt(row.amount) for row in rows), 2)


def _merge_rows(tp, table: str, id_field: str, entries: list):
	"""Upsert captures/refunds by Tamara id."""
	existing = {row.get(id_field): row for row in tp.get(table)}
	for entry in entries:
		if not isinstance(entry, dict) or not entry.get(id_field):
			continue
		row = existing.get(entry[id_field]) or tp.append(table, {id_field: entry[id_field]})
		row.amount = _amount(entry.get("total_amount"))
		row.tamara_created_at = from_tamara_datetime(entry.get("created_at"))
		if table == "refunds":
			row.capture_id = entry.get("capture_id")


def sync_payment(name_or_order_id: str, source: str = "poll", client=None):
	"""Retrieve the order from Tamara and process it (authorise, capture, settle). Idempotent."""
	tp = get_tamara_payment(name_or_order_id)
	settings = get_settings()
	client = client or TamaraClient(settings)
	_lock(tp)
	order = client.get_order(tp.order_id)
	apply_order_data(tp, order)
	_process(tp, settings, client, order)
	return _finish_sync(tp, source)


def _finish_sync(tp, source):
	tp.last_synced_at = now_datetime()
	tp.last_sync_source = source
	tp.save(ignore_permissions=True)
	after_change(tp)
	# Also persist when triggered from a GET request (redirect pages, status polling).
	frappe.local.flags.commit = True
	return tp


def sync_payment_as_system(name_or_order_id: str, source: str):
	"""For guest requests (webhooks, redirect pages): accounting entries are made as Administrator."""
	with as_administrator():
		return sync_payment(name_or_order_id, source=source)


def sync_payment_job(tamara_payment: str, webhook_log: str | None = None):
	"""Background job for webhooks."""
	try:
		sync_payment_as_system(tamara_payment, source="webhook")
		_update_webhook_log(webhook_log, "Processed")
	except Exception:
		frappe.db.rollback()
		frappe.log_error(title="Tamara webhook processing failed", message=frappe.get_traceback())
		_update_webhook_log(webhook_log, "Failed", frappe.get_traceback()[-2000:])
		frappe.db.commit()
		raise


def _update_webhook_log(name, status, error=None):
	if name and frappe.db.exists("Tamara Webhook Log", name):
		frappe.db.set_value(
			"Tamara Webhook Log", name, {"processing_status": status, "error": error}, update_modified=False
		)


def _reference_cancelled(tp) -> bool:
	return frappe.db.get_value(tp.reference_doctype, tp.reference_name, "docstatus") == 2


def _process(tp, settings, client, order):
	if tp.status == APPROVED and not _reference_cancelled(tp):
		order = _authorise(tp, client) or order
	if settings.get("auto_capture") and tp.status == AUTHORISED and not flt(tp.captured_amount):
		if not _reference_cancelled(tp):
			capture_remaining(tp, settings, client, order)
	settle(tp, settings)


def _authorise(tp, client):
	"""An order left at `approved` is never settled. Failures stay pending; the scheduler retries."""
	try:
		client.authorise(tp.order_id)
	except TamaraAPIError as e:
		if not e.status_code or e.status_code >= 500:
			log_api_error("Tamara authorise failed", e, {"tamara_payment": tp.name})
			return None
		# Usually authorised already (a parallel sync, or auto-authorise on the account). The read
		# below tells; a status still at `approved` means a real refusal.
		order = _read_back(tp, client)
		if tp.status == APPROVED:
			log_api_error("Tamara authorise failed", e, {"tamara_payment": tp.name})
		return order
	return _read_back(tp, client)


def _read_back(tp, client):
	try:
		order = client.get_order(tp.order_id)
	except TamaraAPIError:
		return None
	apply_order_data(tp, order)
	return order


def capture_remaining(tp, settings, client, order=None):
	"""Capture what is left. There is no idempotency key, so a call is never repeated blindly."""
	remaining = flt(flt(tp.amount) - flt(tp.canceled_amount) - flt(tp.captured_amount), 2)
	if remaining <= 0:
		return
	order = order or client.get_order(tp.order_id)
	payload = build_capture_payload(
		order, tp.order_id, remaining, tp.currency, settings.get("shipping_company")
	)
	try:
		result = client.capture(payload)
	except TamaraAPIError as e:
		# A timeout is not a failure and a refusal may mean Tamara captured it itself: read the order.
		captured_before = flt(tp.captured_amount)
		_read_back(tp, client)
		if flt(tp.captured_amount) <= captured_before:
			log_api_error("Tamara capture failed", e, {"tamara_payment": tp.name})
		return
	if result.get("capture_id") and not any(r.capture_id == result["capture_id"] for r in tp.captures):
		tp.append("captures", {"capture_id": result["capture_id"], "amount": remaining})
	_read_back(tp, client)
	tp.captured_amount = max(flt(tp.captured_amount), _rows_total(tp.captures))


def settle(tp, settings=None):
	"""Create accounting entries for captured money and refunds (idempotent)."""
	settings = settings or get_settings()
	if not settings.get("create_payment_entry"):
		return
	errors = []

	if flt(tp.captured_amount) > 0 and not tp.payment_entry and not tp.settled_in_invoice:
		reference = frappe.get_doc(tp.reference_doctype, tp.reference_name)
		if reference.docstatus == 1 and _has_tamara_payment_row(reference, settings):
			tp.settled_in_invoice = 1
		elif reference.docstatus == 1:
			try:
				frappe.db.savepoint("tamara_receipt")
				tp.payment_entry = accounting.create_receipt(tp, reference, tp.captured_amount, settings)
			except Exception:
				frappe.db.rollback(save_point="tamara_receipt")
				errors.append(frappe.get_traceback())

	for row in tp.refunds:
		if row.credit_note and not row.payment_entry and not row.settled:
			try:
				frappe.db.savepoint("tamara_refund")
				row.payment_entry = accounting.create_refund_payment(tp, row, settings)
				row.settled = 1
			except Exception:
				frappe.db.rollback(save_point="tamara_refund")
				errors.append(frappe.get_traceback())

	tp.settlement_error = "\n\n".join(e[-1500:] for e in errors) or None
	if errors:
		frappe.log_error(title=f"Tamara settlement failed for {tp.name}", message=tp.settlement_error)


def _has_tamara_payment_row(reference, settings) -> bool:
	mode_of_payment = settings.get("mode_of_payment")
	return any(
		row.mode_of_payment == mode_of_payment and flt(row.amount) > 0
		for row in reference.get("payments") or []
	)


# ---------------------------------------------------------------------------
# Operator actions
# ---------------------------------------------------------------------------


def cancel_session(name_or_order_id: str):
	"""Cashier cancel / session timeout. Only an order the customer has not finished can be ended."""
	tp = get_tamara_payment(name_or_order_id)
	settings = get_settings()
	client = TamaraClient(settings)
	_lock(tp)
	order = None
	if tp.status == NEW:
		order = client.get_order(tp.order_id)
		apply_order_data(tp, order)
	ended = False
	if tp.status == NEW:
		if tp.channel == CHANNEL_INSTORE and tp.checkout_id:
			try:
				client.void_session(tp.checkout_id, tp.order_id, settings.get("store_code"))
				ended = True
			except TamaraAPIError as e:
				# 4xx: the session is already finished; the read below tells how.
				if not e.status_code or e.status_code >= 500:
					raise
			order = _read_back(tp, client) or order
		else:
			# Online sessions cannot be voided. If the customer still pays, the money status wins.
			ended = True
		if ended and tp.status == NEW:
			tp.status = CANCELED
	if order:
		_process(tp, settings, client, order)
	return _finish_sync(tp, "cancel")


def cancel_order(name_or_order_id: str):
	"""Release an uncaptured amount (authorised, or the leftover after a partial capture)."""
	tp = get_tamara_payment(name_or_order_id)
	settings = get_settings()
	client = TamaraClient(settings)
	_lock(tp)
	apply_order_data(tp, client.get_order(tp.order_id))
	if tp.status in PENDING_STATUSES:
		tp.save(ignore_permissions=True)
		return cancel_session(tp.name)
	remaining = flt(flt(tp.amount) - flt(tp.canceled_amount) - flt(tp.captured_amount), 2)
	if tp.status not in PAID_STATUSES or remaining <= 0:
		frappe.throw(_("Nothing uncaptured is left on this order. Current status: {0}").format(tp.status))
	client.cancel(tp.order_id, build_cancel_payload({}, tp.order_id, remaining, tp.currency))
	_read_back(tp, client)
	settle(tp, settings)
	return _finish_sync(tp, "cancel_order")


def capture_payment(name_or_order_id: str):
	tp = get_tamara_payment(name_or_order_id)
	settings = get_settings()
	client = TamaraClient(settings)
	_lock(tp)
	order = client.get_order(tp.order_id)
	apply_order_data(tp, order)
	if tp.status == APPROVED:
		order = _authorise(tp, client) or order
	if tp.status not in (AUTHORISED, PARTIALLY_CAPTURED):
		frappe.throw(_("Only an authorised order can be captured. Current status: {0}").format(tp.status))
	capture_remaining(tp, settings, client, order)
	settle(tp, settings)
	return _finish_sync(tp, "capture")


def refund_payment(name_or_order_id: str, amount, reason: str | None = None, credit_note: str | None = None):
	"""Refund a captured amount. Tamara has no idempotency key: a failed call is read back, never repeated."""
	tp = get_tamara_payment(name_or_order_id)
	settings = get_settings()
	client = TamaraClient(settings)
	_lock(tp)
	apply_order_data(tp, client.get_order(tp.order_id))

	available = flt(flt(tp.captured_amount) - flt(tp.refunded_amount), 2)
	if available <= 0:
		frappe.throw(_("Only captured orders can be refunded. Use Cancel to release an uncaptured order."))
	amount = flt(amount, 2)
	if amount <= 0 or amount > available + 0.005:
		frappe.throw(_("Refund amount must be between 0 and {0}.").format(available))
	if credit_note:
		_validate_credit_note(tp, credit_note)

	known = {row.refund_id for row in tp.refunds}
	refunded_before = flt(tp.refunded_amount)
	comment = clip(reason) or (f"Credit note {credit_note}" if credit_note else f"Refund for {tp.reference_name}")
	try:
		result = client.refund(tp.order_id, money(amount, tp.currency), comment)
	except TamaraAPIError as e:
		if not e.is_connection_error:
			raise
		# It may have gone through. Only the order can tell; repeating could refund twice.
		_read_back(tp, client)
		if flt(tp.refunded_amount) < flt(refunded_before + amount, 2):
			tp.save(ignore_permissions=True)
			frappe.db.commit()
			frappe.throw(
				_("Tamara did not confirm the refund. Check the order with Sync before trying again."),
				title=_("Refund not confirmed"),
			)
		result = {}

	if result.get("refund_id") and result["refund_id"] not in known:
		if not any(r.refund_id == result["refund_id"] for r in tp.refunds):
			tp.append(
				"refunds",
				{
					"refund_id": result["refund_id"],
					"capture_id": result.get("capture_id"),
					"amount": _amount(result.get("refunded_amount")) or amount,
				},
			)
	_read_back(tp, client)
	new_rows = [row for row in tp.refunds if row.refund_id not in known]
	row = next((r for r in new_rows if flt(r.amount, 2) == amount), new_rows[0] if new_rows else None)
	if row:
		row.comment = comment
		row.credit_note = credit_note
		row.requested_by = frappe.session.user
	tp.refunded_amount = max(flt(tp.refunded_amount), _rows_total(tp.refunds))
	settle(tp, settings)
	return _finish_sync(tp, "refund")


def _validate_credit_note(tp, credit_note):
	note = frappe.db.get_value(
		"Sales Invoice", credit_note, ["is_return", "return_against", "docstatus"], as_dict=True
	)
	if not note or not note.is_return or note.docstatus != 1:
		frappe.throw(_("{0} is not a submitted credit note.").format(credit_note))
	if tp.reference_doctype == "Sales Invoice" and note.return_against != tp.reference_name:
		frappe.throw(_("Credit note {0} is not against {1}.").format(credit_note, tp.reference_name))
	if any(r.credit_note == credit_note for r in tp.refunds):
		frappe.throw(_("Credit note {0} was already refunded through Tamara.").format(credit_note))


def find_payment_for_credit_note(credit_note: str):
	return_against = frappe.db.get_value("Sales Invoice", credit_note, "return_against")
	if not return_against:
		frappe.throw(_("{0} is not a return against an invoice.").format(credit_note))
	name = frappe.db.get_value(
		PAYMENT_DOCTYPE,
		{
			"reference_doctype": "Sales Invoice",
			"reference_name": return_against,
			"captured_amount": [">", 0],
		},
		"name",
		order_by="creation desc",
	)
	if not name:
		frappe.throw(_("No captured Tamara payment found for {0}.").format(return_against))
	return name


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def summarize(tp) -> dict:
	outcome = compute_outcome(tp.status)
	key = {"pending": "pending", "paid": "success", "cancelled": "cancel", "failed": "failed"}[outcome]
	is_open = tp.status == NEW
	return {
		"name": tp.name,
		"order_id": tp.order_id,
		"channel": tp.channel,
		"status": tp.status,
		"outcome": outcome,
		"is_final": outcome != "pending",
		"message": message(key, tp.lang),
		"amount": flt(tp.amount, 2),
		"currency": tp.currency,
		"captured_amount": flt(tp.captured_amount, 2),
		"refunded_amount": flt(tp.refunded_amount, 2),
		"canceled_amount": flt(tp.canceled_amount, 2),
		"is_test": tp.is_test,
		"checkout_url": tp.checkout_url if is_open else None,
		"qr_code": tp.qr_code if is_open else None,
		"buyer_phone": tp.buyer_phone,
		"timeout_seconds": get_session_minutes() * 60 if tp.channel == CHANNEL_INSTORE else None,
		"reference_doctype": tp.reference_doctype,
		"reference_name": tp.reference_name,
		"mode_of_payment": get_settings().get("mode_of_payment"),
		"paid_at": tp.paid_at,
	}


def after_change(tp):
	_update_reference_fields(tp)
	frappe.publish_realtime(REALTIME_EVENT, summarize(tp), user=tp.owner, after_commit=True)
	frappe.publish_realtime(
		REALTIME_EVENT,
		summarize(tp),
		doctype=tp.reference_doctype,
		docname=tp.reference_name,
		after_commit=True,
	)


def _update_reference_fields(tp):
	if not frappe.get_meta(tp.reference_doctype).has_field("custom_tamara_status"):
		return
	# Show the most relevant attempt: the latest successful one, otherwise the latest one.
	rows = get_reference_payments(tp.reference_doctype, tp.reference_name)
	best = next((r for r in rows if compute_outcome(r.status) == "paid"), None) or (rows[0] if rows else None)
	if best:
		frappe.db.set_value(
			tp.reference_doctype,
			tp.reference_name,
			{"custom_tamara_status": best.status, "custom_tamara_order_id": best.order_id},
			update_modified=False,
		)


def log_api_error(title: str, error: TamaraAPIError, context: dict | None = None):
	# Deferred so the log survives the rollback of a failed request.
	frappe.log_error(
		title=title,
		message=dumps(
			{
				"status_code": error.status_code,
				"error_type": error.error_type,
				"response": error.response,
				"context": context or {},
			}
		),
		defer_insert=True,
	)
