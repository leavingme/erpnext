import json
import re
import time
from collections import Counter
from decimal import Decimal

import frappe
from redis.exceptions import LockError
from frappe.utils import now_datetime

from erpnext.erpnext_integrations.doctype.xiaohongshu_order import xiaohongshu_order as orders
from erpnext.erpnext_integrations.doctype.xiaohongshu_settings import xiaohongshu_settings as xhs
from erpnext.stock.doctype.packed_item.packed_item import is_product_bundle

PENDING = "待平台核对"
CONFIRMED = "已回传"
WAYBILL = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{3,79}")


def get_source(name):
	source = frappe.get_doc(orders.order_doctype(), name)
	source.check_permission("read")
	if not source.sales_order:
		frappe.throw("请先从该小红书订单生成并核对销售订单。")
	return source


def get_authorization(source):
	settings, secret = xhs.settings_and_secret(source.seller_id)
	if source.seller_id != settings.seller_id:
		frappe.throw("小红书订单不属于当前授权店铺。")
	return settings, secret, xhs.get_access_token(settings, secret)


def get_carriers(settings, secret, token):
	data = xhs.request_gateway(settings.app_id, secret, "common.getExpressCompanyList", accessToken=token)
	return {
		row["expressCompanyCode"]: row["expressCompanyName"]
		for row in data.get("expressCompanyInfos") or []
		if row.get("expressCompanyCode") and row.get("expressCompanyName")
	}


def source_logistics(source):
	return json.loads(source.items_json or "{}").get("logistics")


@frappe.whitelist(methods=["GET"])
def shipping_options(name):
	frappe.only_for("System Manager")
	source = get_source(name)
	if source.shipping_status or source.platform_status != orders.PAID_TO_SHIP:
		frappe.throw("当前订单无需发起运单回传。")
	delivery_ids = frappe.get_all(
		"Delivery Note Item", filters={"against_sales_order": source.sales_order}, pluck="parent", distinct=True,
	)
	notes = frappe.get_list(
		"Delivery Note",
		filters={"name": ["in", delivery_ids], "docstatus": 1, "is_return": 0, "lr_no": ["!=", ""]},
		fields=["name"], order_by="posting_date desc, creation desc",
	) if delivery_ids else []
	if not notes:
		return {"notes": [], "carriers": {}}
	settings, secret, token = get_authorization(source)
	return {"notes": notes, "carriers": get_carriers(settings, secret, token)}


def delivery_documents(source, delivery_note):
	note = frappe.get_doc("Delivery Note", delivery_note)
	note.check_permission("read")
	sale = frappe.get_doc("Sales Order", source.sales_order)
	sale.check_permission("read")
	return note, sale


@frappe.whitelist(methods=["GET"])
def verify_delivery_note(name, delivery_note):
	frappe.only_for("System Manager")
	source = get_source(name)
	if source.shipping_status or source.platform_status != orders.PAID_TO_SHIP:
		frappe.throw("当前订单无需发起运单回传。")
	note, sale = delivery_documents(source, delivery_note)
	waybill = validate_delivery(source, xhs.shop_settings(source.seller_id), note, sale)
	return {
		"waybill": waybill,
		"transporter_name": note.transporter_name,
		"warehouse": source.warehouse,
		"packed_items": [{"item_code": row.item_code, "qty": row.qty, "uom": row.uom} for row in note.packed_items],
	}


def validate_delivery(source, settings, note, sale):
	if (
		note.docstatus != 1 or note.is_return or sale.docstatus != 1
		or note.company != sale.company or sale.company != settings.company
		or sale.name != source.sales_order
	):
		frappe.throw("请使用已提交的关联销售出库单和销售订单。")
	warehouse = orders.mapped_warehouse(settings, {"logistics": source_logistics(source)})
	if not warehouse or source.warehouse != warehouse:
		frappe.throw("订单履约仓与当前店铺及物流模式的仓库映射不一致。")

	expected = {}
	for row in sale.items:
		if row.warehouse != source.warehouse or row.stock_qty <= 0:
			frappe.throw("销售订单存在仓库或数量异常，请先核对。")
		expected[(row.name, row.item_code, row.stock_uom)] = Decimal(str(row.stock_qty))

	delivered = Counter()
	for row in note.items:
		if row.against_sales_order != sale.name or row.warehouse != source.warehouse or row.stock_qty <= 0:
			frappe.throw("销售出库单包含其他销售订单或仓库。")
		delivered[(row.so_detail, row.item_code, row.stock_uom)] += Decimal(str(row.stock_qty))
	if not expected or expected != delivered:
		frappe.throw("销售出库单必须一次覆盖整笔小红书订单。")
	validate_packed_items(note, sale, warehouse)

	waybill = (note.lr_no or "").strip()
	if not WAYBILL.fullmatch(waybill):
		frappe.throw("请在已提交的销售出库单核对实际运输单号。")
	return waybill


