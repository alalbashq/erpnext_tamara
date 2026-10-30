# Copyright (c) 2026, Albashq Alshwmy and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class TamaraWebhookLog(Document):
	@staticmethod
	def clear_old_logs(days=90):
		from frappe.query_builder import Interval
		from frappe.query_builder.functions import Now

		import frappe

		table = frappe.qb.DocType("Tamara Webhook Log")
		frappe.db.delete(table, filters=(table.creation < (Now() - Interval(days=days))))
