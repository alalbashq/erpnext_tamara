"""Accounting entries for Tamara payments.

Money from Tamara lands in the account of the Tamara Mode of Payment (a clearing /
receivable-from-Tamara account), never in the company cash account.
"""

import frappe
from frappe import _
from frappe.utils import flt, nowdate


def get_tamara_account(company: str, settings) -> tuple[str, str]:
	from erpnext.accounts.doctype.sales_invoice.sales_invoice import get_bank_cash_account

	mode_of_payment = settings.get("mode_of_payment")
	if not mode_of_payment:
		frappe.throw(_("Set the Tamara Mode of Payment in Tamara Settings."))
	account = (get_bank_cash_account(mode_of_payment, company) or {}).get("account")
	if not account:
		frappe.throw(
			_("Set the default account for Mode of Payment {0} in company {1}.").format(
				mode_of_payment, company
			)
		)
	return mode_of_payment, account


def _existing_entry(reference_no: str, payment_type: str) -> str | None:
	return frappe.db.get_value(
		"Payment Entry",
		{"reference_no": reference_no, "payment_type": payment_type, "docstatus": 1},
		"name",
	)


def create_receipt(tp, reference_doc, amount: float, settings) -> str:
	"""Receive the captured amount against the invoice / order (idempotent by order id)."""
	from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

	existing = _existing_entry(tp.order_id, "Receive")
	if existing:
		return existing

	mode_of_payment, account = get_tamara_account(reference_doc.company, settings)
	pe = get_payment_entry(
		reference_doc.doctype, reference_doc.name, party_amount=flt(amount, 2), bank_account=account
	)
	pe.mode_of_payment = mode_of_payment
	pe.paid_to = account
	pe.bank_account = None
	pe.reference_no = tp.order_id
	pe.reference_date = nowdate()
	pe.remarks = _("Tamara order {0} ({1}) for {2} {3}").format(
		tp.order_id, tp.name, _(reference_doc.doctype), reference_doc.name
	)
	# Anything above the current outstanding stays unallocated (customer advance).
	for ref in pe.get("references") or []:
		ref.allocated_amount = min(flt(ref.allocated_amount), max(flt(ref.outstanding_amount), 0))
	pe.flags.ignore_permissions = True
	pe.insert()
	pe.submit()
	return pe.name


def create_refund_payment(tp, refund_row, settings) -> str | None:
	"""Pay the refunded amount against the credit note. Returns None when nothing is due."""
	from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

	credit_note = frappe.get_doc("Sales Invoice", refund_row.credit_note)
	if flt(credit_note.outstanding_amount) >= 0:
		# Already settled inside the credit note (e.g. a POS return with its own payment rows).
		return None

	existing = _existing_entry(refund_row.refund_id, "Pay")
	if existing:
		return existing

	amount = min(flt(refund_row.amount, 2), abs(flt(credit_note.outstanding_amount, 2)))
	mode_of_payment, account = get_tamara_account(credit_note.company, settings)
	pe = get_payment_entry("Sales Invoice", credit_note.name, party_amount=-amount, bank_account=account)
	pe.mode_of_payment = mode_of_payment
	pe.paid_from = account
	pe.bank_account = None
	pe.reference_no = refund_row.refund_id
	pe.reference_date = nowdate()
	pe.remarks = _("Tamara refund {0} for order {1} ({2})").format(
		refund_row.refund_id, tp.order_id, credit_note.name
	)
	pe.flags.ignore_permissions = True
	pe.insert()
	pe.submit()
	return pe.name
