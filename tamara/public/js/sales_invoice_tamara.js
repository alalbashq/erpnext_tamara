// Tamara on Sales Invoice: collect a payment from a draft or submitted invoice,
// or refund from a credit note.
const TAMARA_PAID_STATUSES = ["authorised", "partially_captured", "fully_captured"];

frappe.ui.form.on("Sales Invoice", {
	refresh(frm) {
		if (!window.mysys_tamara || !mysys_tamara.is_enabled()) return;
		const doc = frm.doc;
		const open_draft = doc.docstatus === 0 && !doc.is_return && flt(doc.grand_total) > 0;
		const unpaid = doc.docstatus === 1 && !doc.is_return && flt(doc.outstanding_amount) > 0;
		// The customer already paid but the invoice was left as a draft (screen closed after paying).
		const paid_draft = open_draft && TAMARA_PAID_STATUSES.includes(doc.custom_tamara_status);
		mysys_tamara.setup_form(frm, {
			can_pay: (open_draft && !paid_draft) || unpaid,
			pay: () => mysys_tamara.pay_invoice(frm),
		});
		if (paid_draft) {
			frm.add_custom_button(__("Finish Tamara payment"), () => mysys_tamara.finish_paid_draft(frm));
		}

		const is_manager = frappe.user.has_role(["System Manager", "Accounts Manager", "Tamara Manager"]);
		if (doc.docstatus === 1 && doc.is_return && doc.return_against && is_manager) {
			frappe.db
				.get_value("Sales Invoice", doc.return_against, "custom_tamara_status")
				.then(({ message }) => {
					const status = message && message.custom_tamara_status;
					if (["partially_captured", "fully_captured", "partially_refunded"].includes(status)) {
						frm.add_custom_button(__("Refund through Tamara"), () =>
							mysys_tamara.refund_credit_note(frm)
						);
					}
				});
		}
	},
});

// Draft: save first, collect, then record the Tamara row (POS-style invoice) and offer to submit.
// Submitted: the Payment Entry is created by the server when Tamara confirms.
mysys_tamara.pay_invoice = async (frm) => {
	if (frm.is_dirty()) await frm.save();
	const doc = frm.doc;
	let phone = doc.contact_mobile || "";
	if (!phone && doc.customer) {
		const { message } = await frappe.db.get_value("Customer", doc.customer, "mobile_no");
		phone = (message && message.mobile_no) || "";
	}
	const { outcome } = await mysys_tamara.pay({
		reference_doctype: frm.doctype,
		reference_name: doc.name,
		phone,
	});
	if (outcome !== "paid") return;
	await frm.reload_doc();
	if (frm.doc.docstatus === 0) await mysys_tamara.finish_paid_draft(frm);
};

// The Tamara row is saved together with the submit, so the cashier confirms once.
mysys_tamara.finish_paid_draft = async (frm) => {
	const mode_of_payment = mysys_tamara.config().mode_of_payment;
	if (frm.doc.is_pos && mode_of_payment) {
		const payments = await mysys_tamara.call("get_reference_payments", {
			reference_doctype: frm.doctype,
			reference_name: frm.doc.name,
		});
		const paid = payments
			.filter((p) => p.outcome === "paid")
			.reduce((sum, p) => sum + flt(p.amount) - flt(p.canceled_amount) - flt(p.refunded_amount), 0);
		if (paid > 0) {
			let row = (frm.doc.payments || []).find((r) => r.mode_of_payment === mode_of_payment);
			if (!row) row = frm.add_child("payments", { mode_of_payment });
			if (!row.account) {
				const { account } = await frappe.xcall(
					"erpnext.accounts.doctype.sales_invoice.sales_invoice.get_bank_cash_account",
					{ mode_of_payment, company: frm.doc.company }
				);
				await frappe.model.set_value(row.doctype, row.name, "account", account);
			}
			await frappe.model.set_value(row.doctype, row.name, "amount", flt(paid, 2));
			frm.refresh_field("payments");
		}
	}
	frappe.show_alert({ message: __("Tamara payment received. Submit the invoice to finish."), indicator: "green" });
	frm.savesubmit();
};
