import frappe
from frappe.sessions import get_csrf_token

from erpnext.erpnext_integrations.doctype.xiaohongshu_settings import xiaohongshu_settings as xhs

no_cache = 1
sitemap = 0


def get_context(context):
	frappe.local.response_headers["Cache-Control"] = "no-store"
	frappe.local.response_headers["Referrer-Policy"] = "no-referrer"
	context.no_breadcrumbs = True
	context.settings_route = xhs.SETTINGS_ROUTE
	context.ready = False
	if "System Manager" not in frappe.get_roles():
		context.http_status_code = 403
		return
	code = frappe.request.args.get("code")
	if code and xhs.stage_authorization(code):
		frappe.local.flags.redirect_location = "/integrations/xiaohongshu/callback"
		raise frappe.Redirect(302)
	if not code and xhs.has_staged_authorization():
		context.shop = xhs.staged_shop_label()
		if context.shop:
			context.ready = True
			context.csrf = get_csrf_token()
