"""One report, seven views of the settlement work. Every amount here comes from a statement or an order."""

import frappe
from frappe import _
from frappe.utils import date_diff, flt, nowdate

PAYMENT = {"fieldname": "tamara_payment", "label": _("Tamara Payment"), "fieldtype": "Link", "options": "Tamara Payment", "width": 120}
BATCH = {"fieldname": "batch", "label": _("Batch"), "fieldtype": "Link", "options": "Tamara Settlement Batch", "width": 130}
REASON = {"fieldname": "reason", "label": _("Difference"), "fieldtype": "Data", "width": 300}


def _money(fieldname, label):
	return {"fieldname": fieldname, "label": _(label), "fieldtype": "Currency", "width": 110}


def execute(filters=None):
	filters = frappe._dict(filters or {})
	view = VIEWS.get(filters.view) or _batch_exceptions
	return view(filters)


def _settled_orders(company) -> set:
	rows = frappe.db.sql(
		"""select distinct l.tamara_payment from `tabTamara Settlement Line` l
		join `tabTamara Settlement Batch` b on b.name = l.parent
		where l.tamara_payment is not null and l.line_type = 'Sale' and b.status != 'Reversed'
		and (%(company)s = '' or b.company = %(company)s)""",
		{"company": company or ""},
	)
	return {r[0] for r in rows}


def _captured(company):
	filters = {"captured_amount": [">", 0]}
	if company:
		filters["company"] = company
	return frappe.get_all(
		"Tamara Payment",
		filters=filters,
		fields=["name", "reference_name", "branch", "store_code", "order_id", "captured_amount", "refunded_amount", "paid_at", "creation"],
		order_by="creation asc",
		limit=5000,
	)


def _unsettled(filters):
	settled = _settled_orders(filters.company)
	rows = [dict(r, tamara_payment=r.name) for r in _captured(filters.company) if r.name not in settled]
	return [
		PAYMENT,
		{"fieldname": "reference_name", "label": _("Reference"), "fieldtype": "Data", "width": 170},
		{"fieldname": "branch", "label": _("Branch"), "fieldtype": "Link", "options": "Branch", "width": 120},
		{"fieldname": "store_code", "label": _("Store Code"), "fieldtype": "Data", "width": 100},
		{"fieldname": "order_id", "label": _("Tamara Order ID"), "fieldtype": "Data", "width": 200},
		_money("captured_amount", "Captured Amount"),
		{"fieldname": "paid_at", "label": _("Paid At"), "fieldtype": "Datetime", "width": 160},
	], rows


def _lines(filters, condition: str, values=None):
	return frappe.db.sql(
		f"""select l.parent as batch, l.tamara_payment, l.line_type, l.order_id, l.order_reference_id,
			l.gross_amount, l.fee, l.fee_vat, l.net_amount, l.match_status, l.difference_reason as reason
		from `tabTamara Settlement Line` l join `tabTamara Settlement Batch` b on b.name = l.parent
		where (%(company)s = '' or b.company = %(company)s) and {condition}
		order by b.creation desc limit 5000""",
		{"company": filters.company or "", **(values or {})},
		as_dict=True,
	)


LINE_COLUMNS = [
	BATCH,
	PAYMENT,
	{"fieldname": "line_type", "label": _("Type"), "fieldtype": "Data", "width": 80},
	{"fieldname": "order_id", "label": _("Tamara Order ID"), "fieldtype": "Data", "width": 200},
	_money("gross_amount", "Gross"),
	_money("fee", "Fee"),
	{"fieldname": "match_status", "label": _("Match"), "fieldtype": "Data", "width": 110},
	REASON,
]


def _mismatches(filters):
	return LINE_COLUMNS, _lines(filters, "l.match_status in ('Needs Review', 'Accepted') and l.line_type != 'Refund'")


