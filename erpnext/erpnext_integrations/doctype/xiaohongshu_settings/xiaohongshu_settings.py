import json
import re
import time
from hashlib import md5

import requests
from redis.exceptions import LockError
from werkzeug.utils import redirect

import frappe
from frappe.model.document import Document
from frappe.utils.password import get_decrypted_password, set_encrypted_password

DOCTYPE = "Xiaohongshu Settings"
SHOP_DOCTYPE = "Xiaohongshu Shop"
SETTINGS_ROUTE = "/desk/xiaohongshu-settings"
GATEWAY = "https://ark.xiaohongshu.com/ark/open_api/v3/common_controller"
AUTHORIZATION_WINDOW = 900
CALLBACK_WINDOW = 300
REFRESH_WINDOW_MS = 30 * 60 * 1000
TOKEN_FIELD = "shop_authorization"
IDENTIFIER = re.compile(r"[a-zA-Z0-9_-]{1,80}")
AUTHORIZATION_CODE = re.compile(r"code-[a-zA-Z0-9_-]{1,200}")


class XiaohongshuSettings(Document):
	def validate(self):
		for field in ("app_id", "seller_id"):
			value = (self.get(field) or "").strip()
			if not IDENTIFIER.fullmatch(value):
				frappe.throw(f"{self.meta.get_label(field)} 格式无效。")
			self.set(field, value)
		validate_sku_mapping(self.sku_mapping)


def validate_sku_mapping(value):
	if not value:
		return
	try:
		mapping = json.loads(value)
	except ValueError:
		frappe.throw("SKU 映射必须为有效的 JSON 对象。")
	if not isinstance(mapping, dict) or any(
		not IDENTIFIER.fullmatch(sku) or not is_valid_sku_mapping(entry) for sku, entry in mapping.items()
	):
		frappe.throw("SKU 映射须使用小红书 SKU ID 和 ERP 物料编码。")


def is_valid_sku_mapping(entry):
	if isinstance(entry, str):
		return bool(entry.strip())
	return (
		isinstance(entry, dict)
		and (
			entry.keys() == {"item_code", "component_sku_id"}
			or (entry.keys() == {"item_code", "component_sku_id", "is_bundle"} and entry["is_bundle"] is False)
		)
		and isinstance(entry["item_code"], str) and bool(entry["item_code"].strip())
		and isinstance(entry["component_sku_id"], str) and bool(IDENTIFIER.fullmatch(entry["component_sku_id"]))
	)


def store_hook(name):
	handlers = frappe.get_hooks(name)
	if len(handlers) != 1:
		frappe.throw("电商店铺连接器配置不完整。")
	return frappe.get_attr(handlers[0])


def shop_settings(seller_id=None):
	if frappe.conf.get("hengtai_xiaohongshu_core_stores"):
		return store_hook("xiaohongshu_store_reader")(seller_id)
	default = frappe.get_single(DOCTYPE)
	if seller_id is None or seller_id == default.seller_id:
		return default
	if not isinstance(seller_id, str) or not IDENTIFIER.fullmatch(seller_id):
		frappe.throw("小红书店铺 ID 格式无效。")
	shop = frappe.get_doc(SHOP_DOCTYPE, seller_id)
	shop.app_id = default.app_id
	return shop


def settings_and_secret(seller_id=None):
	settings = shop_settings(seller_id)
	owner = ("Ecommerce Platform", settings.platform) if settings.doctype == "Ecommerce Store" else (DOCTYPE, DOCTYPE)
	secret = get_decrypted_password(*owner, "app_secret", raise_exception=False)
	if not (settings.app_id and settings.seller_id and secret):
		frappe.throw("请先保存小红书 App ID、App Secret 和店铺 ID。")
	return settings, secret


