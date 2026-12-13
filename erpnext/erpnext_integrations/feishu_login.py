# Copyright (c) 2026, ERPNext contributors
# License: GNU General Public License v3. See license.txt

import base64
import hashlib
import json
import os
import re
import secrets
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import requests
from werkzeug.wrappers import Response

import frappe
from frappe import _
from frappe.utils import format_datetime

AUTHORIZE_URL = "https://accounts.feishu.cn/open-apis/authen/v1/authorize"
TOKEN_URL = "https://open.feishu.cn/open-apis/authen/v2/oauth/token"
USER_INFO_URL = "https://open.feishu.cn/open-apis/authen/v1/user_info"
CALLBACK_PATH = "/api/method/erpnext.erpnext_integrations.feishu_login.callback"
START_PATH = "/api/method/erpnext.erpnext_integrations.feishu_login.start"
COOKIE = "__Host-erpnext_feishu_state"
STATE_LIFETIME = 600
OPAQUE_VALUE = re.compile(r"[A-Za-z0-9_-]{43}")
OPEN_ID = re.compile(r"ou_[A-Za-z0-9_-]{1,128}")


def load_config():
	path = os.environ.get("ERPNEXT_FEISHU_CONFIG_FILE")
	if not path:
		frappe.throw(_("Feishu sign-in is not configured."), frappe.PermissionError)

	with Path(path).open(encoding="utf-8") as config_file:
		config = json.load(config_file)

	callback_url = urlsplit(config["callback_url"])
	if (
		callback_url.scheme != "https"
		or not callback_url.hostname
		or callback_url.username
		or callback_url.password
		or callback_url.path != CALLBACK_PATH
		or callback_url.query
		or callback_url.fragment
	):
		frappe.throw(_("Feishu sign-in is not configured."), frappe.PermissionError)

	return config


def state_key(state):
	return frappe.cache.make_key(f"erpnext_feishu_login:{state}")


def set_state_cookie(state, max_age):
	frappe.local.cookie_manager.set_cookie(
		COOKIE, state, secure=True, httponly=True, samesite="Lax", max_age=max_age
	)


def redirect(location):
	frappe.local.response_headers["Cache-Control"] = "no-store"
	frappe.local.response_headers["Referrer-Policy"] = "no-referrer"
	frappe.local.response.update(type="redirect", location=location)


@frappe.whitelist(allow_guest=True, methods=["GET"])
def start():
	if frappe.session.user != "Guest":
		redirect("/desk")
		return

	config = load_config()
	state = secrets.token_urlsafe(32)
	verifier = secrets.token_urlsafe(32)
	challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
	if not frappe.cache.set(state_key(state), verifier, ex=STATE_LIFETIME, nx=True):
		frappe.throw(_("Could not start Feishu sign-in. Please try again."), frappe.PermissionError)

	set_state_cookie(state, STATE_LIFETIME)
	parameters = {
		"client_id": config["app_id"],
		"redirect_uri": config["callback_url"],
		"response_type": "code",
		"state": state,
		"code_challenge": challenge,
		"code_challenge_method": "S256",
		"target_tenant": config["tenant"],
	}
	redirect(f"{AUTHORIZE_URL}?{urlencode(parameters)}")


def verify_feishu_user(config, code, verifier):
	token_response = requests.post(
		TOKEN_URL,
		json={
			"grant_type": "authorization_code",
			"client_id": config["app_id"],
			"client_secret": config["app_secret"],
			"redirect_uri": config["callback_url"],
			"code": code,
			"code_verifier": verifier,
		},
		timeout=8,
		allow_redirects=False,
	)
	token_response.raise_for_status()
	token = token_response.json()
	if token.get("code") != 0 or not isinstance(token.get("access_token"), str):
		return None

	user_response = requests.get(
		USER_INFO_URL,
		headers={"Authorization": f"Bearer {token['access_token']}"},
		timeout=8,
		allow_redirects=False,
	)
	user_response.raise_for_status()
	result = user_response.json()
	if result.get("code") == 0 and isinstance(result.get("data"), dict):
		return result["data"]
	return None


def feishu_display_name(identity):
	name = identity.get("name")
	return (name.strip()[:100] if isinstance(name, str) else "") or _("飞书用户")


