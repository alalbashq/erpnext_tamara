"""Events received from Tamara and how processing went. Errors are shown as stored, tokens are never kept."""

import frappe
from frappe import _


def execute(filters=None):
	filters = frappe._dict(filters or {})
	conditions = {}
	for field in ("processing_status", "company", "tamara_payment"):
		if filters.get(field):
			conditions[field] = filters[field]
	if filters.from_date and filters.to_date:
		conditions["creation"] = ["between", [filters.from_date, f"{filters.to_date} 23:59:59"]]
	rows = frappe.get_all(
		"Tamara Event",
		filters=conditions,
		fields=[
			"name",
			"creation",
			"event_type",
			"order_id",
			"company",
			"tamara_payment",
			"processing_status",
			"attempts",
			"last_attempt",
			"next_retry",
			"last_error",
		],
		order_by="creation desc",
		limit=2000,
	)
	for row in rows:
		row.last_error = (row.last_error or "").strip().splitlines()[-1][:200] if row.last_error else ""
	return _columns(), rows


def _columns():
	return [
		{"fieldname": "name", "label": _("Event"), "fieldtype": "Link", "options": "Tamara Event", "width": 110},
		{"fieldname": "creation", "label": _("Received"), "fieldtype": "Datetime", "width": 160},
		{"fieldname": "event_type", "label": _("Type"), "fieldtype": "Data", "width": 140},
		{"fieldname": "order_id", "label": _("Tamara Order ID"), "fieldtype": "Data", "width": 200},
		{"fieldname": "company", "label": _("Company"), "fieldtype": "Link", "options": "Company", "width": 140},
		{"fieldname": "tamara_payment", "label": _("Tamara Payment"), "fieldtype": "Link", "options": "Tamara Payment", "width": 110},
		{"fieldname": "processing_status", "label": _("Status"), "fieldtype": "Data", "width": 110},
		{"fieldname": "attempts", "label": _("Attempts"), "fieldtype": "Int", "width": 70},
		{"fieldname": "last_attempt", "label": _("Last Attempt"), "fieldtype": "Datetime", "width": 160},
		{"fieldname": "next_retry", "label": _("Next Retry"), "fieldtype": "Datetime", "width": 160},
		{"fieldname": "last_error", "label": _("Last Error"), "fieldtype": "Data", "width": 300},
	]
