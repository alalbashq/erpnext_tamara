// Copyright (c) 2026, Albashq Alshwmy and contributors
// For license information, please see license.txt

frappe.ui.form.on("Tamara Settings", {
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
