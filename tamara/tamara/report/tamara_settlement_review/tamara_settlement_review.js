frappe.query_reports["Tamara Settlement Review"] = {
	filters: [
		{
			fieldname: "view",
			label: __("View"),
			fieldtype: "Select",
			reqd: 1,
			default: "Batch Exceptions",
			options: [
				"Unsettled Orders",
				"Tamara vs ERP Mismatches",
				"Tamara vs Bank Differences",
				"Fee and VAT Summary",
				"Refund Exceptions",
				"Settlement Aging",
				"Batch Exceptions",
			].join("\n"),
		},
		{ fieldname: "company", label: __("Company"), fieldtype: "Link", options: "Company" },
	],
};
