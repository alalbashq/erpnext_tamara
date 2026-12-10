"""What needs attention between Tamara's orders and ERPNext's records."""

import frappe
from frappe import _
from frappe.utils import flt

from tamara.payments.utils import APPROVED, AUTHORISED, PAYMENT_DOCTYPE


def execute(filters=None):
	filters = frappe._dict(filters or {})
	return _columns(), _rows(filters)


def _columns():
	return [
		{"fieldname": "name", "label": _("Tamara Payment"), "fieldtype": "Link", "options": PAYMENT_DOCTYPE, "width": 120},
		{"fieldname": "reference_doctype", "label": _("Reference DocType"), "fieldtype": "Data", "width": 110, "hidden": 1},
		{"fieldname": "reference_name", "label": _("Reference"), "fieldtype": "Dynamic Link", "options": "reference_doctype", "width": 170},
		{"fieldname": "channel", "label": _("Channel"), "fieldtype": "Data", "width": 110},
		{"fieldname": "branch", "label": _("Branch"), "fieldtype": "Link", "options": "Branch", "width": 120},
		{"fieldname": "store_code", "label": _("Store Code"), "fieldtype": "Data", "width": 100},
		{"fieldname": "status", "label": _("Status"), "fieldtype": "Data", "width": 130},
		{"fieldname": "amount", "label": _("Amount"), "fieldtype": "Currency", "width": 110},
		{"fieldname": "captured_amount", "label": _("Captured Amount"), "fieldtype": "Currency", "width": 110},
		{"fieldname": "refunded_amount", "label": _("Refunded Amount"), "fieldtype": "Currency", "width": 110},
		{"fieldname": "payment_entry", "label": _("Payment Entry"), "fieldtype": "Link", "options": "Payment Entry", "width": 150},
		{"fieldname": "order_id", "label": _("Tamara Order ID"), "fieldtype": "Data", "width": 200},
		{"fieldname": "issue", "label": _("Issue"), "fieldtype": "Data", "width": 300},
	]


def _rows(filters):
	conditions = {}
	if filters.company:
		conditions["company"] = filters.company
	if filters.branch:
		conditions["branch"] = filters.branch
	if filters.from_date and filters.to_date:
		conditions["creation"] = ["between", [filters.from_date, f"{filters.to_date} 23:59:59"]]
	rows = frappe.get_all(
		PAYMENT_DOCTYPE,
		filters=conditions,
		fields=[
			"name",
			"reference_doctype",
			"reference_name",
			"channel",
			"branch",
			"store_code",
			"status",
			"amount",
			"captured_amount",
			"refunded_amount",
			"payment_entry",
			"settled_in_invoice",
			"order_id",
			"request_state",
			"verification_error",
			"settlement_error",
			"erp_posting_state",
		],
		order_by="creation desc",
		limit=5000,
	)
	undetermined = set(
		frappe.get_all(
			"Tamara Payment Refund",
			filters={"state": ["in", ["Pending", "Unknown"]]},
			pluck="parent",
		)
	)
	for row in rows:
		row.issue = _issue(row, row.name in undetermined)
	return [row for row in rows if row.issue or not filters.issues_only]


def _issue(row, refund_undetermined) -> str:
	if row.verification_error:
		return _("Does not match the request: {0}").format(row.verification_error)
	if row.request_state in ("Sent", "Unknown"):
		return _("Tamara's answer did not arrive")
	if refund_undetermined:
		return _("A refund is not verified")
	if row.settlement_error or row.erp_posting_state == "Failed":
		return _("Paid / ERP Posting Pending: the accounting entry failed")
	if row.erp_posting_state == "Pending":
		return _("Paid / ERP Posting Pending: the invoice is not submitted")
	if row.status in (APPROVED, AUTHORISED):
		return _("Not captured, so Tamara will not settle it")
	if flt(row.captured_amount) > 0 and not row.payment_entry and not row.settled_in_invoice:
		return _("Captured but not recorded in the accounts")
	return ""
