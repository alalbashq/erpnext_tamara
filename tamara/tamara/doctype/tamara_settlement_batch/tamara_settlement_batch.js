const TAMARA_SETTLEMENT = "tamara.payments.settlement";

frappe.ui.form.on("Tamara Settlement Batch", {
	refresh(frm) {
		if (frm.is_new()) return;
		const call = (method, args, done) =>
			frappe
				.call({ method: `${TAMARA_SETTLEMENT}.${method}`, args: { batch: frm.doc.name, ...args }, freeze: true })
				.then(({ message }) => {
					if (done) done(message);
					frm.reload_doc();
				});

		if (frm.doc.status === "Draft" && !(frm.doc.lines || []).length) {
			frm.add_custom_button(__("Import Report"), () => tamara_import_report(frm));
		}
		if (["Needs Review", "Reconciled"].includes(frm.doc.status)) {
			frm.add_custom_button(__("Reconcile Again"), () =>
				call("reconcile", {}, (result) =>
					frappe.show_alert({ message: `${__(result.status)} ${result.bank_problem ? __(result.bank_problem) : ""}` })
				)
			);
		}
		if (frm.doc.status === "Needs Review") {
			frm.add_custom_button(__("Accept a Difference"), () => {
				const open = (frm.doc.lines || []).filter((l) => l.match_status === "Needs Review");
				frappe.prompt(
					[
						{
							fieldname: "line",
							fieldtype: "Select",
							label: __("Line"),
							reqd: 1,
							options: open.map((l) => ({
								value: l.name,
								label: `${__("Row")} ${l.source_row}: ${l.order_id || l.order_reference_id} (${l.difference_reason})`,
							})),
						},
						{ fieldname: "note", fieldtype: "Data", label: __("Reason"), reqd: 1 },
					],
					(values) => call("accept_line", values),
					__("Accept a Difference")
				);
			});
		}
		if (frm.doc.status === "Reconciled") {
			frm.add_custom_button(__("Preview and Post"), () =>
				frappe.call({ method: `${TAMARA_SETTLEMENT}.preview_entries`, args: { batch: frm.doc.name } }).then(({ message }) => {
					const rows = message
						.map(
							(row) =>
								`<tr><td>${frappe.utils.escape_html(row.account)}</td><td class="text-right">${format_currency(row.debit)}</td><td class="text-right">${format_currency(row.credit)}</td></tr>`
						)
						.join("");
					frappe.confirm(
						`<table class="table table-bordered"><tr><th>${__("Account")}</th><th>${__("Debit")}</th><th>${__("Credit")}</th></tr>${rows}</table>${__("Post this Journal Entry?")}`,
						() => call("post_settlement")
					);
				})
			);
		}
		if (frm.doc.status === "Posted") {
			frm.add_custom_button(__("Close Batch"), () => call("close_batch"));
		}
		if (["Posted", "Closed"].includes(frm.doc.status) && frm.doc.journal_entry) {
			frm.add_custom_button(__("Reverse"), () =>
				frappe.confirm(__("Post a reversing Journal Entry for this settlement?"), () => call("reverse_settlement"))
			);
		}
	},
});

// Shows the report's real columns first: they are mapped by a person, never assumed.
function tamara_import_report(frm) {
	if (!frm.doc.source_file) {
		frappe.msgprint(__("Attach the report file first and save."));
		return;
	}
	frappe
		.call({ method: `${TAMARA_SETTLEMENT}.preview_report`, args: { file_url: frm.doc.source_file } })
		.then(({ message }) => {
			const options = ["", ...message.headers].join("\n");
			const column = (fieldname, label, reqd) => ({ fieldname, label: __(label), fieldtype: "Select", options, reqd });
			const dialog = new frappe.ui.Dialog({
				title: __("Map the report's columns"),
				fields: [
					{ fieldname: "format_name", label: __("Format Name"), fieldtype: "Data", reqd: 1, default: frm.doc.settlement_format },
					column("col_order_id", "Order ID Column"),
					column("col_order_reference_id", "Order Reference Column"),
					column("col_capture_id", "Capture ID Column"),
					column("col_refund_id", "Refund ID Column"),
					column("col_transaction_type", "Transaction Type Column"),
					column("col_gross_amount", "Gross Amount Column", 1),
					column("col_fee", "Fee Column"),
					column("col_fee_vat", "Fee VAT Column"),
					column("col_net_amount", "Net Amount Column"),
					column("col_transaction_date", "Transaction Date Column"),
				],
				primary_action_label: __("Import"),
				async primary_action(values) {
					const exists = await frappe.db.exists("Tamara Settlement Format", values.format_name);
					if (!exists) await frappe.db.insert({ doctype: "Tamara Settlement Format", ...values });
					dialog.hide();
					frappe
						.call({
							method: `${TAMARA_SETTLEMENT}.import_report`,
							args: { batch: frm.doc.name, settlement_format: values.format_name, file_url: frm.doc.source_file },
							freeze: true,
						})
						.then(() => frm.reload_doc());
				},
			});
			dialog.show();
		});
}
