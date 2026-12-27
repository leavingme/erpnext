# Copyright (c) 2026, ERPNext contributors
# License: GNU General Public License v3. See license.txt

import base64
import hashlib
import json
import os
import re
import secrets
from io import BytesIO
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import requests
from PIL import Image
from werkzeug.wrappers import Response

import frappe
from frappe import _
from frappe.utils import format_datetime
from frappe.utils.file_manager import save_file

AUTHORIZE_URL = "https://accounts.feishu.cn/open-apis/authen/v1/authorize"
TOKEN_URL = "https://open.feishu.cn/open-apis/authen/v2/oauth/token"
USER_INFO_URL = "https://open.feishu.cn/open-apis/authen/v1/user_info"
CONTACT_API = "https://open.feishu.cn/open-apis/"
CALLBACK_PATH = "/api/method/erpnext.erpnext_integrations.feishu_login.callback"
START_PATH = "/api/method/erpnext.erpnext_integrations.feishu_login.start"
COOKIE = "__Host-erpnext_feishu_state"
PAUSE_COOKIE = "__Host-erpnext_feishu_pause"
FEISHU_BROWSER = re.compile(r"\b(?:Lark|Feishu)/\d", re.I)
MANUAL_LOGIN = "/login?feishu_auto=0"
STATE_LIFETIME = 600
OPAQUE_VALUE = re.compile(r"[A-Za-z0-9_-]{43}")
OPEN_ID = re.compile(r"ou_[A-Za-z0-9_-]{1,128}")
EMAIL_NAME = re.compile(r"[a-z]{1,64}")
ENGLISH_NAME = re.compile(r"[A-Za-z][A-Za-z .'-]*")
EMAIL_DOMAIN = "hengtai.shop"
AVATAR_SIZE = 240
AVATAR_MAX_BYTES = 2 * 1024 * 1024
AVATAR_CDN_DOMAINS = ("feishucdn.com", "larksuitecdn.com")
AVATAR_FORMATS = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif"}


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


def login_config():
	"""Select a registered callback from server configuration, never from OAuth query parameters."""
	config = load_config()
	host = frappe.request.host.lower()
	if host == urlsplit(config["callback_url"]).netloc.lower():
		return config

	aliases = frappe.conf.get("feishu_login_hosts")
	if isinstance(aliases, list) and host in aliases and re.fullmatch(r"[a-z0-9.-]+", host):
		return {**config, "callback_url": f"https://{host}{CALLBACK_PATH}"}

	frappe.throw(_("This Feishu sign-in request is invalid or expired."), frappe.PermissionError)


def state_key(state, config):
	return frappe.cache.make_key(f"erpnext_feishu_login:{config['callback_url']}:{state}")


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

	redirect(authorization_url())


def in_feishu_browser():
	request = getattr(frappe.local, "request", None)
	return request and FEISHU_BROWSER.search(request.headers.get("User-Agent", ""))


def pause_auto_login(login_manager=None):
	"""Let Desk logout and cancelled sign-ins return to the manual login screen."""
	if in_feishu_browser():
		frappe.local.cookie_manager.set_cookie(
			PAUSE_COOKIE, "1", secure=True, httponly=True, samesite="Lax", max_age=60
		)


def auto_login(context):
	"""Only the guest login page may initiate OAuth. The browser hint grants no access."""
	if (
		context.get("path") != "login"
		or not os.environ.get("ERPNEXT_FEISHU_CONFIG_FILE")
		or frappe.session.user != "Guest"
		or not in_feishu_browser()
		or frappe.request.method != "GET"
		or frappe.request.path not in ("/", "/login", "/login/")
		or frappe.request.args.get("feishu_auto") == "0"
		or frappe.request.cookies.get(PAUSE_COOKIE)
		or frappe.request.headers.get("Sec-Fetch-Dest", "document") != "document"
		or not any(
			provider["auth_url"].partition("?")[0] == START_PATH
			for provider in context.get("provider_logins") or []
		)
	):
		return

	frappe.flags.redirect_location = authorization_url(automatic=True)
	pause_auto_login()
	frappe.local.response_headers["Cache-Control"] = "no-store"
	frappe.local.response_headers["Referrer-Policy"] = "no-referrer"
	raise frappe.Redirect(302)


