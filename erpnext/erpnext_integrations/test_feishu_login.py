# Copyright (c) 2026, ERPNext contributors
# License: GNU General Public License v3. See license.txt

import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock, patch

from erpnext.erpnext_integrations import feishu_login as login


class TestFeishuLogin(unittest.TestCase):
	def setUp(self):
		self.primary = "erp.example.com"
		self.alias = "erp.example.net"
		self.config = {
			"callback_url": f"https://{self.primary}{login.CALLBACK_PATH}",
			"app_id": "test",
			"app_secret": "test",
			"tenant": "test",
		}
		self.frappe = Mock()
		self.frappe.session.user = "Guest"
		self.frappe.conf = {"feishu_login_hosts": [self.alias]}
		self.frappe.local.response_headers = {}
		self.frappe.local.response = {}
		self.frappe.request.cookies = {}
		self.frappe.PermissionError = PermissionError
		self.frappe.throw.side_effect = PermissionError
		self.frappe.cache.make_key.side_effect = lambda key: key
		self.cache = {}
		self.frappe.cache.set.side_effect = self.store
		self.frappe.cache.getdel.side_effect = lambda key: self.cache.pop(key, None)
		for target, value in (("frappe", self.frappe), ("_", str), ("load_config", lambda: self.config)):
			mock = patch.object(login, target, value)
			mock.start()
			self.addCleanup(mock.stop)

	def store(self, key, verifier, ex, nx):
		self.assertTrue(nx)
		self.assertEqual(ex, login.STATE_LIFETIME)
		self.cache[key] = verifier.encode()
		return True

	def begin(self, host):
		self.frappe.request.host = host
		login.start()
		url = urlsplit(self.frappe.local.response["location"])
		self.assertEqual(url.hostname, "accounts.feishu.cn")
		params = parse_qs(url.query)
		self.assertEqual(params["redirect_uri"], [f"https://{host}{login.CALLBACK_PATH}"])
		self.assertEqual(params["code_challenge_method"], ["S256"])
		state = params["state"][0]
		cookie = self.frappe.local.cookie_manager.set_cookie.call_args
		self.assertEqual(cookie.args, (login.COOKIE, state))
		self.assertTrue(cookie.kwargs["secure"] and cookie.kwargs["httponly"])
		self.assertNotIn("domain", cookie.kwargs)
		self.frappe.request.cookies[login.COOKIE] = state
		return state

	@patch.object(login, "feishu_account", return_value=("user@example.com", None))
	@patch.object(login, "verify_feishu_user", return_value={})
	def test_callback_stays_on_origin(self, exchange, account):
		for host in (self.primary, self.alias):
			with self.subTest(host=host):
				state = self.begin(host)
				login.callback(state, "test-code")
				config, code, verifier = exchange.call_args.args
				self.assertEqual(config["callback_url"], f"https://{host}{login.CALLBACK_PATH}")
				self.assertEqual(self.frappe.local.response["location"], "/desk")
				self.frappe.local.login_manager.login_as.assert_called_with("user@example.com")
				with self.assertRaises(PermissionError):
					login.callback(state, "test-code")
		self.assertEqual(exchange.call_count, 2)

	@patch.object(login, "verify_feishu_user")
	def test_rejects_unknown_host_and_cross_host_state(self, exchange):
		for host in ("erp.example.net.invalid", "erp.example.net:8080", "unknown.example.com"):
			self.frappe.request.host = host
			with self.assertRaises(PermissionError):
				login.start()
		state = self.begin(self.alias)
		self.frappe.request.host = self.primary
		with self.assertRaises(PermissionError):
			login.callback(state, "test-code")
		exchange.assert_not_called()
		self.assertEqual(len(self.cache), 1)
