// Copyright (c) 2026, Albashq Alshwmy and contributors
// For license information, please see license.txt

frappe.ui.form.on("Tamara Payment", {
	refresh(frm) {
		const doc = frm.doc;
		const is_manager = frappe.user.has_role(["System Manager", "Accounts Manager", "Tamara Manager"]);
		const act = (method, args, message) =>
			frappe
				.call({
					method: `tamara.payments.api.${method}`,
					args: Object.assign({ tamara_payment: doc.name }, args || {}),
					freeze: true,
					freeze_message: message,
				})
				.then(() => frm.reload_doc());

		if (doc.reference_doctype && doc.reference_name) {
			frm.add_custom_button(__(doc.reference_doctype), () =>
				frappe.set_route("Form", doc.reference_doctype, doc.reference_name)
			);
		}
		if (is_manager) {
			frm.add_custom_button(__("Sync from Tamara"), () => act("sync_payment", {}, __("Syncing…")));
		}
		if (doc.status === "new") {
			frm.add_custom_button(__("Cancel Session"), () =>
				frappe.confirm(__("Cancel this Tamara session?"), () =>
					act("cancel_payment", {}, __("Cancelling…"))
				)
			);
		}
		const online = !(doc.channel || "").startsWith("In-store");
		const uncaptured = flt(doc.amount) - flt(doc.canceled_amount) - flt(doc.captured_amount);
		if (online && ["authorised", "partially_captured"].includes(doc.status) && uncaptured > 0 && is_manager) {
			frm.add_custom_button(
				__("Capture"),
				() =>
					frappe.confirm(__("Capture the remaining amount?"), () =>
						act("capture_payment", {}, __("Capturing…"))
					),
				__("Actions")
			);
			frm.add_custom_button(
				__("Cancel uncaptured amount"),
				() =>
					frappe.confirm(__("Release the uncaptured amount back to the customer?"), () =>
						act("cancel_order", {}, __("Cancelling…"))
					),
				__("Actions")
			);
		}
		const refundable = flt(doc.captured_amount) - flt(doc.refunded_amount);
		if (refundable > 0 && is_manager) {
			frm.add_custom_button(
				__("Refund"),
				() =>
					frappe.prompt(
						[
							{
								fieldname: "credit_note",
								fieldtype: "Link",
								options: "Sales Invoice",
								label: __("Credit Note"),
								description: __("Recommended: the refund Payment Entry is created against it."),
								get_query: () => ({
									filters: { is_return: 1, docstatus: 1, return_against: doc.reference_name },
								}),
							},
							{
								fieldname: "amount",
								fieldtype: "Currency",
								label: __("Amount"),
								default: refundable,
								reqd: 1,
							},
							{ fieldname: "reason", fieldtype: "Data", label: __("Reason") },
						],
						(values) =>
							frappe
								.call({
									method: "tamara.payments.api.refund_payment",
									args: { tamara_payment: doc.name, ...values },
									freeze: true,
									freeze_message: __("Refunding…"),
								})
								.then(({ message }) => {
									if (message && message.message) frappe.show_alert({ message: message.message });
									frm.reload_doc();
								}),
						__("Refund through Tamara"),
						__("Refund")
					),
				__("Actions")
			);
		}
		if (is_manager && doc.erp_posting_state === "Failed") {
			frm.add_custom_button(__("Retry Posting"), () => act("retry_posting", {}, __("Posting…")), __("Actions"));
		}
		if (doc.internal_status === "Paid / ERP Posting Pending") {
			frm.set_intro(__("Tamara has the money. The accounting entry is still pending, so this is not a failed payment."), "orange");
		}
		if (doc.verification_error) {
			frm.set_intro(__("This order does not match what was requested, so no money was recorded from it."), "red");
		}
		if (["Sent", "Unknown"].includes(doc.request_state)) {
			frm.set_intro(__("Tamara's answer did not arrive. Do not start another payment until this is verified."), "orange");
		}
		if (doc.is_test) {
			frm.set_intro(__("Test payment (Tamara sandbox)."), "yellow");
		}
		if (doc.settlement_error) {
			frm.set_intro(__("Accounting entry failed — see Settlement Error. It is retried automatically."), "red");
		}
	},
});
