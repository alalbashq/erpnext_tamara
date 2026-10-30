# Copyright (c) 2026, Albashq Alshwmy and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, get_url

from tamara.payments.utils import (
	API_BASE_URLS,
	SESSION_DEFAULT_MINUTES,
	get_webhook_url,
)


class TamaraSettings(Document):
	def onload(self):
		# Show the server links even before the first save.
		self.fill_defaults()

	def fill_defaults(self) -> bool:
		"""Server-derived links are always refreshed; editable defaults only fill empty fields.
		Returns True when something changed."""
		environment = self.environment if self.environment in API_BASE_URLS else "Sandbox"
		values = {
			"environment": environment,
			"webhook_url": get_webhook_url(),
			"api_base_url": API_BASE_URLS[environment],
		}
		defaults = {
			"success_url": get_url("/tamara/success"),
			"cancel_url": get_url("/tamara/cancel"),
			"failure_url": get_url("/tamara/failure"),
			"allowed_return_urls": get_url("/"),
			"shipping_company": "In-store",
		}
		values.update({k: v for k, v in defaults.items() if not (self.get(k) or "").strip()})
		if not cint(self.session_timeout):
			values["session_timeout"] = SESSION_DEFAULT_MINUTES

		changed = False
		for fieldname, value in values.items():
			if self.get(fieldname) != value:
				self.set(fieldname, value)
				changed = True
		return changed

	def validate(self):
		self.fill_defaults()
		companies = [row.company for row in self.merchant_accounts]
		if len(companies) != len(set(companies)):
			frappe.throw(_("A company can have one Tamara merchant account."))
		self.validate_go_live()
		self.validate_accounts()
		if self.enabled and not self.api_token:
			frappe.throw(_("Set the API Token before enabling Tamara."))
		if self._token_changed() and self.webhook_id:
			self.webhook_id = None
			frappe.msgprint(
				_("The API Token or environment changed. Register the webhook again."),
				indicator="orange",
				alert=True,
			)
		if self.enabled:
			self.warn_missing_accounts()

	def validate_go_live(self):
		production = [self, *self.merchant_accounts]
		if any(row.environment == "Production" for row in production) and not self.go_live_approved:
			frappe.throw(_("Production needs Approved for Production, after the sandbox tests pass."))
		before = self.get_doc_before_save()
		if self.go_live_approved and not (before and before.go_live_approved):
			frappe.only_for("System Manager")

	def validate_accounts(self):
		for row in self.merchant_accounts:
			for field in (
				"tamara_clearing_account",
				"tamara_fees_account",
				"fees_vat_account",
				"settlement_bank_account",
			):
				account = row.get(field)
				if account and frappe.db.get_value("Account", account, "company") != row.company:
					frappe.throw(_("Row {0}: account {1} is not of company {2}.").format(row.idx, account, row.company))

	def _token_changed(self) -> bool:
		before = self.get_doc_before_save()
		if not before:
			return False
		typed = self.api_token and set(self.api_token) != {"*"}
		return bool(typed) or before.environment != self.environment

	def warn_missing_accounts(self):
		if not self.mode_of_payment:
			return
		configured = set(
			frappe.get_all(
				"Mode of Payment Account", filters={"parent": self.mode_of_payment}, pluck="company"
			)
		)
		missing = [c for c in frappe.get_all("Company", pluck="name") if c not in configured]
		if missing:
			frappe.msgprint(
				_("Mode of Payment {0} has no default account for: {1}").format(
					self.mode_of_payment, ", ".join(missing)
				),
				indicator="orange",
				alert=True,
			)
