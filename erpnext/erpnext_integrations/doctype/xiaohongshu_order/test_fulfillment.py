import json
from unittest import TestCase
from unittest.mock import Mock, patch

import frappe

from erpnext.erpnext_integrations.doctype.xiaohongshu_order import fulfillment


class TestXiaohongshuFulfillment(TestCase):
	def setUp(self):
		self.source = frappe._dict(
			name="seller-order", seller_id="seller", order_id="order", sales_order="SO",
			platform_status=4, warehouse="Bonded", shipping_status=None,
			items_json='{"logistics": "red_bonded"}',
		)
		self.settings = frappe._dict(company="HengTai", bonded_warehouse="Bonded")
		self.sale = Mock(
			name="SO", docstatus=1, company="HengTai",
			items=[frappe._dict(name="SOI", item_code="Miya", stock_uom="Nos", stock_qty=2, warehouse="Bonded")],
			packed_items=[],
		)
		self.sale.name = "SO"
		self.note = Mock(
			docstatus=1, is_return=0, company="HengTai", lr_no="TEST00001",
			posting_date="2026-01-01", posting_time="08:00:00",
			items=[frappe._dict(
				name="DNI", so_detail="SOI", against_sales_order="SO", item_code="Miya",
				stock_uom="Nos", stock_qty=2, warehouse="Bonded",
			)],
			packed_items=[],
		)
		self.pending = {
			"orderId": "order", "shopId": "seller", "orderStatus": 4, "orderType": 1,
			"cancelStatus": 0, "orderAfterSalesStatus": 1, "logistics": "red_bonded",
			"totalPayAmount": 600, "merchantActualReceiveAmount": 600, "totalShippingFree": 0,
			"skuList": [{
				"skuId": "sku", "skuQuantity": 2, "totalPaidAmount": 600,
				"skuDetailList": [{"skuId": "sku", "quantity": 2}],
			}],
		}
		self.settings.sku_mapping = '{"sku": "Miya"}'
		self.shipped = {
			"orderStatus": 6,
			"simpleDeliveryOrderList": [{"expressCompanyCode": "yuantong", "expressTrackingNo": self.note.lr_no}],
		}

	def test_successful_send_is_not_repeated(self):
		self.exercise_send(timeout=False)

	def test_bonded_single_item_with_a_distinct_fulfillment_sku(self):
		self.settings.sku_mapping = json.dumps({
			"sku": {"item_code": "Miya", "component_sku_id": "stock-sku", "is_bundle": False},
		})
		self.pending["skuList"][0]["skuDetailList"][0]["skuId"] = "stock-sku"
		self.exercise_send(timeout=False)

	def test_timeout_and_pending_rechecks_do_not_resend(self):
		self.exercise_send(timeout=True)

	def test_self_shipping_bundle_is_reported_at_most_once(self):
		self.use_self_shipping_bundle()
		self.exercise_send(timeout=True)

	def use_self_shipping_bundle(self):
		warehouse = "深圳茶城仓库 - HT"
		self.source.warehouse = self.settings.self_ship_warehouse = warehouse
		self.source.items_json = json.dumps({"logistics": "red_auto"})
		self.pending["logistics"] = "red_auto"
		self.pending["skuList"][0]["skuDetailList"][0]["skuId"] = "warehouse-kit"
		self.settings.sku_mapping = '{"sku": {"item_code": "KIT", "component_sku_id": "warehouse-kit"}}'
		self.sale.items[0].update(item_code="KIT", warehouse=warehouse)
		self.note.items[0].update(item_code="KIT", warehouse=warehouse)
		for item in ("HT-TP-03", "HT-TP-04"):
			fields = {"item_code": item, "parent_item": "KIT", "qty": 2, "warehouse": warehouse, "uom": "Nos"}
			self.sale.packed_items.append(frappe._dict(fields, parent_detail_docname="SOI"))
			self.note.packed_items.append(frappe._dict(fields, parent_detail_docname="DNI"))

	def exercise_send(self, timeout):
		def dispatch(*args, **params):
			self.assertEqual(self.source.shipping_status, fulfillment.PENDING)
			self.assertEqual(args[-1], "order.orderDeliver")
			self.assertEqual(params["expressNo"], self.note.lr_no)
			self.assertEqual(params["skuIdList"], ["sku"])
			if timeout:
				raise frappe.ValidationError("模拟平台连接超时")

		def store(_name, values):
			self.source.update(values)

		details = [self.pending, self.pending, self.pending, self.shipped] if timeout else [self.pending, self.shipped]
		with (
			patch.object(fulfillment, "get_authorization", return_value=(self.settings, "test-key", "test-token")),
			patch.object(fulfillment, "request_detail", side_effect=details) as read,
			patch.object(fulfillment, "get_carriers", return_value={"yuantong": "圆通"}),
			patch.object(fulfillment, "store_result", side_effect=store),
			patch.object(fulfillment, "now_datetime", return_value="2026-12-26 18:00:00"),
			patch.object(fulfillment.frappe, "get_doc", side_effect=[self.note, self.sale]),
			patch.object(fulfillment.frappe, "db", Mock(exists=Mock(return_value=True))),
			patch.object(fulfillment, "is_product_bundle", side_effect=lambda item: item == "KIT"),
			patch.object(fulfillment.frappe, "clear_last_message"),
			patch.object(fulfillment.orders, "timestamp", return_value=1700000000),
			patch.object(fulfillment.xhs, "request_gateway", side_effect=dispatch) as write,
		):
			first = fulfillment.send_once(self.source, "DN", "yuantong")
			self.assertTrue(first["attempted"])
			if timeout:
				self.assertEqual(first["status"], fulfillment.PENDING)
				pending = fulfillment.send_once(self.source, "DN", "yuantong")
				self.assertEqual(pending["status"], fulfillment.PENDING)
				self.assertFalse(pending["attempted"])
			confirmed = fulfillment.send_once(self.source, "DN", "yuantong")
			self.assertFalse(confirmed["attempted"])
			self.assertEqual(confirmed["status"], fulfillment.CONFIRMED)
			fulfillment.send_once(self.source, "DN", "yuantong")
			write.assert_called_once()
			self.assertEqual(read.call_count, len(details))

	def test_partial_delivery_is_rejected_before_shipping(self):
		self.note.items[0].stock_qty = 1
		with (
			patch.object(frappe, "throw", side_effect=frappe.ValidationError("需要整单出库")),
			self.assertRaises(frappe.ValidationError),
		):
			fulfillment.validate_delivery(self.source, self.settings, self.note, self.sale)

	def test_bundle_shortage_component_warehouse_and_missing_packing_are_rejected(self):
		self.use_self_shipping_bundle()
		for field, value in (("qty", 1), ("warehouse", "Other"), ("item_code", "Other"), ("uom", "Box")):
			with (
				self.subTest(field=field),
				patch.dict(self.note.packed_items[0], {field: value}),
				patch.object(frappe, "throw", side_effect=frappe.ValidationError),
				self.assertRaises(frappe.ValidationError),
			):
				fulfillment.validate_delivery(self.source, self.settings, self.note, self.sale)
		self.sale.packed_items.clear()
		self.note.packed_items.clear()
		with (
			patch.object(fulfillment, "is_product_bundle", return_value=True),
			patch.object(frappe, "throw", side_effect=frappe.ValidationError),
			self.assertRaises(frappe.ValidationError),
		):
			fulfillment.validate_delivery(self.source, self.settings, self.note, self.sale)

	def test_only_exact_full_platform_shipping_counts_as_confirmed(self):
		self.assertTrue(fulfillment.platform_confirms(self.shipped, "yuantong", self.note.lr_no))
		self.assertFalse(fulfillment.platform_confirms(self.shipped, "sf", self.note.lr_no))
		self.assertFalse(fulfillment.platform_confirms(dict(self.shipped, orderStatus=5), "yuantong", self.note.lr_no))
