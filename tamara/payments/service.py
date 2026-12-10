"""Tamara payment lifecycle — the only module that changes Tamara Payment records.

Source of truth is always `GET /merchants/orders/{id}`; webhooks, redirects and polling are only
triggers to call it.

Order flow: new -> approved (customer finished) -> authorised (our call; until then the order is not
settled) -> captured (our call, on fulfilment; Tamara settles captured orders only) -> refunded.
"""

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, flt, get_url, now_datetime, time_diff_in_seconds

from . import accounting
from .client import TamaraAPIError, TamaraClient
from .payload import (
	build_cancel_payload,
	build_capture_payload,
	build_checkout_payload,
	build_qr_payload,
	build_sms_payload,
	document_total,
	money,
)
from .utils import (
	APPROVED,
	AUTHORISED,
	CANCELED,
	CHANNEL_QR,
	CHANNEL_SMS,
	CHANNELS,
	DECLINED,
	IN_STORE_CHANNELS,
	KNOWN_STATUSES,
	LOST_STATUSES,
	NEW,
	PAID_STATUSES,
	PARTIALLY_CAPTURED,
	PAYMENT_DOCTYPE,
	PENDING_STATUSES,
	SUPPORTED_REFERENCE_DOCTYPES,
	UPDATED,
	account_for,
	as_administrator,
	clip,
	dec,
	get_int_setting,
	split_tender_allowed,
	undetermined_seconds,
	dumps,
	ensure_enabled,
	from_tamara_datetime,
	get_session_minutes,
	get_settings,
	local_mobile,
	store_for,
	get_webhook_url,
	is_sandbox,
	make_qr_data_uri,
	message,
	normalize_status,
	safe_return_url,
	tamara_lang,
)

REALTIME_EVENT = "tamara_payment_update"
PAID_POSTING_PENDING = "Paid / ERP Posting Pending"


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested)
# ---------------------------------------------------------------------------


def compute_outcome(status, channel=None) -> str:
	"""What a cashier / customer screen should show: pending, paid, cancelled or failed.

	In-store the sale is confirmed only by a capture: Tamara captures those orders itself."""
	status = normalize_status(status)
	if channel in IN_STORE_CHANNELS and status in (APPROVED, AUTHORISED, UPDATED):
		return "pending"
	if status in PAID_STATUSES:
		return "paid"
	if status == DECLINED:
		return "failed"
	if status in LOST_STATUSES:
		return "cancelled"
	return "pending"


def next_status(current, remote) -> str:
	"""Tamara's status wins, except that a session we ended stays ended until money shows up, and an
	order with money never goes back to a pending status (events can arrive out of order)."""
	current, remote = normalize_status(current), normalize_status(remote)
	if remote not in KNOWN_STATUSES:
		return current
	if current in LOST_STATUSES and remote == NEW:
		return current
	if current in PAID_STATUSES and remote in PENDING_STATUSES:
		return current
	return remote


def find_mismatch(tp, data: dict) -> str | None:
	"""The order Tamara returned must be the one we asked for, or no money is recorded from it."""
	problems = []
	total = data.get("total_amount") or {}
	if isinstance(total, dict):
		if total.get("amount") not in (None, "") and abs(flt(total["amount"], 2) - flt(tp.amount, 2)) >= 0.01:
			problems.append(f"amount {total['amount']} != {flt(tp.amount, 2)}")
		if total.get("currency") and tp.currency and str(total["currency"]).upper() != tp.currency:
			problems.append(f"currency {total['currency']} != {tp.currency}")
	reference = data.get("order_reference_id")
	if reference and tp.merchant_reference and reference != tp.merchant_reference:
		problems.append(f"reference {reference} != {tp.merchant_reference}")
	return "; ".join(problems) or None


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
			"channel",
			"status",
			"verification_error",
			"request_state",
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
	if compute_outcome(row.status, row.channel) != "paid" or row.verification_error:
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

	# Worked out here from the document: what a screen sends is only a request.
	remaining = dec(due) - dec(unsettled_tamara_amount(doc.doctype, doc.name))
	if remaining <= 0:
		frappe.throw(_("Nothing is left to pay on {0} {1}.").format(_(doc.doctype), doc.name))
	if requested not in (None, "", 0, "0"):
		wanted = dec(requested)
		if wanted <= 0 or wanted > remaining:
			frappe.throw(_("Tamara amount must be between 0 and {0}.").format(remaining))
		if wanted < remaining and not split_tender_allowed(account_for(doc.company)):
			frappe.throw(
				_("Tamara must pay the whole {0} on this account. Split payments are not enabled.").format(remaining),
				title=_("Split payment not allowed"),
			)
		return float(wanted)
	return float(remaining)


