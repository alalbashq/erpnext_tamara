# Copyright (c) 2026, Albashq Alshwmy and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class TamaraEvent(Document):
	"""Append-only: receipts are never edited or removed from the app. Status moves through db.set_value
	in tamara.payments.events, and each processing try leaves a Tamara Event Attempt."""

	def on_update(self):
		if not self.is_new() and not self.flags.from_events:
			import frappe

			frappe.throw(frappe._("Tamara events cannot be edited."))

	def on_trash(self):
		import frappe

		frappe.throw(frappe._("Tamara events cannot be deleted."))
