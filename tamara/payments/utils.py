"""Shared constants and helpers for the Tamara integration. Keep this module free of API calls.

Endpoints and payloads follow Tamara's official SDK (github.com/tamara-solution/php-sdk); the full
pages of docs.tamara.co were not read, so check against them and the sandbox before going live.
Statuses are lowercase, as Tamara sends them.
"""

import json
from decimal import ROUND_HALF_UP, Decimal
from contextlib import contextmanager
from datetime import datetime, timezone
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import frappe
from frappe import _
from frappe.utils import cint, get_datetime, get_url
from frappe.utils.data import get_system_timezone

SETTINGS_DOCTYPE = "Tamara Settings"
PAYMENT_DOCTYPE = "Tamara Payment"
DEFAULT_LOGO = "/assets/tamara/images/tamara-logo.jpg"

API_BASE_URLS = {"Sandbox": "https://api-sandbox.tamara.co", "Production": "https://api.tamara.co"}
SUPPORTED_REFERENCE_DOCTYPES = ("Sales Invoice", "Sales Order", "POS Invoice")

# Merchant countries by document currency. Amounts are sent with 2 decimals, so 3-decimal currencies
# (KWD, BHD, OMR) are left out until they are handled.
COUNTRY_BY_CURRENCY = {"SAR": "SA", "AED": "AE"}
PHONE_COUNTRY_CODES = {"SAR": "966", "AED": "971"}
SUPPORTED_CURRENCIES = tuple(COUNTRY_BY_CURRENCY)

CHANNEL_QR = "In-store QR"
CHANNEL_SMS = "In-store SMS"
CHANNEL_ONLINE = "Online"
CHANNEL_APP = "Mobile App"
CHANNELS = (CHANNEL_QR, CHANNEL_SMS, CHANNEL_ONLINE, CHANNEL_APP)
IN_STORE_CHANNELS = (CHANNEL_QR, CHANNEL_SMS)

NEW = "new"
APPROVED = "approved"
AUTHORISED = "authorised"
UPDATED = "updated"
PARTIALLY_CAPTURED = "partially_captured"
FULLY_CAPTURED = "fully_captured"
PARTIALLY_REFUNDED = "partially_refunded"
FULLY_REFUNDED = "fully_refunded"
DECLINED = "declined"
CANCELED = "canceled"
EXPIRED = "expired"

# In-store orders go new -> fully_captured: Tamara captures them itself. Online orders go
# new -> approved -> authorised -> captured, and we make the last two calls.
PENDING_STATUSES = (NEW, APPROVED)
# Tamara has confirmed the money for these.
PAID_STATUSES = (AUTHORISED, UPDATED, PARTIALLY_CAPTURED, FULLY_CAPTURED, PARTIALLY_REFUNDED, FULLY_REFUNDED)
LOST_STATUSES = (DECLINED, CANCELED, EXPIRED)
KNOWN_STATUSES = PENDING_STATUSES + PAID_STATUSES + LOST_STATUSES

# Tamara's default for SMS sessions. A longer one needs Tamara's approval, so it is sent only if changed.
SESSION_DEFAULT_MINUTES = 15
WEBHOOK_EVENTS = (
	"order_approved",
	"order_declined",
	"order_authorised",
	"order_canceled",
	"order_captured",
	"order_refunded",
	"order_expired",
)

PAYMENT_METHOD_NAME = {"en": "Pay with Tamara", "ar": "ادفع مع تمارا"}
MESSAGES = {
	"failed": {
		"en": "Tamara could not approve this purchase. Please use another payment method.",
		"ar": "تعذرت موافقة تمارا على هذه العملية. الرجاء استخدام طريقة دفع أخرى.",
	},
	"cancel": {
		"en": "The payment was cancelled. Please retry or choose another payment method.",
		"ar": "أُلغيت عملية الدفع. حاول مجددًا أو اختر طريقة دفع أخرى.",
	},
	"unavailable": {
		"en": "Tamara is currently unavailable. Please choose another payment method.",
		"ar": "خدمة تمارا غير متاحة حاليًا. الرجاء اختيار طريقة دفع أخرى.",
	},
	"success": {
		"en": "Your payment with Tamara was successful. Thank you!",
		"ar": "تم الدفع عبر تمارا بنجاح. شكرًا لك!",
	},
	"pending": {
		"en": "Confirming your payment…",
		"ar": "جارٍ تأكيد عملية الدفع…",
	},
	"unknown": {
		"en": "We could not verify the payment. Do not retry it until it is verified.",
		"ar": "لم نتمكن من التحقق من الدفع؛ لا تعد محاولة الدفع قبل التحقق.",
	},
}


def get_settings():
	return frappe.get_cached_doc(SETTINGS_DOCTYPE)


def get_logo(settings=None) -> str:
	"""The file set in Tamara Settings, or the one shipped with the app."""
	return (settings or get_settings()).get("logo") or DEFAULT_LOGO


