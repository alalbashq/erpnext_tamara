frappe.ui.form.on("Tamara Refund Request", {
	refresh(frm) {
		if (frm.doc.state !== "Pending Approval") return;
		const decide = (method, label) =>
			frappe.prompt(
				[{ fieldname: "note", fieldtype: "Data", label: __("Note") }],
				(values) =>
					frappe
						.call({
							method: `tamara.payments.api.${method}`,
							args: { request: frm.doc.name, note: values.note },
							freeze: true,
						})
						.then(() => frm.reload_doc()),
				label
			);
		// The server checks the role and the company on every decision.
		if (frm.doc.requested_by === frappe.session.user && frappe.session.user !== "Administrator") {
			frm.add_custom_button(__("Withdraw Request"), () => decide("reject_refund", __("Withdraw Request")));
			return;
		}
		frm.add_custom_button(__("Approve and Send"), () => decide("approve_refund", __("Approve refund")));
		frm.add_custom_button(__("Reject"), () => decide("reject_refund", __("Reject refund")));
	},
});