def get_merchant_urls(settings) -> dict:
	return {
		"success": settings.get("success_url") or get_url("/tamara/success"),
		"cancel": settings.get("cancel_url") or get_url("/tamara/cancel"),
		"failure": settings.get("failure_url") or get_url("/tamara/failure"),
		"notification": get_webhook_url(),
	}


# ---------------------------------------------------------------------------
# Session creation
# ---------------------------------------------------------------------------


def _undetermined_session(reference_doctype, reference_name):
	"""A creation request whose answer never reached us: the customer may have a live link."""
	return frappe.db.get_value(
		PAYMENT_DOCTYPE,
		{
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"request_state": ["in", ["Sent", "Unknown"]],
		},
		"name",
	)


def _reuse_open_session(reference_doctype, reference_name, channel, amount, phone):
	name = frappe.db.get_value(
		PAYMENT_DOCTYPE,
		{
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"status": NEW,
			"order_id": ["is", "set"],
			"channel": channel,
		},
		"name",
		order_by="creation desc",
	)
	if not name:
		return None
	tp = frappe.get_doc(PAYMENT_DOCTYPE, name)
	if amount not in (None, "", 0, "0") and dec(amount) != dec(tp.amount):
		return None
	if channel == CHANNEL_SMS and phone and local_mobile(phone, tp.currency) != tp.buyer_phone:
		return None
	age = time_diff_in_seconds(now_datetime(), tp.creation)
	if channel == CHANNEL_SMS and age > get_session_minutes() * 60:
		return None
	tp = sync_payment(name, source="resume")
	return summarize(tp) if tp.status != CANCELED else None


def _check_limits(amount, settings):
	low, high = flt(settings.get("min_order_amount")), flt(settings.get("max_order_amount"))
	if (low and amount < low) or (high and amount > high):
		frappe.throw(_("The amount is outside this merchant's Tamara limits ({0} to {1}).").format(low, high or "-"))