def feishu_account(config, identity):
	if not identity or identity.get("tenant_key") != config["tenant"]:
		return None, None
	open_id = identity.get("open_id")
	if not isinstance(open_id, str) or not OPEN_ID.fullmatch(open_id):
		return None, None

	if open_id in config["bindings"]:
		user = config["bindings"][open_id]
		if not user or user in {"Guest", "Administrator"}:
			return None, None
		active = frappe.db.get_value("User", {"name": user, "enabled": 1, "user_type": "System User"}, "name")
		return active, None

	identifier = hashlib.sha256(json.dumps([config["app_id"], config["tenant"], open_id]).encode()).hexdigest()
	account = f"feishu-{identifier[:40]}@erp-login.example"
	identity_filter = {"parent": account, "parenttype": "User", "provider": "feishu", "userid": identifier}
	registered = frappe.db.exists("User Social Login", identity_filter)
	if not registered:
		if frappe.db.exists("User", account):
			return None, None
		user = frappe.new_doc("User")
		user.update({
			"email": account,
			"first_name": feishu_display_name(identity),
			"enabled": 0,
			"send_welcome_email": 0,
		})
		user.flags.no_welcome_mail = True
		user.set_social_login_userid("feishu", userid=identifier)
		try:
			user.insert(ignore_permissions=True)
		except frappe.DuplicateEntryError:
			frappe.db.rollback()
			if not frappe.db.exists("User Social Login", identity_filter):
				return None, None
		else:
			frappe.db.commit()

	user_record = frappe.db.get_value("User", account, ["enabled", "user_type", "creation"], as_dict=True)
	if not user_record:
		return None, None
	if user_record.enabled and user_record.user_type == "System User":
		return account, None

	return None, {
		"display_name": feishu_display_name(identity),
		"reference": f"feishu-{identifier[:12]}",
		"registered_at": format_datetime(user_record.creation, "yyyy-MM-dd HH:mm"),
	}


def pending_account_page(details):
	html = frappe.render_template(
		"erpnext/templates/pages/feishu_account_pending.html",
		{**details, "retry_url": START_PATH},
	)
	return Response(html, status=403, mimetype="text/html")


@frappe.whitelist(allow_guest=True, methods=["GET"])
def callback(state=None, code=None):
	frappe.local.response_headers["Cache-Control"] = "no-store"
	frappe.local.response_headers["Referrer-Policy"] = "no-referrer"
	if frappe.session.user != "Guest":
		redirect("/desk")
		return

	config = load_config()
	stored_state = frappe.request.cookies.get(COOKIE, "")
	if not isinstance(state, str) or not OPAQUE_VALUE.fullmatch(state) or not secrets.compare_digest(
		state.encode(), stored_state.encode()
	):
		frappe.throw(_("This Feishu sign-in request is invalid or expired."), frappe.PermissionError)

	verifier = frappe.cache.getdel(state_key(state))
	set_state_cookie("", 0)
	if not verifier or not isinstance(code, str) or not 1 <= len(code) <= 1024:
		frappe.throw(_("This Feishu sign-in request is invalid or expired."), frappe.PermissionError)

	try:
		identity = verify_feishu_user(config, code, verifier.decode())
	except (requests.RequestException, ValueError, AttributeError):
		frappe.throw(_("Could not verify this Feishu account. Please try again."), frappe.PermissionError)

	user, pending = feishu_account(config, identity)
	if pending:
		return pending_account_page(pending)
	if not user:
		frappe.throw(_("This Feishu account has no ERPNext access."), frappe.PermissionError)

	frappe.local.login_manager.login_as(user)
	frappe.db.commit()
	redirect("/desk")


def configure_login():
	"""Register the Feishu login button using Frappe's Social Login Key UI."""
	config = load_config()
	base_url = config["callback_url"].removesuffix(CALLBACK_PATH)
	provider = "飞书"
	authorize_url = base_url + START_PATH
	key = frappe.db.get_value("Social Login Key", {"authorize_url": authorize_url}, "name")
	if key:
		# The original record's display name included "登录", which the
		# framework already adds when rendering the button.
		frappe.db.set_value("Social Login Key", key, "provider_name", provider)
		doc = frappe.get_doc("Social Login Key", key)
	else:
		doc = frappe.new_doc("Social Login Key")
		doc.provider_name = provider
		doc.social_login_provider = "Custom"
		# Frappe requires a non-empty value to render the button. The adapter
		# reads the actual Feishu credential only from its mounted config file.
		doc.client_secret = secrets.token_urlsafe(32)

	doc.update(
		{
			"enable_social_login": 1,
			"base_url": base_url,
			"client_id": config["app_id"],
			"authorize_url": authorize_url,
			"access_token_url": TOKEN_URL,
			"redirect_url": CALLBACK_PATH,
			"api_endpoint": USER_INFO_URL,
			"sign_ups": "Deny",
			"show_in_resource_metadata": 0,
		}
	)
	doc.save(ignore_permissions=True)
	frappe.db.commit()
