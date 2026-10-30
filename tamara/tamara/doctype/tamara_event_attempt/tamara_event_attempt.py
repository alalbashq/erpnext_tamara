# Copyright (c) 2026, Albashq Alshwmy and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class TamaraEventAttempt(Document):
	def on_trash(self):
		import frappe

		frappe.throw(frappe._("Tamara event attempts cannot be deleted."))
