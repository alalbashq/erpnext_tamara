"""Document hooks: an invoice may carry a Tamara payment row only if Tamara really approved it."""

import frappe
from frappe import _
from frappe.utils import cint, flt

from .service import confirmed_amount, get_reference_payments
from .utils import PAID_STATUSES, PAYMENT_DOCTYPE, account_for, clip, dec, get_settings


def _tamara_rows(doc, mode_of_payment):
	return [row for row in doc.get("payments") or [] if row.mode_of_payment == mode_of_payment]


def validate_tamara_payment_rows(doc, method=None):
	"""before_submit (Sales Invoice / POS Invoice)."""
	settings = get_settings()
	mode_of_payment = settings.get("mode_of_payment")
	if not settings.get("enabled") or not mode_of_payment:
		return
	if doc.get("is_return"):
		_check_return_goes_back_through_tamara(doc, mode_of_payment)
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
	# The row must carry all of it: anything left out would be money taken and recorded nowhere.
	if claimed < approved - 0.01:
		frappe.throw(
			_("Tamara confirmed {0} but the {1} row says {2}.").format(approved, mode_of_payment, claimed),
			title=_("Tamara payment not confirmed"),
		)
	_check_tenders_cover_the_invoice(doc)


def _check_return_goes_back_through_tamara(doc, mode_of_payment):
	"""A till's return settles in its own payment rows. What Tamara took goes back through Tamara and
	never as cash. Credit notes without payment rows are refunded from the desk instead."""
	if not doc.get("return_against") or not doc.get("payments"):
		return
	from .refunds import refundable_on_invoice

	refundable = dec(refundable_on_invoice(doc.return_against))
	total = abs(dec(doc.get("rounded_total") if not cint(doc.get("disable_rounded_total")) and doc.get("rounded_total") else doc.grand_total))
	row = abs(dec(sum(flt(r.amount) for r in _tamara_rows(doc, mode_of_payment))))
	expected = min(total, refundable)
	if row != expected:
		frappe.throw(
			_("{0} of this return must go back through Tamara, which took that amount. The return has {1}.").format(expected, row),
			title=_("Return through Tamara"),
		)


def _check_tenders_cover_the_invoice(doc):
	"""sum(tenders) == invoice total when a Tamara sale completes; cash above it is change."""
	total = dec(doc.get("rounded_total") if not cint(doc.get("disable_rounded_total")) and doc.get("rounded_total") else doc.grand_total)
	tendered = dec(sum(flt(row.amount) for row in doc.get("payments") or [])) - dec(doc.get("change_amount"))
	if tendered != total:
		frappe.throw(
			_("The payments add up to {0} but the invoice total is {1}.").format(tendered, total),
			title=_("Payments do not match the total"),
		)


def mark_settled_in_invoice(doc, method=None):
	"""on_submit: the invoice's own payment rows record the Tamara money — no extra Payment Entry."""
	settings = get_settings()
	mode_of_payment = settings.get("mode_of_payment")
	if not settings.get("enabled") or not mode_of_payment or not _tamara_rows(doc, mode_of_payment):
		return
	for tp in get_reference_payments(doc.doctype, doc.name):
		if confirmed_amount(tp) > 0 and not tp.payment_entry:
			frappe.db.set_value(
				PAYMENT_DOCTYPE,
				tp.name,
				{"settled_in_invoice": 1, "erp_posting_state": "Posted", "internal_status": "Paid"},
				update_modified=False,
			)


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


def validate_pos_profile_branch(doc, method=None):
	"""A POS Profile's branch must be of its company, where Branch has a company on this site."""
	branch = doc.get("branch")
	if not branch or not frappe.get_meta("Branch").has_field("company"):
		return
	company = frappe.db.get_value("Branch", branch, "company")
	if company and doc.company and company != doc.company:
		frappe.throw(_("Branch {0} is of company {1}, not {2}.").format(branch, company, doc.company))
