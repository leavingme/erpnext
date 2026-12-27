import json
import time
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import frappe
from frappe.model.document import Document
from frappe.utils import cint, get_datetime, get_system_timezone

from erpnext.erpnext_integrations.doctype.xiaohongshu_settings import xiaohongshu_settings as xhs

DOCTYPE = "Xiaohongshu Order"
PAID_TO_SHIP = 4
HISTORICAL_SHIPPED = (5, 6, 7)
CLOSED = (8, 9)


class XiaohongshuOrder(Document):
	def autoname(self):
		self.name = f"{self.seller_id}-{self.order_id}"


def order_doctype():
	if frappe.conf.get("hengtai_xiaohongshu_core_operations"):
		return "Ecommerce Order"
	return DOCTYPE


def timestamp(value):
	if isinstance(value, int):
		return value
	value = get_datetime(value)
	if value.tzinfo is None:
		value = value.replace(tzinfo=ZoneInfo(get_system_timezone()))
	return int(value.timestamp())


def cents(value):
	if type(value) is not int or value < 0:
		frappe.throw("小红书返回了无效的金额字段。")
	return value


def money(value):
	return Decimal(value) / 100


def normalize_order(detail, seller_id, order_id):
	if detail.get("orderId") != order_id or detail.get("shopId") not in (None, "", seller_id):
		frappe.throw("小红书返回的订单号或店铺不一致。")
	items = []
	for sku in detail.get("skuList") or []:
		if not sku.get("skuId"):
			frappe.throw("小红书订单商品缺少 SKU ID。")
		items.append({
			"sku_id": sku["skuId"],
			"name": sku.get("skuName"),
			"qty": sku.get("skuQuantity"),
			"paid_cents": cents(sku.get("totalPaidAmount")),
			"tax_cents": sku.get("totalTaxAmount"),
			"platform_discount_cents": sku.get("totalRedDiscount"),
			"merchant_discount_cents": sku.get("totalMerchantDiscount"),
			"components": [
				{
					"sku_id": component.get("skuId"),
					"merchant_sku": component.get("scSkuCode"),
					"barcode": component.get("barcode"),
					"qty": component.get("quantity"),
				}
				for component in sku.get("skuDetailList") or []
			],
		})
	return {
		"status": detail.get("orderStatus"),
		"after_sale_status": detail.get("orderAfterSalesStatus"),
		"cancel_status": detail.get("cancelStatus"),
		"logistics": detail.get("logistics"),
		"logistics_mode": detail.get("logisticsMode"),
		"updated_ms": detail.get("updateTime"),
		"created_ms": detail.get("createdTime"),
		"delivery_ms": detail.get("deliveryTime"),
		"shipping_cents": detail.get("totalShippingFree"),
		"paid_cents": cents(detail.get("totalPayAmount")),
		"receivable_cents": cents(detail.get("merchantActualReceiveAmount")),
		"items": items,
	}


def review_status(order, sales_order):
	if order["status"] in CLOSED or order["cancel_status"] or order["after_sale_status"] != 1:
		return "已关闭或有取消/售后"
	if sales_order:
		return "已有销售订单"
	if order["status"] == PAID_TO_SHIP:
		return "待核对建单"
	if order["status"] in HISTORICAL_SHIPPED:
		return "已履约历史单"
	return "等待平台状态"


def mapped_warehouse(settings, order):
	if order["logistics"] == "red_bonded":
		return settings.bonded_warehouse
	if order["logistics"] == "red_auto":
		return settings.get("self_ship_warehouse")
	return None


def save_order(settings, order_id, order):
	name = f"{settings.seller_id}-{order_id}"
	with frappe.cache.lock(frappe.cache.make_key(f"xiaohongshu:order:{name}"), timeout=30, blocking_timeout=8):
		exists = frappe.db.exists(order_doctype(), name)
		source = (
			frappe.get_doc(order_doctype(), name, for_update=True)
			if exists
			else frappe.get_doc(doctype=order_doctype(), seller_id=settings.seller_id, order_id=order_id)
		)
		if source.doctype == "Ecommerce Order":
			source.store = settings.name
		if exists and (json.loads(source.items_json).get("updated_ms") or 0) > (order["updated_ms"] or 0):
			frappe.db.commit()
			return name, False
		source.update({
			"platform_status": order["status"],
			"review_status": review_status(order, source.sales_order),
			"order_date": platform_date(order["created_ms"]),
			"warehouse": mapped_warehouse(settings, order),
			"buyer_paid": money(order["paid_cents"]),
			"merchant_receivable": money(order["receivable_cents"]),
			"items_json": json.dumps(order, ensure_ascii=False, indent=2),
		})
		source.save(ignore_permissions=True)
		frappe.db.commit()
		return name, not exists


