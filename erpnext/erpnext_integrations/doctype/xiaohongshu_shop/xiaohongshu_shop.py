import frappe
from frappe.model.document import Document

from erpnext.erpnext_integrations.doctype.xiaohongshu_settings import xiaohongshu_settings as xhs


class XiaohongshuShop(Document):
	def before_validate(self):
		self.seller_id = (self.seller_id or "").strip()

	def validate(self):
		if not xhs.IDENTIFIER.fullmatch(self.seller_id):
			frappe.throw("小红书店铺 ID 格式无效。")
		if self.seller_id == frappe.db.get_single_value(xhs.DOCTYPE, "seller_id"):
			frappe.throw("这个店铺已在现有小红书设置中。")
		xhs.validate_sku_mapping(self.sku_mapping)
