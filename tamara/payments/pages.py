"""Context for /tamara/success, /tamara/cancel and /tamara/failure (merchant_url).

The redirect is only a trigger: the status shown is verified with Tamara server-side.
"""

import frappe
from frappe.utils import cint

from .client import TamaraAPIError
from .service import compute_outcome, summarize, sync_payment_as_system
from .utils import IN_STORE_CHANNELS, PAYMENT_DOCTYPE, message, tamara_lang

MAX_REFRESH_ATTEMPTS = 24  # ~2 minutes of "Confirming your payment…"

LABELS = {
	"title": {"en": "Tamara payment", "ar": "الدفع عبر تمارا"},
	"continue": {"en": "Continue", "ar": "متابعة"},
	"back": {"en": "Back to store", "ar": "العودة إلى المتجر"},
	"close_page": {"en": "You can close this page now.", "ar": "يمكنك إغلاق هذه الصفحة الآن."},
	"order": {"en": "Order", "ar": "الطلب"},
	"still_pending": {
		"en": "We are still confirming your payment. You will be notified once it is confirmed.",
		"ar": "ما زلنا نؤكد عملية الدفع، وسيتم إشعارك فور تأكيدها.",
	},
}
OUTCOME_MESSAGES = {"paid": "success", "failed": "failed", "cancelled": "cancel"}


def get_result_context(context, kind: str):
	context.no_cache = 1
	# Tamara appends orderId and paymentStatus to the merchant URLs.
	order_id = frappe.form_dict.get("orderId") or frappe.form_dict.get("order_id")
	attempt = cint(frappe.form_dict.get("attempt"))
	name = order_id and frappe.db.get_value(PAYMENT_DOCTYPE, {"order_id": order_id}, "name")

	tp = None
	if name:
		try:
			tp = sync_payment_as_system(name, source=f"redirect:{kind}")
		except TamaraAPIError:
			tp = frappe.get_doc(PAYMENT_DOCTYPE, name)
		except Exception:
			# The customer's page must still render; webhooks and the scheduler retry the processing.
			frappe.db.rollback()
			frappe.log_error(title="Tamara redirect page sync failed", message=frappe.get_traceback())
			tp = frappe.get_doc(PAYMENT_DOCTYPE, name)

	lang = tamara_lang(tp.lang if tp else frappe.form_dict.get("lang"))
	if tp:
		outcome = compute_outcome(tp.status, tp.channel)
	else:
		outcome = {"success": "pending", "cancel": "cancelled", "failure": "failed"}[kind]

	if outcome == "pending":
		text = message("pending", lang) if attempt < MAX_REFRESH_ATTEMPTS else LABELS["still_pending"][lang]
	else:
		text = message(OUTCOME_MESSAGES[outcome], lang)

	return_url = None
	if tp:
		return_url = {
			"paid": tp.success_return_url,
			"failed": tp.failure_return_url or tp.cancel_return_url,
			"cancelled": tp.cancel_return_url,
		}.get(outcome)
	offline = bool(tp and tp.channel in IN_STORE_CHANNELS)

	context.title = LABELS["title"][lang]
	context.tamara = frappe._dict(
		lang=lang,
		dir="rtl" if lang == "ar" else "ltr",
		outcome=outcome,
		message=text,
		summary=summarize(tp) if tp else None,
		return_url=return_url,
		return_label=LABELS["continue" if outcome == "paid" else "back"][lang],
		close_hint=LABELS["close_page"][lang] if offline and not return_url else None,
		order_label=LABELS["order"][lang],
		refresh=outcome == "pending" and bool(tp) and attempt < MAX_REFRESH_ATTEMPTS,
		next_attempt=attempt + 1,
	)
	return context