def platform_date(milliseconds):
	if type(milliseconds) is not int or milliseconds <= 0:
		frappe.throw("小红书订单时间缺失。")
	return datetime.fromtimestamp(milliseconds / 1000, ZoneInfo(get_system_timezone())).date()


@frappe.whitelist(methods=["POST"])
def sync_orders(start_time=None, end_time=None, seller_id=None):
	frappe.only_for("System Manager")
	if (start_time is None) != (end_time is None):
		frappe.throw("请同时填写开始和结束时间。")
	if start_time is None:
		end_time = int(time.time())
		start_time = end_time - 23 * 3600
	start, end = timestamp(start_time), timestamp(end_time)
	if not 0 < end - start <= 86400:
		frappe.throw("请使用不超过 24 小时的订单创建时间范围。")

	settings, secret = xhs.settings_and_secret(seller_id)
	token = xhs.get_access_token(settings, secret)
	result = {"received": 0, "created": 0, "existing": 0, "orders": []}
	order_ids = set()
	for page in range(1, 101):
		data = xhs.request_gateway(
			settings.app_id, secret, "order.getOrderList", accessToken=token,
			startTime=start, endTime=end, timeType=1, pageNo=page, pageSize=50,
		)
		if type(data.get("total")) is not int or data["total"] > 5000:
			frappe.throw("订单超过单次同步范围或返回异常，请缩短时间范围。")
		rows = data.get("orderList") or []
		if not rows and data["total"] > (page - 1) * 50:
			frappe.throw("小红书漏返了订单页，请重试同步。")
		for row in rows:
			order_id = row.get("orderId")
			if not isinstance(order_id, str) or not xhs.IDENTIFIER.fullmatch(order_id):
				frappe.throw("小红书返回了无效的订单号。")
			if order_id in order_ids:
				continue
			order_ids.add(order_id)
			detail = xhs.request_gateway(
				settings.app_id, secret, "order.getOrderDetail", accessToken=token, orderId=order_id,
			)
			name, created = save_order(settings, order_id, normalize_order(detail, settings.seller_id, order_id))
			result["received"] += 1
			result["created" if created else "existing"] += 1
			result["orders"].append(name)
		if page * 50 >= data["total"]:
			return result
	return result


def shop_sku_mapping(settings):
	if not frappe.conf.get("hengtai_xiaohongshu_core_mapping"):
		return json.loads(settings.sku_mapping or "{}")

	readers = frappe.get_hooks("xiaohongshu_sku_mapping_reader")
	if len(readers) != 1:
		frappe.throw("小红书电商商品映射未正确配置，请联系系统管理员。")
	return frappe.get_attr(readers[0])(settings.seller_id)


