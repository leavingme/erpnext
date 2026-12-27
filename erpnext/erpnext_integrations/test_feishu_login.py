# Copyright (c) 2026, ERPNext contributors
# License: GNU General Public License v3. See license.txt

import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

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

	def browser_context(self):
		self.frappe.local.request = self.frappe.request
		request = self.frappe.request
		request.host = self.alias
		request.path = "/"
		request.args = {}
		request.method = "GET"
		request.headers = {"User-Agent": "Mozilla/5.0 Lark/7.50.0"}
		self.frappe.Redirect = RuntimeError
		self.config["bindings"] = {}
		env = patch.dict(login.os.environ, ERPNEXT_FEISHU_CONFIG_FILE="fixture")
		env.start()
		self.addCleanup(env.stop)
		return {"path": "login", "provider_logins": [{"auth_url": login.START_PATH + "?state=ignored"}]}

	def automatic_state(self):
		context = self.browser_context()
		with self.assertRaisesRegex(RuntimeError, "302"):
			login.auto_login(context)
		url = urlsplit(self.frappe.flags.redirect_location)
		self.assertEqual(url.hostname, "accounts.feishu.cn")
		params = parse_qs(url.query)
		self.assertEqual(params["redirect_uri"], [f"https://{self.alias}{login.CALLBACK_PATH}"])
		self.assertEqual(self.frappe.local.response_headers["Cache-Control"], "no-store")
		for call in self.frappe.local.cookie_manager.set_cookie.call_args_list:
			self.frappe.request.cookies[call.args[0]] = call.args[1]
		self.assertEqual(self.frappe.request.cookies[login.PAUSE_COOKIE], "1")
		return params["state"][0]

	def test_manual_login_and_logout(self):
		context = self.browser_context()
		request = self.frappe.request
		login.auto_login({"path": "login"})
		login.auto_login({**context, "path": "other"})
		for change in (
			{"headers": {"User-Agent": "Mozilla/5.0 Chrome/125.0"}},
			{"headers": {"User-Agent": "Lark/7", "Sec-Fetch-Dest": "iframe"}},
			{"method": "POST"},
			{"args": {"feishu_auto": "0"}},
			{"cookies": {login.PAUSE_COOKIE: "1"}},
			{"path": "/api/method/ping"},
		):
			with patch.multiple(request, **change):
				login.auto_login(context)
		self.frappe.session.user = "existing@example.com"
		login.auto_login(context)
		self.frappe.cache.set.assert_not_called()
		self.frappe.local.cookie_manager.set_cookie.assert_not_called()
		login.pause_auto_login()
		cookie = self.frappe.local.cookie_manager.set_cookie.call_args
		self.assertEqual(cookie.args, (login.PAUSE_COOKIE, "1"))
		self.assertEqual(cookie.kwargs["max_age"], 60)

	@patch.object(login, "try_sync_feishu_avatar")
	@patch.object(login, "verify_feishu_user", return_value={"tenant_key": "test", "open_id": "ou_test"})
	def test_automatic_existing_account(self, exchange, sync):
		state = self.automatic_state()
		self.frappe.cache.lock.return_value = nullcontext()
		self.frappe.get_all.return_value = ["bound@example.com"]
		self.frappe.db.get_value.return_value = Mock(enabled=1, user_type="System User")
		login.callback(state, "code")
		self.assertRegex(exchange.call_args.args[2], login.OPAQUE_VALUE)
		self.assertEqual(len(exchange.call_args.args[2]), 43)
		self.frappe.local.login_manager.login_as.assert_called_once_with("bound@example.com")
		self.assertEqual(self.frappe.local.response["location"], "/desk")
		self.frappe.new_doc.assert_not_called()
		with self.assertRaises(PermissionError):
			login.callback(state, "code")

	@patch.object(login, "verify_feishu_user")
	def test_automatic_does_not_register_or_retry(self, exchange):
		for identity in (None, {"tenant_key": "other"}, {"tenant_key": "test", "open_id": "ou_new"}):
			state = self.automatic_state()
			self.frappe.cache.lock.return_value = nullcontext()
			self.frappe.get_all.return_value = []
			exchange.return_value = identity
			login.callback(state, "code" if identity else None)
			self.assertEqual(self.frappe.local.response["location"], login.MANUAL_LOGIN)
			self.frappe.request.cookies.clear()
		self.frappe.new_doc.assert_not_called()
		self.frappe.local.login_manager.login_as.assert_not_called()

	@patch.object(login, "verify_feishu_user", return_value={"tenant_key": "test", "open_id": "ou_off"})
	def test_automatic_disabled_binding(self, exchange):
		state = self.automatic_state()
		self.config["bindings"] = {"ou_off": "disabled@example.com"}
		self.frappe.db.get_value.return_value = None
		login.callback(state, "test")
		self.frappe.local.login_manager.login_as.assert_not_called()
		self.frappe.db.get_value.assert_called_once_with(
			"User", {"name": "disabled@example.com", "enabled": 1, "user_type": "System User"}, "name"
		)