def authorization_url(*, automatic=False):
	config = login_config()
	state = secrets.token_urlsafe(32)
	verifier = secrets.token_urlsafe(32)
	challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
	# Bind the sign-in mode to the single-use state, never to callback input.
	value = f"auto:{verifier}" if automatic else verifier
	if not frappe.cache.set(state_key(state, config), value, ex=STATE_LIFETIME, nx=True):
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
	return f"{AUTHORIZE_URL}?{urlencode(parameters)}"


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


def feishu_identifier(config, open_id):
	return hashlib.sha256(json.dumps([config["app_id"], config["tenant"], open_id]).encode()).hexdigest()


def feishu_contact_api(method, path, **kwargs):
	response = requests.request(method, CONTACT_API + path, timeout=8, allow_redirects=False, **kwargs)
	response.raise_for_status()
	if response.status_code != 200:
		raise ValueError("Unexpected Feishu contact API response")
	data = response.json()
	if data.get("code") != 0:
		raise ValueError("Feishu contact API request failed")
	return data


def feishu_contact_headers(config):
	data = feishu_contact_api(
		"POST", "auth/v3/tenant_access_token/internal",
		json={"app_id": config["app_id"], "app_secret": config["app_secret"]},
	)
	return {"Authorization": f"Bearer {data['tenant_access_token']}"}


def feishu_avatar_url(config, open_id):
	data = feishu_contact_api(
		"GET", f"contact/v3/users/{open_id}",
		headers=feishu_contact_headers(config), params={"user_id_type": "open_id"},
	)
	user = data["data"]["user"]
	if user.get("open_id") != open_id:
		raise ValueError("Unexpected Feishu contact identity")
	return (user.get("avatar") or {}).get("avatar_240")


def download_feishu_avatar(url):
	parsed = urlsplit(url)
	host = parsed.hostname or ""
	if (
		parsed.scheme != "https" or parsed.username or parsed.password or parsed.port not in (None, 443)
		or not any(host == domain or host.endswith(f".{domain}") for domain in AVATAR_CDN_DOMAINS)
	):
		raise ValueError("Unrecognized Feishu avatar host")

	content = bytearray()
	with requests.get(url, timeout=8, allow_redirects=False, stream=True) as response:
		response.raise_for_status()
		if response.status_code != 200:
			raise ValueError("Unexpected Feishu avatar response")
		for chunk in response.iter_content(chunk_size=65536):
			content.extend(chunk)
			if len(content) > AVATAR_MAX_BYTES:
				raise ValueError("Feishu avatar exceeds the size limit")

	with Image.open(BytesIO(content)) as image:
		extension = AVATAR_FORMATS.get(image.format)
		if not extension or not all(0 < size <= AVATAR_SIZE for size in image.size):
			raise ValueError("Unsupported Feishu avatar format or dimensions")
		image.verify()
	return bytes(content), extension


def sync_feishu_avatar(config, open_id, account, avatar_url=None):
	if not OPEN_ID.fullmatch(open_id) or account in {"Guest", "Administrator"}:
		raise ValueError("Invalid Feishu avatar account")
	bound_account = config["bindings"].get(open_id) if open_id in config["bindings"] else find_feishu_account(
		feishu_identifier(config, open_id)
	)
	if account != bound_account:
		raise ValueError("Feishu avatar identity does not match the ERPNext user")
	if frappe.db.get_value("User", account, "user_image"):
		return "existing"
	url = avatar_url or feishu_avatar_url(config, open_id)
	if not url:
		return "missing"
	content, extension = download_feishu_avatar(url)
	# Lock the user row so a simultaneous upload cannot replace a custom avatar.
	user = frappe.db.get_value("User", account, ["name", "user_image"], as_dict=True, for_update=True)
	if not user:
		raise ValueError("Feishu avatar user does not exist")
	if user.user_image:
		return "existing"
	filename = f"feishu-avatar-{feishu_identifier(config, open_id)[:16]}.{extension}"
	file = save_file(filename, content, "User", account, is_private=1, df="user_image")
	if file.attached_to_doctype != "User" or file.attached_to_name != account or not file.is_private:
		raise ValueError("Unexpected Feishu avatar attachment")
	frappe.db.set_value("File", file.name, "owner", account, update_modified=False)
	frappe.db.set_value("User", account, "user_image", file.file_url)
	return "synced"