def mapped_items(settings, order):
	mapping = shop_sku_mapping(settings)
	if not isinstance(mapping, dict):
		frappe.throw("请在小红书设置填写 SKU 与物料映射。")
	if not order["items"] or order["shipping_cents"] != 0:
		frappe.throw("订单缺少商品明细或含独立运费，请先核对金额。")
	if sum(item["paid_cents"] for item in order["items"]) != order["paid_cents"]:
		frappe.throw("商品行实付合计与订单实付不一致，请先核对。")

	lines = []
	for item in order["items"]:
		components = item["components"]
		qty = item["qty"]
		sku_id = item["sku_id"]
		entry = mapping.get(sku_id)
		if not xhs.is_valid_sku_mapping(entry):
			frappe.throw(f"SKU {sku_id} 缺少有效 ERP 物料映射。")
		item_code = entry["item_code"] if isinstance(entry, dict) else entry
		component_sku_id = entry["component_sku_id"] if isinstance(entry, dict) else sku_id
		if (
			type(qty) is not int or qty <= 0 or len(components) != 1
			or components[0]["sku_id"] != component_sku_id or components[0]["qty"] != qty
		):
			frappe.throw(f"SKU {sku_id} 的履约 SKU 或数量与映射不一致，需人工核对。")
		item_filter = {"name": item_code, "disabled": 0, "is_sales_item": 1}
		if not frappe.db.exists("Item", item_filter):
			frappe.throw(f"SKU {sku_id} 缺少有效 ERP 物料映射。")
		if isinstance(entry, dict):
			if entry.get("is_bundle", True):
				if not frappe.db.exists("Product Bundle", {"new_item_code": item_code, "disabled": 0}):
					frappe.throw(f"SKU {sku_id} 需要已启用的 ERP 产品套装。")
			elif not frappe.db.exists("Item", {**item_filter, "is_stock_item": 1}):
				frappe.throw(f"SKU {sku_id} 的独立履约 SKU 需要可销售的库存单品。")
		rate = money(item["paid_cents"]) / qty
		lines.append({"item_code": item_code, "qty": qty, "rate": rate, "price_list_rate": rate})
	return lines


@frappe.whitelist(methods=["POST"])
def make_sales_order(name, historical=False):
	frappe.only_for("System Manager")
	# Lock the source row until the draft and its link are both committed.
	source_row = frappe.db.get_value(
		order_doctype(), name, ["seller_id", "sales_order", "items_json", "order_id", "order_date"],
		as_dict=True, for_update=True,
	)
	if not source_row:
		frappe.throw("小红书订单不存在。")
	settings = xhs.shop_settings(source_row.seller_id)
	if source_row.sales_order:
		return {"sales_order": source_row.sales_order, "created": False}

	order = json.loads(source_row.items_json)
	is_historical = order["status"] in HISTORICAL_SHIPPED and cint(historical)
	if (
		order["cancel_status"] != 0 or order["after_sale_status"] != 1
		or (order["status"] != PAID_TO_SHIP and not is_historical)
	):
		frappe.throw("平台订单状态不允许生成销售草稿。")
	warehouse = mapped_warehouse(settings, order)
	if not settings.company or not settings.channel_customer or not warehouse:
		frappe.throw("请先确认公司、渠道客户和履约仓。")
	if not frappe.db.exists("Warehouse", {"name": warehouse, "company": settings.company, "disabled": 0, "is_group": 0}):
		frappe.throw("已配置履约仓在销售公司下不可用。")
	if frappe.db.exists("Sales Order", {"po_no": source_row.order_id, "company": settings.company}):
		frappe.throw("发现 ERP 已有相同平台订单号，请先核对原单。")

	lines = mapped_items(settings, order)
	delivery_date = (
		platform_date(order["delivery_ms"]) if is_historical and order["delivery_ms"] else source_row.order_date
	)
	for line in lines:
		line.update(warehouse=warehouse, delivery_date=delivery_date, reserve_stock=0)

	frappe.db.savepoint("xiaohongshu_sales_order")
	try:
		sale = frappe.get_doc(
			doctype="Sales Order", company=settings.company, customer=settings.channel_customer,
			currency="CNY", po_no=source_row.order_id, po_date=source_row.order_date,
			transaction_date=source_row.order_date, delivery_date=delivery_date,
			set_warehouse=warehouse, ignore_pricing_rule=1, reserve_stock=0, disable_rounded_total=1,
			remarks=(
				f"小红书店铺 {settings.seller_id}，平台订单 {source_row.order_id}。"
				f"买家实付 CNY {money(order['paid_cents']):.2f}，平台返回商家应收 CNY {money(order['receivable_cents']):.2f}。"
				+ ("历史已履约，仅供核对。" if is_historical else "")
			),
			items=lines,
		)
		sale.insert()
		if Decimal(str(sale.grand_total)) != money(order["paid_cents"]):
			frappe.throw("销售草稿金额与平台买家实付不一致。")
		frappe.db.set_value(order_doctype(), name, {"sales_order": sale.name, "review_status": "已有销售订单"})
	except Exception:
		frappe.db.rollback(save_point="xiaohongshu_sales_order")
		raise
	return {"sales_order": sale.name, "created": True}