@contextmanager
def as_administrator():
	"""Run as Administrator, then give the request back its own session (see mysys_tabby)."""
	local = frappe.local
	user = local.session.user
	if user == "Administrator":
		yield
		return
	saved = (local.session.sid, local.session.data, local.form_dict)
	frappe.set_user("Administrator")
	try:
		yield
	finally:
		frappe.set_user(user)
		local.session.sid, local.session.data, local.form_dict = saved


def ensure_enabled(settings=None):
	settings = settings or get_settings()
	if not settings.get("enabled"):
		frappe.throw(_("Tamara payments are disabled. Enable them in Tamara Settings."))


def get_secret(settings, fieldname: str) -> str | None:
	if not settings.get(fieldname):
		return None
	value = settings.get_password(fieldname, raise_exception=False)
	return value.strip() if value else None


def dec(value) -> Decimal:
	"""Money for comparing and subtracting, rounded as ERPNext shows it (two places here)."""
	return Decimal(str(value or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def get_int_setting(fieldname: str, default: int, settings=None) -> int:
	settings = settings or get_settings()
	return cint(settings.get(fieldname)) or default


def undetermined_seconds(settings=None) -> int:
	return get_int_setting("max_pending_duration", 60, settings) * 60


def split_tender_allowed(account) -> bool:
	return bool(account.get("enable_split_tender"))


def account_for(company=None, settings=None):
	"""The company's own merchant account, or the default one held on Tamara Settings. Comes only
	from the server's records, never from what a screen sends."""
	settings = settings or get_settings()
	row = next((r for r in settings.get("merchant_accounts") or [] if r.company == company), None)
	return row or settings


def all_accounts(settings=None) -> list:
	settings = settings or get_settings()
	return [settings, *(settings.get("merchant_accounts") or [])]


def get_api_token(account=None) -> str:
	token = get_secret(account or get_settings(), "api_token")
	if not token:
		company = (account or {}).get("company") if account else None
		if company:
			frappe.throw(_("Company {0} has its own row in Tamara Settings with no API Token. Add it, or remove the row.").format(company))
		frappe.throw(_("Please set the API Token in Tamara Settings."))
	return token


def is_sandbox(account=None) -> bool:
	account = account or get_settings()
	return account.get("environment") != "Production"


def get_api_base_url(account=None) -> str:
	return API_BASE_URLS["Sandbox" if is_sandbox(account) else "Production"]


def get_session_minutes(settings=None) -> int:
	settings = settings or get_settings()
	return cint(settings.get("session_timeout")) or SESSION_DEFAULT_MINUTES


def has_branch_field(doctype: str) -> bool:
	"""True when the doctype has a `branch` Link to Branch (ours, the sister app's, or the site's own)."""
	field = frappe.get_meta(doctype).get_field("branch")
	return bool(field and field.fieldtype == "Link" and field.options == "Branch")


def branch_of(pos_profile=None, doc=None) -> str | None:
	"""The branch of a sale: its POS Profile's branch, else the document's own `branch` if it has one."""
	branch = None
	if pos_profile and has_branch_field("POS Profile"):
		branch = frappe.db.get_value("POS Profile", pos_profile, "branch")
	if not branch and doc is not None:
		branch = doc.get("branch")
	return branch or None


def store_row_for(settings, company=None, pos_profile=None, branch=None):
	"""The Stores row of a sale: the row of its POS Profile, else the row of its branch. A branch row
	for the sale's company is preferred to one for any company, and one of another company never
	applies. (The row's company is `for_company`: a field named `company` would take the user's
	default company on every new row.)"""
	rows = settings.get("stores") or []
	if pos_profile:
		row = next(
			(r for r in rows if r.pos_profile == pos_profile and (not r.get("for_company") or r.for_company == company)),
			None,
		)
		if row:
			return row
	if branch:
		candidates = [r for r in rows if not r.pos_profile and r.get("branch") == branch]
		return next((r for r in candidates if company and r.get("for_company") == company), None) or next(
			(r for r in candidates if not r.get("for_company")), None
		)
	return None


def get_store_code(settings, account, pos_profile=None, branch=None, company=None) -> str | None:
	"""Resolution order: the POS Profile's row, the branch's row, the company account, Tamara Settings."""
	company = company or account.get("company")
	row = store_row_for(settings, company, pos_profile, branch)
	return (row and row.store_code) or account.get("store_code") or settings.get("store_code")


def store_for(company, pos_profile=None, doc=None, settings=None):
	"""Everything a sale needs from Tamara Settings: its company's account, its branch, its store code,
	and whether Tamara is turned off for that branch or POS Profile."""
	settings = settings or get_settings()
	account = account_for(company, settings)
	branch = branch_of(pos_profile, doc)
	row = store_row_for(settings, company, pos_profile, branch)
	return frappe._dict(
		account=account,
		branch=branch,
		store_code=get_store_code(settings, account, pos_profile, branch, company),
		disabled=bool(row and row.get("disabled")),
	)


def normalize_status(status) -> str:
	return (status or "").strip().lower()


def tamara_lang(lang=None) -> str:
	lang = (lang or getattr(frappe.local, "lang", None) or "en").lower()
	return "ar" if lang.split("-")[0] == "ar" else "en"


def tamara_locale(lang=None) -> str:
	return "ar_SA" if tamara_lang(lang) == "ar" else "en_US"


def message(key: str, lang=None) -> str:
	return MESSAGES.get(key, MESSAGES["failed"])[tamara_lang(lang)]


def to_tamara_datetime(value=None) -> str:
	"""System-timezone datetime (default: now) -> ISO 8601 UTC string."""
	if not value:
		return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
	dt = get_datetime(value)
	if dt.tzinfo is None:
		dt = dt.replace(tzinfo=ZoneInfo(get_system_timezone()))
	return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def from_tamara_datetime(value) -> datetime | None:
	"""ISO 8601 string from Tamara -> naive datetime in the system timezone."""
	if not value:
		return None
	try:
		dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
	except ValueError:
		return None
	if dt.tzinfo is None:
		dt = dt.replace(tzinfo=timezone.utc)
	return dt.astimezone(ZoneInfo(get_system_timezone())).replace(tzinfo=None)


def local_mobile(phone, currency) -> str | None:
	"""The number as 5XXXXXXXX, the form in Tamara's in-store examples, when it is a mobile of the
	currency's country. To be confirmed on the sandbox; this is the only place that sets the format.

	Accepts 05XXXXXXXX, 5XXXXXXXX, 9665XXXXXXXX, +966 5X XXX XXXX and 00966…; anything else is None.
	"""
	code = PHONE_COUNTRY_CODES.get((currency or "").upper())
	if not code or not phone:
		return None
	phone = str(phone).strip()
	international = phone.startswith("+")
	digits = "".join(ch for ch in phone if ch.isdigit())
	if not international and digits.startswith("00"):
		digits, international = digits[2:], True
	if digits.startswith(code):
		national = digits[len(code) :]
	elif international:
		return None  # another country
	else:
		national = digits
	national = national[1:] if national.startswith("0") else national
	if len(national) != 9 or not national.startswith("5"):
		return None
	return national


def clip(value, length=255):
	if value is None:
		return None
	value = str(value).strip()
	return value[:length] if len(value) > length else value


def get_webhook_url() -> str:
	return get_url("/api/method/tamara.payments.webhook.handle")


def safe_return_url(url, settings=None) -> str | None:
	"""Allow relative paths, this site's host, or prefixes listed in Tamara Settings (e.g. app deep links)."""
	if not url:
		return None
	url = str(url).strip()
	if url.startswith("/") and not url.startswith("//"):
		return url
	settings = settings or get_settings()
	parsed = urlparse(url)
	if parsed.scheme in ("http", "https") and parsed.netloc == urlparse(get_url()).netloc:
		return url
	allowed = [p.strip() for p in (settings.get("allowed_return_urls") or "").splitlines() if p.strip()]
	if any(url.startswith(prefix) for prefix in allowed):
		return url
	frappe.throw(_("Return URL {0} is not allowed. Add its prefix to Tamara Settings.").format(url))


def make_qr_data_uri(text: str) -> str:
	"""Black-and-white PNG QR code for `text` as a data URI."""
	import pyqrcode

	qr = pyqrcode.create(text, error="M")
	return "data:image/png;base64," + qr.png_as_base64_str(scale=5, quiet_zone=2)


SENSITIVE_KEY_PARTS = ("token", "phone", "email", "national", "first_name", "last_name", "address", "date_of_birth")


def sanitize(data):
	"""What is kept of an incoming payload: never tokens or the customer's personal details."""
	if isinstance(data, dict):
		return {
			k: "***" if any(part in str(k).lower() for part in SENSITIVE_KEY_PARTS) else sanitize(v)
			for k, v in data.items()
		}
	if isinstance(data, list):
		return [sanitize(v) for v in data]
	return data


def dumps(data, limit=60000) -> str:
	text = json.dumps(data, ensure_ascii=False, indent=1, default=str)
	return text if len(text) <= limit else text[:limit]


def boot_session(bootinfo):
	if frappe.session.user == "Guest":
		return
	try:
		settings = get_settings()
		if not settings.get("enabled"):
			return
		bootinfo.tamara = {
			"enabled": 1,
			"test_mode": is_sandbox(settings),
			"mode_of_payment": settings.get("mode_of_payment"),
			"currencies": SUPPORTED_CURRENCIES,
			"enable_qr": bool(settings.get("enable_qr") and settings.get("qr_platform")),
			"enable_sms": settings.get("enable_sms"),
			"poll_seconds": get_int_setting("poll_interval_seconds", 5, settings),
			"logo": get_logo(settings),
		}
	except Exception:
		# Never break desk boot because of Tamara configuration.
		frappe.clear_last_message()