def request_gateway(app_id, secret, method, *, require_data=True, **parameters):
	timestamp = str(int(time.time()))
	version = "2.0"
	signed = f"{method}?appId={app_id}&timestamp={timestamp}&version={version}{secret}"
	body = {
		"appId": app_id,
		"timestamp": timestamp,
		"version": version,
		"method": method,
		"sign": md5(signed.encode(), usedforsecurity=False).hexdigest(),
		**parameters,
	}
	try:
		response = requests.post(GATEWAY, json=body, timeout=(4, 10), allow_redirects=False)
		response.raise_for_status()
		result = response.json()
	except (requests.RequestException, ValueError):
		frappe.throw("小红书接口暂时无法访问，请稍后重试。")

	if not isinstance(result, dict):
		frappe.throw("小红书接口返回格式异常。")
	if result.get("success") is not True:
		code = str(result.get("error_code", result.get("code", "")))
		if re.fullmatch(r"-?\d{1,12}", code):
			frappe.throw(f"小红书接口 {method} 返回错误码 {code}。")
		frappe.throw(f"小红书接口 {method} 调用失败。")
	if require_data and not isinstance(result.get("data"), dict):
		frappe.throw("小红书接口返回的数据为空或格式异常。")
	return result.get("data")


def authorization_key(purpose):
	return frappe.cache.make_key(f"xiaohongshu:{purpose}:{frappe.session.sid}")


def authorization_session_lock():
	return frappe.cache.lock(authorization_key("finish"), timeout=60, blocking_timeout=20)


def browser_admin_required():
	frappe.only_for("System Manager")
	if not frappe.request or frappe.request.cookies.get("sid") != frappe.session.sid:
		frappe.throw("请使用 ERPNext 管理员的浏览器会话完成授权。", frappe.PermissionError)


@frappe.whitelist(methods=["POST"])
def begin_authorization(seller_id=None):
	browser_admin_required()
	settings, _ = settings_and_secret(seller_id)
	try:
		with authorization_session_lock():
			frappe.cache.delete(authorization_key("code"), authorization_key("completed"))
			frappe.cache.set(
				authorization_key("pending"),
				f"{settings.app_id}:{settings.seller_id}",
				ex=AUTHORIZATION_WINDOW,
			)
	except LockError:
		frappe.throw("小红书授权正在处理中，请稍后重试。")
	return {"seller_id": settings.seller_id, "shop_name": settings.get("shop_name") or settings.seller_id}


def stage_authorization(code):
	if not isinstance(code, str) or not AUTHORIZATION_CODE.fullmatch(code):
		return False
	browser_admin_required()
	if not frappe.cache.exists(authorization_key("pending"), shared=True):
		return False
	# Keep the authorization code out of the HTML and the confirmation request.
	frappe.cache.set(authorization_key("code"), code, ex=CALLBACK_WINDOW)
	return True


def has_staged_authorization():
	return bool(
		frappe.cache.exists(authorization_key("pending"), shared=True)
		and frappe.cache.exists(authorization_key("code"), shared=True)
	)


def staged_shop_label():
	pending = frappe.cache.get(authorization_key("pending"))
	if not pending:
		return None
	_, seller_id = pending.decode().split(":", 1)
	settings = shop_settings(seller_id)
	return settings.get("shop_name") or seller_id


def authorization_owner(settings):
	if settings.doctype == "Ecommerce Store":
		return "Ecommerce Authorization", settings.name
	return settings.doctype, settings.name


def store_authorization(settings, data):
	if data.get("sellerId") != settings.seller_id:
		frappe.throw("小红书返回的店铺与设置中的店铺 ID 不一致。")
	stored = {"appId": settings.app_id, "sellerId": settings.seller_id, "sellerName": data.get("sellerName")}
	for name in ("accessToken", "refreshToken"):
		if not isinstance(data.get(name), str) or not data[name]:
			frappe.throw("小红书返回的授权令牌不完整。")
		stored[name] = data[name]
	for name in ("accessTokenExpiresAt", "refreshTokenExpiresAt"):
		if not isinstance(data.get(name), int) or data[name] <= time.time() * 1000:
			frappe.throw("小红书返回的授权有效期异常。")
		stored[name] = data[name]
	set_encrypted_password(*authorization_owner(settings), json.dumps(stored), TOKEN_FIELD)
	if settings.doctype == "Ecommerce Store":
		store_hook("xiaohongshu_authorization_writer")(settings, stored)