def start_session(
	reference_doctype: str,
	reference_name: str,
	channel: str = CHANNEL_SMS,
	*,
	amount=None,
	phone=None,
	lang=None,
	return_urls: dict | None = None,
	pos_profile=None,
	device_id=None,
) -> dict:
	"""Create a fresh Tamara order for a document. Safe to call from other apps.

	`return_urls` (online / mobile): {"success": ..., "cancel": ..., "failure": ...} where the
	customer is sent after our verification pages.

	The attempt is committed before the call, so a dropped answer leaves a record to verify, and a
	second attempt is refused until it is verified: the customer may already hold a working link.
	"""
	settings = get_settings()
	ensure_enabled(settings)
	if channel not in CHANNELS:
		frappe.throw(_("Unknown Tamara channel {0}.").format(channel))
	if channel == CHANNEL_QR and not settings.get("enable_qr"):
		frappe.throw(_("Tamara QR is not enabled."))
	if channel == CHANNEL_SMS and not settings.get("enable_sms"):
		frappe.throw(_("Tamara SMS is not enabled."))
	if reference_doctype not in SUPPORTED_REFERENCE_DOCTYPES:
		frappe.throw(_("Tamara payments are not supported for {0}.").format(_(reference_doctype)))

	# Serialize per document: one click == one session, even with two cashiers.
	frappe.db.get_value(reference_doctype, reference_name, "name", for_update=True)
	doc = frappe.get_doc(reference_doctype, reference_name)
	lang = tamara_lang(lang)
	pos_profile = pos_profile or doc.get("pos_profile")
	if pos_profile and frappe.db.get_value("POS Profile", pos_profile, "company") != doc.company:
		frappe.throw(_("POS Profile {0} is not of company {1}.").format(pos_profile, doc.company))
	store = store_for(doc.company, pos_profile, doc, settings)
	if store.disabled:
		frappe.throw(_("Tamara is turned off for {0} in Tamara Settings.").format(pos_profile or store.branch))
	account, store_code = store.account, store.store_code
	device_id = clip(device_id) or settings.get("default_device_id") or pos_profile
	if channel == CHANNEL_QR and not device_id:
		frappe.throw(_("Set the Default Device ID in Tamara Settings."))
	return_urls = {k: safe_return_url(v, settings) for k, v in (return_urls or {}).items() if v}

	undetermined = _undetermined_session(reference_doctype, reference_name)
	if undetermined:
		try:
			sync_payment(undetermined, source="start")
		except TamaraAPIError as e:
			log_api_error("Tamara verification failed", e, {"tamara_payment": undetermined})
		if _undetermined_session(reference_doctype, reference_name):
			frappe.throw(message("unknown", lang), title=_("Payment not verified"))

	def build(pay_amount, reference):
		if channel == CHANNEL_QR:
			return build_qr_payload(
				doc, amount=pay_amount, reference=reference, lang=lang, settings=settings, store_code=store_code
			)
		if channel == CHANNEL_SMS:
			return build_sms_payload(
				doc,
				amount=pay_amount,
				reference=reference,
				lang=lang,
				settings=settings,
				phone=phone,
				store_code=store_code,
			)
		return build_checkout_payload(
			doc,
			amount=pay_amount,
			reference=reference,
			channel=channel,
			lang=lang,
			settings=settings,
			merchant_urls=get_merchant_urls(settings),
			phone=phone,
		)

	# A reloaded screen or a second click gets the session already open, not another one.
	reused = _reuse_open_session(reference_doctype, reference_name, channel, amount, phone)
	if reused:
		return reused

	# Every attempt has its own reference: Tamara treats each as a separate order.
	attempt = frappe.db.count(
		PAYMENT_DOCTYPE, {"reference_doctype": reference_doctype, "reference_name": reference_name}
	)
	reference = clip(f"{doc.name}-{attempt + 1}")

	# Validate everything before touching an open session the customer may be using.
	pay_amount = get_payable_amount(doc, amount)
	_check_limits(pay_amount, settings)
	payload = build(pay_amount, reference)

	# Sessions are disposable — end any open one first. If the customer completed it meanwhile, the
	# amount still due changes (or nothing is left: get_payable_amount throws).
	if cancel_open_sessions(reference_doctype, reference_name):
		# Ending a session the customer had paid records the money, so `doc` may be out of date.
		doc.reload()
		recomputed = get_payable_amount(doc, amount)
		if recomputed != pay_amount:
			pay_amount, payload = recomputed, build(recomputed, reference)

	currency = (payload.get("total_amount") or payload["amount"])["currency"]
	tp = frappe.get_doc(
		{
			"doctype": PAYMENT_DOCTYPE,
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"company": doc.company,
			"customer": doc.get("customer"),
			"channel": channel,
			"lang": lang,
			"merchant_reference": reference,
			"request_state": "Sent",
			"status": NEW,
			"amount": pay_amount,
			"currency": currency,
			"is_test": 1 if is_sandbox(account) else 0,
			"payment_type": payload.get("payment_type"),
			"pos_profile": pos_profile,
			"branch": store.branch,
			"device_id": device_id if channel == CHANNEL_QR else None,
			"store_code": store_code,
			"buyer_phone": payload.get("phone_number") or (payload.get("consumer") or {}).get("phone_number"),
			"success_return_url": return_urls.get("success"),
			"cancel_return_url": return_urls.get("cancel"),
			"failure_return_url": return_urls.get("failure"),
		}
	).insert(ignore_permissions=True)
	frappe.db.commit()

	client = TamaraClient(account)
	try:
		if channel == CHANNEL_QR:
			response = client.create_instore_qr(payload, device_id)
		elif channel == CHANNEL_SMS:
			response = client.create_instore_sms(payload)
		else:
			response = client.create_checkout(payload)
	except TamaraAPIError as e:
		log_api_error("Tamara session creation failed", e, {"tamara_payment": tp.name})
		if e.is_connection_error or (e.status_code or 500) >= 500:
			# It may have been created. The scheduler looks it up by its reference.
			tp.db_set("request_state", "Unknown")
			frappe.db.commit()
			frappe.throw(message("unknown", lang), title=_("Payment not verified"))
		tp.db_set({"request_state": "Refused", "status": CANCELED})
		frappe.db.commit()
		frappe.throw(_unavailable_message(lang), title=_("Tamara unavailable"))

	checkout_url = response.get("checkout_deeplink") or response.get("checkout_url")
	if not response.get("order_id") or not checkout_url:
		frappe.log_error(title="Tamara session without a link", message=dumps(response), defer_insert=True)
		tp.db_set("request_state", "Unknown")
		frappe.db.commit()
		frappe.throw(message("unknown", lang), title=_("Payment not verified"))

	tp.request_state = "Created"
	tp.order_id = response["order_id"]
	tp.checkout_id = response.get("checkout_id")
	tp.checkout_url = checkout_url
	tp.qr_code = make_qr_data_uri(checkout_url) if channel == CHANNEL_QR else None
	tp.save(ignore_permissions=True)
	after_change(tp)
	return summarize(tp)


