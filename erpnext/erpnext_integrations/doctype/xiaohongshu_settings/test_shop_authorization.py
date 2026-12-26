import json
from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import Mock, patch

import frappe

from erpnext.erpnext_integrations.doctype.xiaohongshu_settings import xiaohongshu_settings as xhs


class TestXiaohongshuShopAuthorization(TestCase):
	def setUp(self):
		self.default = frappe._dict(doctype=xhs.DOCTYPE, name=xhs.DOCTYPE, seller_id="miya", app_id="shared")
		self.other = frappe._dict(doctype=xhs.SHOP_DOCTYPE, name="trueplex", seller_id="trueplex")

	def test_shop_shares_application_and_uses_its_own_token_storage(self):
		with (
			patch.object(frappe, "get_single", return_value=self.default),
			patch.object(frappe, "get_doc", return_value=self.other),
			patch.object(xhs, "get_decrypted_password", return_value="app-secret") as get_password,
			patch.object(xhs, "set_encrypted_password") as set_password,
			patch.object(xhs.time, "time", return_value=1700000000),
		):
			shop, _ = xhs.settings_and_secret("trueplex")
			get_password.assert_called_once_with(xhs.DOCTYPE, xhs.DOCTYPE, "app_secret", raise_exception=False)
			for settings in (self.default, shop):
				xhs.store_authorization(settings, {
					"sellerId": settings.seller_id, "accessToken": "at", "refreshToken": "rt",
					"accessTokenExpiresAt": 1800000000000, "refreshTokenExpiresAt": 1900000000000,
				})

			saved = [(call.args[0], call.args[1], json.loads(call.args[2])["sellerId"])
				for call in set_password.call_args_list]
			self.assertEqual(saved, [(xhs.DOCTYPE, xhs.DOCTYPE, "miya"), (xhs.SHOP_DOCTYPE, "trueplex", "trueplex")])

	def test_authorization_from_a_different_shop_is_rejected(self):
		with (
			patch.object(frappe, "throw", side_effect=frappe.ValidationError),
			patch.object(xhs, "set_encrypted_password") as set_password,
		):
			with self.assertRaises(frappe.ValidationError):
				xhs.store_authorization(self.other, {"sellerId": "miya"})
			set_password.assert_not_called()

	def test_duplicate_confirmation_returns_the_original_redirect(self):
		self.other.app_id = "shared"
		state = {"pending": b"shared:trueplex", "code": b"code-test"}
		cache = Mock(
			get=Mock(side_effect=state.get), getdel=Mock(side_effect=state.pop),
			set=Mock(side_effect=lambda key, value, **kwargs: state.update({key: value.encode()})),
		)
		with (
			patch.object(frappe, "cache", cache),
			patch.object(frappe, "db", Mock()),
			patch.object(xhs, "browser_admin_required"),
			patch.object(xhs, "authorization_key", side_effect=lambda purpose: purpose),
			patch.object(xhs, "authorization_session_lock", side_effect=nullcontext),
			patch.object(xhs, "token_lock", side_effect=lambda seller_id: nullcontext()),
			patch.object(xhs, "settings_and_secret", return_value=(self.other, "app-secret")),
			patch.object(xhs, "request_gateway") as gateway,
			patch.object(xhs, "store_authorization"),
		):
			first = xhs.finish_authorization()
			retry = xhs.finish_authorization()
			self.assertEqual((first.status_code, first.location), (303, "/desk/xiaohongshu-shop/trueplex"))
			self.assertEqual((retry.status_code, retry.location), (first.status_code, first.location))
			gateway.assert_called_once()