def _refund_exceptions(filters):
	lines = _lines(filters, "l.line_type = 'Refund' and l.match_status in ('Needs Review', 'Accepted')")
	# Refunds in ERPNext that no statement has shown yet.
	known = {r[0] for r in frappe.db.sql("select refund_id from `tabTamara Settlement Line` where refund_id is not null")}
	missing = frappe.get_all(
		"Tamara Payment Refund",
		filters={"state": "Succeeded", "parenttype": "Tamara Payment"},
		fields=["parent as tamara_payment", "refund_id", "amount as gross_amount"],
		limit=5000,
	)
	for row in missing:
		if row.refund_id not in known:
			lines.append(dict(row, line_type="Refund", match_status="Missing", reason=_("Not in any statement yet")))
	return LINE_COLUMNS, lines


def _batches(filters, extra=None):
	conditions = dict(extra or {})
	if filters.company:
		conditions["company"] = filters.company
	return frappe.get_all(
		"Tamara Settlement Batch",
		filters=conditions,
		fields=[
			"name as batch",
			"company",
			"statement_reference",
			"status",
			"period_to",
			"gross_sales",
			"refunds",
			"fees",
			"fee_vat",
			"net_payable",
			"bank_received",
			"difference",
			"bank_transaction",
		],
		order_by="creation desc",
		limit=2000,
	)


BATCH_COLUMNS = [
	BATCH,
	{"fieldname": "statement_reference", "label": _("Statement"), "fieldtype": "Data", "width": 130},
	{"fieldname": "status", "label": _("Status"), "fieldtype": "Data", "width": 100},
	_money("net_payable", "Net Payable"),
	_money("bank_received", "Bank Received"),
	_money("difference", "Difference"),
	{"fieldname": "bank_transaction", "label": _("Bank Transaction"), "fieldtype": "Link", "options": "Bank Transaction", "width": 140},
]


def _bank_differences(filters):
	return BATCH_COLUMNS, [r for r in _batches(filters) if flt(r.difference) or not r.bank_transaction]


def _fee_summary(filters):
	rows = _batches(filters, {"status": ["!=", "Reversed"]})
	return [
		BATCH,
		{"fieldname": "statement_reference", "label": _("Statement"), "fieldtype": "Data", "width": 130},
		_money("gross_sales", "Gross Sales"),
		_money("refunds", "Refunds"),
		_money("fees", "Fees"),
		_money("fee_vat", "Fee VAT"),
		_money("net_payable", "Net Payable"),
	], rows


def _aging(filters):
	settled = _settled_orders(filters.company)
	today = nowdate()
	buckets = {}
	for row in _captured(filters.company):
		if row.name in settled:
			continue
		age = date_diff(today, row.creation)
		label = "0-7" if age <= 7 else "8-14" if age <= 14 else "15-30" if age <= 30 else "31+"
		bucket = buckets.setdefault(label, {"bucket": label, "orders": 0, "captured_amount": 0.0})
		bucket["orders"] += 1
		bucket["captured_amount"] = flt(bucket["captured_amount"] + flt(row.captured_amount), 2)
	return [
		{"fieldname": "bucket", "label": _("Age (days)"), "fieldtype": "Data", "width": 100},
		{"fieldname": "orders", "label": _("Orders"), "fieldtype": "Int", "width": 80},
		_money("captured_amount", "Captured Amount"),
	], [buckets[k] for k in ("0-7", "8-14", "15-30", "31+") if k in buckets]


def _batch_exceptions(filters):
	return LINE_COLUMNS, _lines(filters, "l.match_status = 'Needs Review'")


VIEWS = {
	"Unsettled Orders": _unsettled,
	"Tamara vs ERP Mismatches": _mismatches,
	"Tamara vs Bank Differences": _bank_differences,
	"Fee and VAT Summary": _fee_summary,
	"Refund Exceptions": _refund_exceptions,
	"Settlement Aging": _aging,
	"Batch Exceptions": _batch_exceptions,
}
