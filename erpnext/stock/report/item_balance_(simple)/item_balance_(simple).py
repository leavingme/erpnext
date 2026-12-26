# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _

from erpnext.stock.doctype.company_restriction.company_restriction import get_allowed_masters_condition


def execute(filters=None):
	return get_columns(), get_data()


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
	details = [item.custom_specification] if has_spec else [item.item_group, item.description]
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
