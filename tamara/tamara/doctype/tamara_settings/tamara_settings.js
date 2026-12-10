// Copyright (c) 2026, Albashq Alshwmy and contributors
// For license information, please see license.txt

frappe.ui.form.on("Tamara Settings", {
	setup(frm) {
		for (const field of [
			"tamara_clearing_account",
			"tamara_fees_account",
			"fees_vat_account",
			"settlement_bank_account",
		]) {
			frm.set_query(field, "merchant_accounts", (doc, cdt, cdn) => ({
				filters: { company: locals[cdt][cdn].company, is_group: 0 },
			}));
		}
		frm.set_query("pos_profile", "stores", (doc, cdt, cdn) => {
			const company = locals[cdt][cdn].for_company;
			return company ? { filters: { company } } : {};
		});
	},
	refresh(frm) {
		frm.add_custom_button(__("Test connection"), () =>
			frappe
				.call({
					method: "tamara.payments.api.test_connection",
					freeze: true,
					freeze_message: __("Checking…"),
				})
				.then(({ message }) => {
					frappe.msgprint({
						title: __("Tamara connection"),
						indicator: message.ok ? "green" : "orange",
						message: frappe.utils.escape_html(message.status).replace(/\n/g, "<br>"),
					});
					frm.reload_doc();
				})
		);
		frm.add_custom_button(__("Register webhook"), () =>
			frappe
				.call({
					method: "tamara.payments.api.register_webhook",
					freeze: true,
					freeze_message: __("Registering…"),
				})
				.then(() => {
					frappe.show_alert({ message: __("Webhook registered"), indicator: "green" });
					frm.reload_doc();
				})
		);
	},
});
