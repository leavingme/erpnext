from decimal import Decimal
from unittest import TestCase
from unittest.mock import Mock, patch

import frappe

from erpnext.erpnext_integrations.doctype.xiaohongshu_order import xiaohongshu_order as orders


class TestXiaohongshuOrderMapping(TestCase):
	def test_warehouse_is_selected_by_logistics_mode(self):
		settings = frappe._dict(self_ship_warehouse="Domestic", bonded_warehouse="Bonded")
		self.assertEqual(orders.mapped_warehouse(settings, {"logistics": "red_auto"}), "Domestic")
		self.assertEqual(orders.mapped_warehouse(settings, {"logistics": "red_bonded"}), "Bonded")
		self.assertIsNone(orders.mapped_warehouse(settings, {"logistics": "red_standard"}))

	def test_bundle_with_distinct_platform_fulfillment_sku_keeps_the_package_amount(self):
		order = {
			"shipping_cents": 0, "paid_cents": 29500,
			"items": [{"sku_id": "listing", "qty": 1, "paid_cents": 29500,
				"components": [{"sku_id": "fulfillment", "qty": 1}]}],
		}
		settings = frappe._dict(
			sku_mapping='{"listing": {"item_code": "KIT", "component_sku_id": "fulfillment"}}',
		)
		with patch.object(frappe, "db", Mock(exists=Mock(return_value=True))) as db:
			lines = orders.mapped_items(settings, order)
			self.assertEqual(lines, [{"item_code": "KIT", "qty": 1, "rate": Decimal("295"),
				"price_list_rate": Decimal("295")}])
			db.exists.assert_any_call("Product Bundle", {"new_item_code": "KIT", "disabled": 0})

		with patch.object(frappe, "throw", side_effect=frappe.ValidationError), self.assertRaises(frappe.ValidationError):
			orders.mapped_items(frappe._dict(sku_mapping='{"listing": "KIT"}'), order)
