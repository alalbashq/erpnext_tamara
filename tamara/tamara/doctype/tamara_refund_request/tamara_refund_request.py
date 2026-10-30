# Copyright (c) 2026, Albashq Alshwmy and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class TamaraRefundRequest(Document):
	"""Changed only through tamara.payments.refunds, which checks the rules on every step."""

	pass
