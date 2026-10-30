// Tamara on Sales Order: collect an advance from a submitted order.
frappe.ui.form.on("Sales Order", {
	refresh(frm) {
		if (!window.mysys_tamara || !mysys_tamara.is_enabled()) return;
		const doc = frm.doc;
		const total = flt(doc.rounded_total) || flt(doc.grand_total);
		const open = !["Closed", "Completed", "On Hold"].includes(doc.status);
		mysys_tamara.setup_form(frm, {
			can_pay: doc.docstatus === 1 && open && flt(doc.advance_paid) < total,
		});
	},
});
