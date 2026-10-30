frappe.query_reports["Tamara Event Monitor"] = {
	filters: [
		{
			fieldname: "processing_status",
			label: __("Status"),
			fieldtype: "Select",
			options: "\nPending\nProcessed\nFailed\nUnknown Order\nDead",
		},
		{ fieldname: "company", label: __("Company"), fieldtype: "Link", options: "Company" },
		{ fieldname: "tamara_payment", label: __("Tamara Payment"), fieldtype: "Link", options: "Tamara Payment" },
		{ fieldname: "from_date", label: __("From Date"), fieldtype: "Date" },
		{ fieldname: "to_date", label: __("To Date"), fieldtype: "Date" },
	],
	onload(report) {
		report.page.add_inner_button(__("Retry Processing"), () => {
			const rows = (report.datatable ? report.datatable.rowmanager.getCheckedRows() : []).map(
				(index) => report.data[index]
			);
			const name = (rows[0] && rows[0].name) || null;
			frappe.prompt(
				[{ fieldname: "event", fieldtype: "Link", options: "Tamara Event", label: __("Event"), reqd: 1, default: name }],
				(values) =>
					frappe
						.call({
							method: "tamara.payments.api.retry_event",
							args: { event: values.event },
							freeze: true,
						})
						.then(({ message }) => {
							frappe.show_alert({ message: __(message.processing_status), indicator: "blue" });
							report.refresh();
						}),
				__("Retry Processing")
			);
		});
	},
};