def load_authorization(settings):
	stored = get_decrypted_password(*authorization_owner(settings), TOKEN_FIELD, raise_exception=False)
	if stored:
		data = json.loads(stored)
		if data["appId"] == settings.app_id and data["sellerId"] == settings.seller_id:
			return data
	return None


@frappe.whitelist(methods=["POST"])
def finish_authorization():
	browser_admin_required()
	try:
		with authorization_session_lock():
			completed = frappe.cache.get(authorization_key("completed"))
			if completed:
				return redirect(completed.decode(), code=303)

			pending = frappe.cache.getdel(authorization_key("pending"))
			code = frappe.cache.getdel(authorization_key("code"))
			if not pending or not code:
				frappe.throw("授权已过期，请重新发起授权。")
			app_id, seller_id = pending.decode().split(":", 1)
			settings, secret = settings_and_secret(seller_id)
			if settings.app_id != app_id or settings.seller_id != seller_id:
				frappe.throw("授权已过期或店铺设置已变更，请重新发起授权。")
			with token_lock(seller_id):
				data = request_gateway(settings.app_id, secret, "oauth.getAccessToken", code=code.decode())
				store_authorization(settings, data)
				frappe.db.commit()
			shop_route = SETTINGS_ROUTE
			if settings.doctype == "Ecommerce Store":
				shop_route = f"/desk/ecommerce-core/ecommerce-authorization/{settings.name}"
			elif settings.doctype == SHOP_DOCTYPE:
				shop_route = f"/desk/xiaohongshu-shop/{seller_id}"
			frappe.cache.set(authorization_key("completed"), shop_route, ex=CALLBACK_WINDOW)
			return redirect(shop_route, code=303)
	except LockError:
		frappe.throw("小红书授权正在处理中，请重新发起授权。")


@frappe.whitelist(methods=["GET"])
def authorization_status(seller_id=None):
	frappe.only_for("System Manager")
	data = load_authorization(shop_settings(seller_id))
	if not data:
		return {"authorized": False}
	return {
		"authorized": time.time() * 1000 < data["refreshTokenExpiresAt"],
		"seller_name": data.get("sellerName"),
		"expires_at": data["refreshTokenExpiresAt"],
	}


def token_lock(seller_id):
	return frappe.cache.lock(
		frappe.cache.make_key(f"xiaohongshu:token:{seller_id}"), timeout=45, blocking_timeout=4,
	)


def get_access_token(settings, secret):
	try:
		with token_lock(settings.seller_id):
			data = load_authorization(settings)
			now_ms = int(time.time() * 1000)
			if not data or data["refreshTokenExpiresAt"] <= now_ms:
				frappe.throw("请先完成小红书店铺授权。")
			if data["accessTokenExpiresAt"] - now_ms <= REFRESH_WINDOW_MS:
				data = request_gateway(
					settings.app_id, secret, "oauth.refreshToken", refreshToken=data["refreshToken"]
				)
				store_authorization(settings, data)
				frappe.db.commit()
			return data["accessToken"]
	except LockError:
		frappe.throw("小红书授权正在更新，请稍后重试。")


@frappe.whitelist(methods=["POST"])
def test_order_list(seller_id=None):
	frappe.only_for("System Manager")
	settings, secret = settings_and_secret(seller_id)
	token = get_access_token(settings, secret)
	end = int(time.time())
	data = request_gateway(
		settings.app_id,
		secret,
		"order.getOrderList",
		accessToken=token,
		startTime=end - 23 * 3600,
		endTime=end,
		timeType=1,
		pageNo=1,
		pageSize=1,
	)
	if not isinstance(data.get("total"), int) or data["total"] < 0:
		frappe.throw("小红书订单接口返回的订单数异常。")
	return {"total": data["total"], "hours": 23}
