frappe.query_reports["Physical Audit Variance"] = {
	// This is a plain report: no "Set Chart" or "Create Card" in the Actions menu.
	onload(report) {
		report.add_chart_buttons_to_toolbar = () => {};
		report.add_card_button_to_toolbar = () => {};
	},
	filters: [
		{ fieldname: "from_date", label: __("From"), fieldtype: "Date", default: frappe.datetime.add_months(frappe.datetime.get_today(), -1) },
		{ fieldname: "to_date", label: __("To"), fieldtype: "Date", default: frappe.datetime.get_today() },
		{ fieldname: "warehouse", label: __("Warehouse"), fieldtype: "Link", options: "Warehouse" },
		{ fieldname: "status", label: __("Counts"), fieldtype: "Select", options: "Approved\nAll except cancelled", default: "Approved" },
	],
};