def validate_packed_items(note, sale, warehouse):
	# Packed Item.qty is already expressed in the component's stock UOM.
	sales_rows = {row.name: row.item_code for row in sale.items}
	packed_parents = {row.parent_detail_docname for row in sale.packed_items}
	if any(row not in packed_parents and is_product_bundle(item) for row, item in sales_rows.items()):
		frappe.throw("销售订单缺少套装组件，请核对打包清单。")

	expected = packed_quantities(sale.packed_items, {name: name for name in sales_rows}, sales_rows, warehouse)
	actual = packed_quantities(
		note.packed_items, {row.name: row.so_detail for row in note.items}, sales_rows, warehouse,
	)
	if expected != actual:
		frappe.throw("销售出库单的套装组件、单位或数量与销售订单不符。")


def packed_quantities(rows, parents, sales_rows, warehouse):
	quantities = Counter()
	for row in rows:
		parent = parents.get(row.parent_detail_docname)
		if (
			parent not in sales_rows or row.parent_item != sales_rows[parent]
			or row.warehouse != warehouse or not row.item_code or not row.uom or row.qty <= 0
		):
			frappe.throw("套装组件的来源、仓库或数量不一致，请核对打包清单。")
		quantities[(parent, row.item_code, row.uom)] += Decimal(str(row.qty))
	return quantities


def request_detail(source, settings, secret, token):
	detail = xhs.request_gateway(
		settings.app_id, secret, "order.getOrderDetail", accessToken=token, orderId=source.order_id,
	)
	if detail.get("orderId") != source.order_id or detail.get("shopId") not in (None, "", source.seller_id):
		frappe.throw("小红书返回的订单号或店铺不一致。")
	return detail


def platform_confirms(detail, carrier_code, waybill):
	if detail.get("orderStatus") not in (6, 7):
		return False
	packages = detail.get("simpleDeliveryOrderList") or [detail]
	return len(packages) == 1 and (
		packages[0].get("expressCompanyCode"), packages[0].get("expressTrackingNo")
	) == (carrier_code, waybill)


def store_result(name, fields):
	frappe.db.set_value(orders.order_doctype(), name, fields)
	frappe.db.commit()


def result(delivery_note, status, attempted=False, message=None):
	return {
		"delivery_note": delivery_note, "status": status, "attempted": attempted, "message": message,
	}


def confirm_existing(source, settings, secret, token, attempted=False, message=None):
	try:
		detail = request_detail(source, settings, secret, token)
	except frappe.ValidationError as error:
		frappe.clear_last_message()
		return result(source.delivery_note, PENDING, attempted, str(error))
	if platform_confirms(detail, source.carrier_code, source.waybill_no):
		store_result(source.name, {"shipping_status": CONFIRMED, "shipping_confirmed_at": now_datetime()})
		return result(source.delivery_note, CONFIRMED, attempted)
	return result(
		source.delivery_note, PENDING, attempted,
		message or "平台尚未确认同一运单。请核对千帆和 ERP 出库单，再查询回传结果。",
	)


@frappe.whitelist(methods=["POST"])
def reconcile_waybill(name):
	frappe.only_for("System Manager")
	try:
		with frappe.cache.lock(frappe.cache.make_key(f"xiaohongshu:order:{name}"), timeout=90, blocking_timeout=3):
			source = get_source(name)
			if source.shipping_status == CONFIRMED:
				return result(source.delivery_note, CONFIRMED)
			if source.shipping_status != PENDING:
				frappe.throw("该订单尚无回传记录。")
			return confirm_existing(source, *get_authorization(source))
	except LockError:
		frappe.throw("回传正在处理，请稍后查询结果。")


