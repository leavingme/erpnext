from decimal import Decimal
from unittest import TestCase
from unittest.mock import Mock, patch

import frappe

from erpnext.erpnext_integrations.doctype.xiaohongshu_order import xiaohongshu_order as orders


class TestXiaohongshuOrderMapping(TestCase):
	def test_core_mapping_is_used_without_falling_back_to_legacy(self):
		settings = frappe._dict(seller_id="shop", sku_mapping='{"order-sku": "OLD-ITEM"}')
		reader = Mock(return_value={"order-sku": "CORE-ITEM"})
		with (
			patch.object(frappe, "conf", frappe._dict(hengtai_xiaohongshu_core_mapping=True)),
			patch.object(frappe, "get_hooks", return_value=["mapping.read"]),
			patch.object(frappe, "get_attr", return_value=reader),
		):
			self.assertEqual(orders.shop_sku_mapping(settings), {"order-sku": "CORE-ITEM"})
			reader.assert_called_once_with("shop")
			reader.return_value = {}
			self.assertEqual(orders.shop_sku_mapping(settings), {})

	def test_legacy_mapping_is_used_until_cutover(self):
		settings = frappe._dict(seller_id="shop", sku_mapping='{"order-sku": "OLD-ITEM"}')
		with (
			patch.object(frappe, "conf", frappe._dict()),
			patch.object(frappe, "get_hooks") as hooks,
		):
			self.assertEqual(orders.shop_sku_mapping(settings), {"order-sku": "OLD-ITEM"})
			hooks.assert_not_called()

	def test_single_item_can_use_a_distinct_fulfillment_sku(self):
		settings = frappe._dict(
			sku_mapping='{"listing": {"item_code": "OIL", "component_sku_id": "warehouse-sku", "is_bundle": false}}',
		)
		order = {
			"shipping_cents": 0, "paid_cents": 15000,
			"items": [{"sku_id": "listing", "qty": 1, "paid_cents": 15000,
				"components": [{"sku_id": "warehouse-sku", "qty": 1}]}],
		}
		with patch.object(frappe, "db", Mock(exists=Mock(return_value=True))) as db:
			lines = orders.mapped_items(settings, order)
			self.assertEqual(lines[0]["item_code"], "OIL")
			self.assertEqual(lines[0]["rate"], Decimal("150"))
			db.exists.assert_called_with("Item", {
				"name": "OIL", "disabled": 0, "is_sales_item": 1, "is_stock_item": 1,
			})

		order["items"][0]["components"][0]["sku_id"] = "wrong-sku"
		with patch.object(frappe, "throw", side_effect=frappe.ValidationError), self.assertRaises(frappe.ValidationError):
			orders.mapped_items(settings, order)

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