def cancel_open_sessions(reference_doctype: str, reference_name: str):
	open_sessions = frappe.get_all(
		PAYMENT_DOCTYPE,
		filters={
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"status": NEW,
			"order_id": ["is", "set"],
		},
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
	tp.verification_error = find_mismatch(tp, data)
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
	if not tp.paid_at and compute_outcome(tp.status, tp.channel) == "paid" and not tp.verification_error:
		tp.paid_at = now_datetime()
	tp.raw_order = dumps(data)


def _rows_total(rows) -> float:
	return flt(sum(flt(row.amount) for row in rows if row.get("state") in (None, "", "Succeeded")), 2)


def _merge_rows(tp, table: str, id_field: str, entries: list):
	"""Upsert captures/refunds by Tamara id."""
	existing = {row.get(id_field): row for row in tp.get(table)}
	for entry in entries:
		if not isinstance(entry, dict) or not entry.get(id_field):
			continue
		row = existing.get(entry[id_field])
		if not row and table == "refunds":
			row = _find_undetermined_refund(tp, entry)
		row = row or tp.append(table, {id_field: entry[id_field]})
		row.set(id_field, entry[id_field])
		row.amount = _amount(entry.get("total_amount"))
		if table == "refunds":
			row.state = "Succeeded"
		row.tamara_created_at = from_tamara_datetime(entry.get("created_at"))
		if table == "refunds":
			row.capture_id = entry.get("capture_id")


def _find_undetermined_refund(tp, entry):
	"""A refund Tamara lists that we sent but never heard back about."""
	merchant_refund_id = entry.get("merchant_refund_id")
	open_rows = [row for row in tp.refunds if row.state in ("Pending", "Unknown") and not row.refund_id]
	return next((r for r in open_rows if merchant_refund_id and r.merchant_refund_id == merchant_refund_id), None) or next(
		(r for r in open_rows if flt(r.amount, 2) == _amount(entry.get("total_amount"))), None
	)


def _recover_order(tp, client) -> bool:
	"""Look up by reference an order whose creation answer never reached us."""
	try:
		order = client.get_order_by_reference(tp.merchant_reference)
	except TamaraAPIError as e:
		if e.status_code != 404:
			raise
		# Tamara does not know it. Once the session could no longer be alive, the attempt is closed.
		if time_diff_in_seconds(now_datetime(), tp.creation) > undetermined_seconds():
			tp.request_state = "Refused"
			tp.status = CANCELED
		return False
	tp.order_id = order.get("order_id")
	tp.request_state = "Created"
	return bool(tp.order_id)


def _close_stale_refunds(tp):
	"""Tamara's order is the authority: a refund it still does not list after this long did not happen,
	and can be sent again. It keeps its merchant_refund_id for that."""
	for row in tp.refunds:
		if row.state == "Unknown" and time_diff_in_seconds(now_datetime(), row.modified or tp.modified) > undetermined_seconds():
			row.state = "Failed"


def sync_payment(name_or_order_id: str, source: str = "poll", client=None):
	"""Retrieve the order from Tamara and process it (authorise, capture, settle). Idempotent."""
	tp = get_tamara_payment(name_or_order_id)
	settings = get_settings()
	client = client or TamaraClient(account_for(tp.company, settings))
	_lock(tp)
	if not tp.order_id and not _recover_order(tp, client):
		return _finish_sync(tp, source)
	order = client.get_order(tp.order_id)
	apply_order_data(tp, order)
	_close_stale_refunds(tp)
	_process(tp, settings, client, order)
	return _finish_sync(tp, source)


def _finish_sync(tp, source):
	_set_internal_status(tp)
	tp.last_synced_at = now_datetime()
	tp.last_sync_source = source
	tp.save(ignore_permissions=True)
	after_change(tp)
	if tp.get("refunds"):
		from .refunds import follow_refund_rows

		follow_refund_rows(tp.name)
	# Also persist when triggered from a GET request (redirect pages, status polling).
	frappe.local.flags.commit = True
	return tp


def sync_payment_as_system(name_or_order_id: str, source: str):
	"""For guest requests (webhooks, redirect pages): accounting entries are made as Administrator."""
	with as_administrator():
		return sync_payment(name_or_order_id, source=source)


def sync_payment_job(tamara_payment: str):
	"""Background job after an invoice is submitted."""
	sync_payment_as_system(tamara_payment, source="after_submit")


def _reference_cancelled(tp) -> bool:
	return frappe.db.get_value(tp.reference_doctype, tp.reference_name, "docstatus") == 2


def _process(tp, settings, client, order):
	if tp.verification_error:
		frappe.log_error(title=f"Tamara order does not match {tp.name}", message=tp.verification_error)
		return
	# In-store orders are captured by Tamara. Calling authorise or capture on them is an error.
	if tp.channel in IN_STORE_CHANNELS:
		settle(tp, settings)
		return
	if tp.status == APPROVED and not settings.get("auto_authorise") and not _reference_cancelled(tp):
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
	if not settings.get("create_payment_entry") or tp.verification_error:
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
	_update_posting_state(tp, settings, bool(errors))


def _update_posting_state(tp, settings, failed: bool):
	"""The money is safe at Tamara whatever happens here: a failed entry is retried, never a failed payment."""
	if flt(tp.captured_amount) <= 0:
		tp.erp_posting_state = None
	elif tp.payment_entry or tp.settled_in_invoice:
		tp.erp_posting_state = "Posted"
		tp.next_posting_retry = None
	elif failed:
		tp.erp_posting_state = "Failed"
		tp.posting_attempts = cint(tp.posting_attempts) + 1
		wait_minutes = min(5 * 2 ** cint(tp.posting_attempts), 24 * 60)
		within_limit = tp.posting_attempts < get_int_setting("max_attempts", 5, settings)
		tp.next_posting_retry = add_to_date(now_datetime(), minutes=wait_minutes) if within_limit else None
	else:
		# The invoice is still a draft: it posts when the cashier submits it.
		tp.erp_posting_state = "Pending"
	_set_internal_status(tp)


def _set_internal_status(tp):
	if tp.verification_error:
		tp.internal_status = "Needs Verification"
	elif compute_outcome(tp.status, tp.channel) == "paid" and tp.erp_posting_state in ("Pending", "Failed"):
		tp.internal_status = PAID_POSTING_PENDING
	else:
		tp.internal_status = {
			"pending": "Pending",
			"paid": "Paid",
			"cancelled": "Cancelled",
			"failed": "Declined",
		}[compute_outcome(tp.status, tp.channel)]


def retry_posting(name_or_order_id: str):
	"""Manual retry: starts the automatic attempts over."""
	tp = get_tamara_payment(name_or_order_id)
	frappe.db.set_value(
		PAYMENT_DOCTYPE, tp.name, {"posting_attempts": 0, "next_posting_retry": None}, update_modified=False
	)
	return sync_payment(tp.name, source="retry_posting")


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
	"""Cashier cancel / session timeout. Only an order the customer has not finished can be ended.
	A void is never taken as the result: the order is read back, as the customer may have just paid."""
	tp = get_tamara_payment(name_or_order_id)
	settings = get_settings()
	account = account_for(tp.company, settings)
	client = TamaraClient(account)
	_lock(tp)
	if not tp.order_id and not _recover_order(tp, client):
		tp.save(ignore_permissions=True)
		if tp.request_state in ("Sent", "Unknown"):
			frappe.db.commit()
			frappe.throw(message("unknown", tp.lang), title=_("Payment not verified"))
		return tp
	order = None
	if tp.status == NEW:
		order = client.get_order(tp.order_id)
		apply_order_data(tp, order)
	ended = False
	if tp.status == NEW:
		if tp.channel in IN_STORE_CHANNELS and tp.checkout_id:
			try:
				client.void_session(tp.checkout_id, tp.order_id, tp.store_code)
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
	client = TamaraClient(account_for(tp.company, settings))
	_lock(tp)
	apply_order_data(tp, client.get_order(tp.order_id))
	if tp.channel in IN_STORE_CHANNELS and tp.status not in PENDING_STATUSES:
		frappe.throw(_("In-store orders are captured at payment. Use a refund."))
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
	if tp.channel in IN_STORE_CHANNELS:
		frappe.throw(_("Tamara captures in-store orders itself."))
	settings = get_settings()
	client = TamaraClient(account_for(tp.company, settings))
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


def refund_payment(
	name_or_order_id: str,
	amount,
	reason: str | None = None,
	credit_note: str | None = None,
	merchant_refund_id: str | None = None,
):
	"""Refund a captured amount. The attempt is committed before the call. A dropped answer leaves it
	Unknown: further refunds wait until the order shows whether it went through, never a blind repeat."""
	tp = get_tamara_payment(name_or_order_id)
	settings = get_settings()
	client = TamaraClient(account_for(tp.company, settings))
	_lock(tp)
	apply_order_data(tp, client.get_order(tp.order_id))
	_close_stale_refunds(tp)
	if any(row.state in ("Pending", "Unknown") for row in tp.refunds):
		tp.save(ignore_permissions=True)
		frappe.db.commit()
		frappe.throw(
			_("An earlier refund is not verified yet. It is checked again automatically."),
			title=_("Refund not confirmed"),
		)

	available = dec(tp.captured_amount) - dec(tp.refunded_amount)
	if available <= 0:
		frappe.throw(_("Only captured orders can be refunded. Use Cancel to release an uncaptured order."))
	amount = flt(amount, 2)
	if dec(amount) <= 0 or dec(amount) > available:
		frappe.throw(_("Refund amount must be between 0 and {0}.").format(available))
	if credit_note:
		_validate_credit_note(tp, credit_note)

	comment = clip(reason) or (f"Credit note {credit_note}" if credit_note else f"Refund for {tp.reference_name}")
	failed = next((r for r in tp.refunds if r.state == "Failed" and flt(r.amount, 2) == amount), None)
	row = failed or tp.append(
		"refunds", {"merchant_refund_id": merchant_refund_id or f"{tp.name}-R{len(tp.refunds) + 1}", "amount": amount}
	)
	if merchant_refund_id:
		row.merchant_refund_id = merchant_refund_id
	row.state = "Pending"
	row.comment = comment
	row.credit_note = credit_note
	row.requested_by = frappe.session.user
	tp.save(ignore_permissions=True)
	frappe.db.commit()

	try:
		result = client.refund(tp.order_id, money(amount, tp.currency), comment, row.merchant_refund_id)
	except TamaraAPIError as e:
		log_api_error("Tamara refund failed", e, {"tamara_payment": tp.name})
		refused = not e.is_connection_error and (e.status_code or 500) < 500
		row.state = "Failed" if refused else "Unknown"
		_read_back(tp, client)
		tp.save(ignore_permissions=True)
		frappe.db.commit()
		if row.state != "Succeeded":
			frappe.throw(
				_("Tamara refused the refund.")
				if refused
				else _("Tamara did not confirm the refund. It is checked again automatically; do not repeat it."),
				title=_("Refund not confirmed"),
			)
		settle(tp, settings)
		return _finish_sync(tp, "refund")

	row.state = "Succeeded"
	row.refund_id = result.get("refund_id")
	row.capture_id = result.get("capture_id")
	_read_back(tp, client)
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
	outcome = compute_outcome(tp.status, tp.channel)
	unverified = tp.request_state in ("Sent", "Unknown") or bool(tp.verification_error)
	if unverified:
		outcome = "pending"
		key = "unknown"
	else:
		key = {"pending": "pending", "paid": "success", "cancelled": "cancel", "failed": "failed"}[outcome]
	is_open = tp.status == NEW
	return {
		"name": tp.name,
		"order_id": tp.order_id,
		"channel": tp.channel,
		"status": tp.status,
		"outcome": outcome,
		"unverified": unverified,
		"is_final": outcome != "pending",
		"message": message(key, tp.lang),
		"amount": flt(tp.amount, 2),
		"currency": tp.currency,
		"captured_amount": flt(tp.captured_amount, 2),
		"refunded_amount": flt(tp.refunded_amount, 2),
		"canceled_amount": flt(tp.canceled_amount, 2),
		"remaining_refundable": float(max(dec(tp.captured_amount) - dec(tp.refunded_amount), dec(0))),
		"internal_status": tp.internal_status,
		"erp_posting_state": tp.erp_posting_state,
		"is_test": tp.is_test,
		"checkout_url": tp.checkout_url if is_open else None,
		"qr_code": tp.qr_code if is_open else None,
		"buyer_phone": tp.buyer_phone,
		"timeout_seconds": get_session_minutes() * 60 if tp.channel == CHANNEL_SMS else None,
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
	best = next((r for r in rows if compute_outcome(r.status, r.channel) == "paid"), None) or (rows[0] if rows else None)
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
