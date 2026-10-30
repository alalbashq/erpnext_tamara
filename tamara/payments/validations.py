"""Document hooks: an invoice may carry a Tamara payment row only if Tamara really approved it."""

import frappe
from frappe import _
from frappe.utils import flt

from .service import confirmed_amount, get_reference_payments
from .utils import PAID_STATUSES, PAYMENT_DOCTYPE, account_for, clip, get_settings


def _tamara_rows(doc, mode_of_payment):
	return [row for row in doc.get("payments") or [] if row.mode_of_payment == mode_of_payment]


def validate_tamara_payment_rows(doc, method=None):
	"""before_submit (Sales Invoice / POS Invoice)."""
	settings = get_settings()
	mode_of_payment = settings.get("mode_of_payment")
	if not settings.get("enabled") or not mode_of_payment or doc.get("is_return"):
		return
	claimed = flt(sum(flt(row.amount) for row in _tamara_rows(doc, mode_of_payment)), 2)
	if claimed <= 0:
		return
	approved = flt(sum(confirmed_amount(tp) for tp in get_reference_payments(doc.doctype, doc.name)), 2)
	if claimed > approved + 0.01:
		frappe.throw(
			_(
				"The {0} payment of {1} is not confirmed by Tamara (approved: {2}). Complete the Tamara payment first."
			).format(mode_of_payment, claimed, approved),
			title=_("Tamara payment not confirmed"),
		)


def mark_settled_in_invoice(doc, method=None):
	"""on_submit: the invoice's own payment rows record the Tamara money — no extra Payment Entry."""
	settings = get_settings()
	mode_of_payment = settings.get("mode_of_payment")
	if not settings.get("enabled") or not mode_of_payment or not _tamara_rows(doc, mode_of_payment):
		return
	for tp in get_reference_payments(doc.doctype, doc.name):
		if confirmed_amount(tp) > 0 and not tp.payment_entry:
			frappe.db.set_value(PAYMENT_DOCTYPE, tp.name, "settled_in_invoice", 1, update_modified=False)


def sync_tamara_after_submit(doc, method=None):
	"""on_submit: an invoice paid with Tamara while still a draft (no Tamara payment row) gets its
	Payment Entry now. Runs after commit so a Tamara hiccup never blocks the submit."""
	if not get_settings().get("enabled") or doc.get("is_return"):
		return
	for tp in get_reference_payments(doc.doctype, doc.name):
		if confirmed_amount(tp) > 0 and not tp.payment_entry and not tp.settled_in_invoice:
			frappe.enqueue(
				"tamara.payments.service.sync_payment_job",
				queue="short",
				tamara_payment=tp.name,
				enqueue_after_commit=True,
			)


def follow_amendment(doc, method=None):
	"""on_submit of an amended invoice / order: move its Tamara payments to the new document and
	update the order reference at Tamara."""
	if not doc.get("amended_from") or not get_settings().get("enabled"):
		return
	from .client import TamaraAPIError, TamaraClient
	from .service import log_api_error

	client = None
	for tp in get_reference_payments(doc.doctype, doc.amended_from):
		if tp.status not in PAID_STATUSES:
			continue
		client = client or TamaraClient(account_for(doc.company))
		values = {"reference_name": doc.name}
		reference = clip(f"{doc.name}-{tp.name}")
		try:
			client.update_reference_id(tp.order_id, reference)
			values["merchant_reference"] = reference
		except TamaraAPIError as e:
			log_api_error("Tamara order reference update failed", e, {"tamara_payment": tp.name})
		frappe.db.set_value(PAYMENT_DOCTYPE, tp.name, values, update_modified=False)