def try_sync_feishu_avatar(config, open_id, account, avatar_url=None):
	try:
		result = sync_feishu_avatar(config, open_id, account, avatar_url)
		frappe.db.commit()
		return result
	except Exception as error:
		frappe.db.rollback()
		# Record the type only: avatar URLs and API responses may contain private data.
		frappe.logger("feishu_login").warning(
			"Feishu avatar synchronization failed (%s)", type(error).__name__
		)
		return "failed"


def feishu_contact_pages(path, headers, params):
	params = dict(params, page_size=50)
	while True:
		data = feishu_contact_api("GET", path, headers=headers, params=params)["data"]
		yield from data.get("items", [])
		if not data.get("has_more"):
			return
		params["page_token"] = data["page_token"]


def sync_feishu_directory_avatars():
	"""Fill missing User images in the existing tenant's bound accounts."""
	frappe.only_for("System Manager")
	config = load_config()
	headers = feishu_contact_headers(config)
	departments = ["0"] + [
		department["open_department_id"]
		for department in feishu_contact_pages(
			"contact/v3/departments/0/children", headers,
			{"department_id_type": "open_department_id", "fetch_child": "true"},
		)
	]
	directory = {}
	for department in dict.fromkeys(departments):
		for person in feishu_contact_pages(
			"contact/v3/users/find_by_department",
			headers,
			{
				"department_id": department,
				"department_id_type": "open_department_id",
				"user_id_type": "open_id",
			},
		):
			directory[person["open_id"]] = person

	counts = {
		"directory_members": len(directory),
		"synced": 0,
		"existing": 0,
		"missing": 0,
		"failed": 0,
		"no_user": 0,
	}
	for open_id, person in directory.items():
		account = config["bindings"].get(open_id) if open_id in config["bindings"] else find_feishu_account(
			feishu_identifier(config, open_id)
		)
		if not account or account in {"Guest", "Administrator"} or not frappe.db.exists("User", account):
			counts["no_user"] += 1
			continue
		result = try_sync_feishu_avatar(
			config, open_id, account, (person.get("avatar") or {}).get("avatar_240")
		)
		counts[result] += 1
	return counts


def feishu_registration_email(config, identity):
	assigned_name = config.get("registration_email_names", {}).get(identity["open_id"])
	if assigned_name is not None:
		if isinstance(assigned_name, str) and EMAIL_NAME.fullmatch(assigned_name):
			return f"{assigned_name}@{EMAIL_DOMAIN}"
		return None

	for field in ("en_name", "name"):
		name = identity.get(field)
		if not isinstance(name, str) or not ENGLISH_NAME.fullmatch(name.strip()):
			continue
		local_part = re.sub(r"[^a-z]", "", name.lower())
		if EMAIL_NAME.fullmatch(local_part):
			return f"{local_part}@{EMAIL_DOMAIN}"
	return None


def find_feishu_account(identifier):
	accounts = frappe.get_all(
		"User Social Login",
		filters={"parenttype": "User", "provider": "feishu", "userid": identifier},
		pluck="parent",
		limit_page_length=2,
	)
	if len(accounts) > 1 or any(account in {"Guest", "Administrator"} for account in accounts):
		frappe.throw(_("This Feishu account has no ERPNext access."), frappe.PermissionError)
	return accounts[0] if accounts else None


