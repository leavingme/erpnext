// Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
// For license information, please see license.txt

frappe.query_reports["Item Balance (Simple)"] = {
	formatter(value, row, column, data, default_formatter) {
		const field = column.fieldname;
		if (field === "safety_stock" && data) {
			if (!(data.safety_stock > 0)) return "";
			if (Number.isInteger(Number(value))) column = { ...column, precision: 0 };
		}
		const html = default_formatter(value, row, column, data);
		if (data?.__low_stock && (field === "stock_status" || field === "actual_qty")) {
			return '<div class="text-danger" style="font-weight:600;color:var(--red-600, #c62828)">' + html + "</div>";
		}
		return html;
	},
};
