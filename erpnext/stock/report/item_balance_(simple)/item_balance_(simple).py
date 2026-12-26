# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from collections import Counter

import frappe
from frappe import _

from erpnext.stock.doctype.company_restriction.company_restriction import get_allowed_masters_condition


def execute(filters=None):
	columns, rows = get_columns(), get_data()
	if rows and "safety_stock" in rows[0]:
		# Aggregate only rows the current user may see, before the report framework filters again.
		from frappe.desk.query_report import get_filtered_data

		rows = get_filtered_data("Bin", columns, rows, frappe.session.user)
		set_stock_status(rows)
	return columns, rows


def set_stock_status(rows):
	totals = Counter()
	for row in rows:
		if row.actual_qty is None:
			row.actual_qty = 0
		totals[row.item_code] += row.actual_qty

	zh = frappe.lang == "zh"
	for row in rows:
		row.stock_status = ""
		if (row.safety_stock or 0) <= 0:
			continue
		if totals[row.item_code] < row.safety_stock:
			row.stock_status = "库存不足" if zh else _("Low Stock")
			row.__low_stock = True
		else:
			row.stock_status = "正常" if zh else _("Normal")


def get_columns():
	if frappe.get_meta("Item").has_field("custom_specification"):
		return [
			{"label": _("Brand"), "fieldname": "brand", "fieldtype": "Link", "options": "Brand", "width": 120},
			{
				"label": "物料编码" if frappe.lang == "zh" else _("Item Code"),
				"fieldname": "item_code",
				"fieldtype": "Link",
				"options": "Item",
				"width": 125,
			},
			{"label": _("Item Name"), "fieldname": "item_name", "fieldtype": "Data", "width": 260},
			{
				"label": "规格" if frappe.lang == "zh" else _("Specification"),
				"fieldname": "custom_specification",
				"fieldtype": "Data",
				"width": 110,
			},
			{"label": _("Balance Qty"), "fieldname": "actual_qty", "fieldtype": "Float", "width": 105},
			{
				"label": _("Warehouse"),
				"fieldname": "warehouse",
				"fieldtype": "Link",
				"options": "Warehouse",
				"width": 185,
			},
			{"label": _("Safety Stock"), "fieldname": "safety_stock", "fieldtype": "Float", "width": 100},
			{
				"label": "库存状态（合计）" if frappe.lang == "zh" else _("Stock Status (Total)"),
				"fieldname": "stock_status",
				"fieldtype": "Data",
				"width": 150,
			},
		]

	return [
		{"label": _("Item"), "fieldname": "item_code", "fieldtype": "Link", "options": "Item", "width": 120},
		{"label": _("Item Name"), "fieldname": "item_name", "fieldtype": "Data", "width": 150},
		{
			"label": _("Item Group"),
			"fieldname": "item_group",
			"fieldtype": "Link",
			"options": "Item Group",
			"width": 120,
		},
		{"label": _("Brand"), "fieldname": "brand", "fieldtype": "Link", "options": "Brand", "width": 120},
		{"label": _("Description"), "fieldname": "description", "fieldtype": "Data", "width": 150},
		{
			"label": _("Warehouse"),
			"fieldname": "warehouse",
			"fieldtype": "Link",
			"options": "Warehouse",
			"width": 120,
		},
		{"label": _("Balance Qty"), "fieldname": "actual_qty", "fieldtype": "Float", "width": 140},
	]


def get_data():
	item = frappe.qb.DocType("Item")
	bin_table = frappe.qb.DocType("Bin")
	has_spec = frappe.get_meta("Item").has_field("custom_specification")
	details = [item.custom_specification, item.safety_stock] if has_spec else [item.item_group, item.description]
	query = (
		frappe.qb.from_(item)
		.left_join(bin_table)
		.on(item.item_code == bin_table.item_code)
		.select(
			item.item_code,
			item.item_name,
			item.brand,
			*details,
			bin_table.warehouse,
			bin_table.actual_qty,
		)
	)

	if condition := get_allowed_masters_condition(item.name, "Item"):
		query = query.where(condition)

	rows = query.run(as_dict=True)
	if has_spec:
		for row in rows:
			# Only remove the exact separated suffix added by the Item controller.
			if row.item_name and row.custom_specification:
				name = row.item_name.removesuffix(" " + row.custom_specification)
				if name.strip():
					row.item_name = name
	return rows