def validate_live_order(source, settings, detail, sale):
	if (
		detail.get("orderStatus") != orders.PAID_TO_SHIP or detail.get("orderType") != 1
		or detail.get("orderAfterSalesStatus") != 1 or detail.get("cancelStatus") != 0
		or detail.get("logistics") != source_logistics(source) or detail.get("deliveryTime")
		or detail.get("expressTrackingNo")
		or any(row.get("expressTrackingNo") for row in detail.get("simpleDeliveryOrderList") or [])
		or set(detail.get("orderTagList") or []).intersection(
			{"NO_LOGISTICS_SHIP", "DRONE_ORDER", "BIG_SCREEN_UNBOX", "QIC", "COUNTRY_SUBSIDY", "CITY_SUBSIDY"}
		)
	):
		frappe.throw("平台订单当前不符合整单发货条件，请核对物流模式、订单状态和售后。")
	normalized = orders.normalize_order(detail, source.seller_id, source.order_id)
	mapped = orders.mapped_items(settings, normalized)
	expected = Counter()
	actual = Counter()
	for line in mapped:
		expected[line["item_code"]] += line["qty"]
	for row in sale.items:
		actual[row.item_code] += Decimal(str(row.stock_qty))
	if expected != actual:
		frappe.throw("平台当前商品数量与 ERP 销售订单不一致。")


def send_once(source, delivery_note, carrier_code):
	if source.shipping_status:
		if source.delivery_note != delivery_note or source.carrier_code != carrier_code:
			frappe.throw("此小红书订单已有回传记录，请先核对原出库单和运单。")
		if source.shipping_status == CONFIRMED:
			return result(source.delivery_note, CONFIRMED)
		return confirm_existing(source, *get_authorization(source))

	if source.platform_status != orders.PAID_TO_SHIP:
		frappe.throw("请先同步小红书的待发货订单状态。")
	settings, secret, token = get_authorization(source)
	note, sale = delivery_documents(source, delivery_note)
	waybill = validate_delivery(source, settings, note, sale)
	detail = request_detail(source, settings, secret, token)

	fields = {"delivery_note": delivery_note, "carrier_code": carrier_code, "waybill_no": waybill}
	if platform_confirms(detail, carrier_code, waybill):
		store_result(source.name, fields | {"shipping_status": CONFIRMED, "shipping_confirmed_at": now_datetime()})
		return result(delivery_note, CONFIRMED)
	validate_live_order(source, settings, detail, sale)
	carrier_name = get_carriers(settings, secret, token).get(carrier_code)
	if not carrier_name:
		frappe.throw("所选快递公司不在小红书支持的承运商列表。")
	shipped_ms = orders.timestamp(f"{note.posting_date} {note.posting_time}") * 1000
	if shipped_ms > time.time() * 1000:
		frappe.throw("销售出库时间在未来，请核对实际发货时间。")

	# Persist the intent before the external write. After an interrupted request,
	# read the platform state without issuing another shipment request.
	fields["shipping_status"] = PENDING
	store_result(source.name, fields)
	source.update(fields)
	message = None
	try:
		xhs.request_gateway(
			settings.app_id, secret, "order.orderDeliver", require_data=False, accessToken=token,
			orderId=source.order_id, expressNo=waybill, expressCompanyCode=carrier_code,
			expressCompanyName=carrier_name, deliveringTime=shipped_ms, unpack=False,
			skuIdList=[item["skuId"] for item in detail["skuList"]],
		)
	except frappe.ValidationError as error:
		frappe.clear_last_message()
		message = str(error)
	return confirm_existing(source, settings, secret, token, attempted=True, message=message)


@frappe.whitelist(methods=["POST"])
def send_waybill(name, delivery_note, carrier_code):
	frappe.only_for("System Manager")
	if not isinstance(carrier_code, str) or not xhs.IDENTIFIER.fullmatch(carrier_code):
		frappe.throw("请选择小红书承运商。")
	try:
		with frappe.cache.lock(frappe.cache.make_key(f"xiaohongshu:order:{name}"), timeout=120, blocking_timeout=3):
			return send_once(get_source(name), delivery_note, carrier_code)
	except LockError:
		frappe.throw("回传正在处理，请稍后查询结果。")