def feishu_pending_details(identity, identifier, user_record=None, reason=None):
	return {
		"display_name": feishu_display_name(identity),
		"reference": f"feishu-{identifier[:12]}",
		"registered_at": format_datetime(user_record.creation, "yyyy-MM-dd HH:mm") if user_record else None,
		"reason": reason,
	}


def feishu_account(config, identity, *, allow_registration=True):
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
		if active:
			try_sync_feishu_avatar(config, open_id, active)
		return active, None

	identifier = feishu_identifier(config, open_id)
	with frappe.cache.lock(frappe.cache.make_key(f"feishu-account:{identifier}"), timeout=60, blocking_timeout=10):
		account = find_feishu_account(identifier)
		if not account:
			if not allow_registration:
				return None, None
			account = feishu_registration_email(config, identity)
			if not account:
				return None, feishu_pending_details(identity, identifier, reason="email_required")
			if frappe.db.exists("User", account):
				return None, feishu_pending_details(identity, identifier, reason="email_conflict")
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
				account = find_feishu_account(identifier)
				if not account:
					return None, feishu_pending_details(identity, identifier, reason="email_conflict")
			else:
				frappe.db.commit()
		try_sync_feishu_avatar(config, open_id, account)

	user_record = frappe.db.get_value("User", account, ["enabled", "user_type", "creation"], as_dict=True)
	if not user_record:
		return None, None
	if user_record.enabled and user_record.user_type == "System User":
		return account, None

	return None, feishu_pending_details(identity, identifier, user_record)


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

	config = login_config()
	stored_state = frappe.request.cookies.get(COOKIE, "")
	if not isinstance(state, str) or not OPAQUE_VALUE.fullmatch(state) or not secrets.compare_digest(
		state.encode(), stored_state.encode()
	):
		frappe.throw(_("This Feishu sign-in request is invalid or expired."), frappe.PermissionError)

	verifier = frappe.cache.getdel(state_key(state, config))
	set_state_cookie("", 0)
	if not verifier:
		frappe.throw(_("This Feishu sign-in request is invalid or expired."), frappe.PermissionError)

	automatic = verifier.startswith(b"auto:")
	if not isinstance(code, str) or not 1 <= len(code) <= 1024:
		if automatic:
			return redirect(MANUAL_LOGIN)
		frappe.throw(_("This Feishu sign-in request is invalid or expired."), frappe.PermissionError)

	try:
		identity = verify_feishu_user(config, code, verifier.removeprefix(b"auto:").decode())
	except (requests.RequestException, ValueError, AttributeError):
		if automatic:
			return redirect(MANUAL_LOGIN)
		frappe.throw(_("Could not verify this Feishu account. Please try again."), frappe.PermissionError)

	user, pending = feishu_account(config, identity, allow_registration=not automatic)
	if pending:
		return pending_account_page(pending)
	if not user:
		if automatic:
			return redirect(MANUAL_LOGIN)
		frappe.throw(_("This Feishu account has no ERPNext access."), frappe.PermissionError)

	frappe.local.login_manager.login_as(user)
	frappe.db.commit()
	redirect("/desk")


def configure_login():
	"""Register the Feishu login button using Frappe's Social Login Key UI."""
	config = load_config()
	base_url = config["callback_url"].removesuffix(CALLBACK_PATH)
	provider = "飞书"
	# Reuse the original absolute URL record when upgrading to a same-origin button.
	key = frappe.db.get_value(
		"Social Login Key", {"authorize_url": ["in", [START_PATH, base_url + START_PATH]]}, "name"
	)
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
			"custom_base_url": 0,
			"authorize_url": START_PATH,
			"auth_url_data": json.dumps({"redirect_uri": CALLBACK_PATH}),
			"access_token_url": TOKEN_URL,
			"redirect_url": CALLBACK_PATH,
			"api_endpoint": USER_INFO_URL,
			"sign_ups": "Deny",
			"show_in_resource_metadata": 0,
		}
	)
	doc.save(ignore_permissions=True)
	frappe.db.commit()
