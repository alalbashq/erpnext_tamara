"""Build Tamara checkout, capture and cancel payloads from ERPNext documents.

Rule: total_amount == Σ(item.total_amount) + shipping_amount + tax_amount - discount.
"""

import frappe
from frappe import _
from frappe.utils import cint, flt, get_url, getdate

from .utils import (
	CHANNEL_APP,
	COUNTRY_BY_CURRENCY,
	SESSION_DEFAULT_MINUTES,
	SUPPORTED_CURRENCIES,
	clip,
	get_session_minutes,
	local_mobile,
	tamara_locale,
	to_tamara_datetime,
)


def money(amount, currency) -> dict:
	return {"amount": flt(amount, 2), "currency": currency}


def document_total(doc) -> float:
	if doc.get("rounded_total") and not cint(doc.get("disable_rounded_total")):
		return flt(doc.rounded_total, 2)
	return flt(doc.grand_total, 2)


def _item(reference_id, name, sku, quantity, total, currency, unit_price=None) -> dict:
	return {
		"reference_id": clip(reference_id),
		"type": "Physical",
		"name": clip(name),
		"sku": clip(sku),
		"quantity": quantity,
		"unit_price": money(unit_price if unit_price is not None else total, currency),
		"tax_amount": money(0, currency),
		"discount_amount": money(0, currency),
		"total_amount": money(total, currency),
	}


def summary_lines(doc, amount, currency) -> dict:
	"""One line for the whole amount — used for partial payments (balance due / split tender)."""
	label = f"{_(doc.doctype)} {doc.name}"
	return {
		"items": [_item(doc.name, label, doc.name, 1, amount, currency)],
		"tax": 0.0,
		"discount": 0.0,
	}


def build_order_lines(doc, amount, currency) -> dict:
	"""Items, tax and discount that add up exactly to `amount`."""
	amount = flt(amount, 2)
	if abs(amount - document_total(doc)) >= 0.01:
		return summary_lines(doc, amount, currency)

	items, lines_total = [], 0.0
	for row in doc.get("items") or []:
		qty = flt(row.qty)
		line_total = flt(row.get("net_amount") if row.get("net_amount") is not None else row.amount, 2)
		if qty <= 0 or line_total < 0:
			continue
		title = row.get("item_name") or row.item_code
		if qty == int(qty) and abs(flt(line_total / qty, 2) * qty - line_total) < 0.005:
			quantity, unit_price = int(qty), flt(line_total / qty, 2)
		else:
			# Fractional quantities (kg, m…) are sent as one line so totals stay exact.
			quantity, unit_price = 1, line_total
			title = f"{title} x {qty:g} {row.get('uom') or ''}".strip()
		item = _item(row.item_code, title, row.item_code, quantity, line_total, currency, unit_price)
		if row.get("image"):
			item["image_url"] = row.image if row.image.startswith("http") else get_url(row.image)
		items.append(item)
		lines_total += line_total

	if not items:
		return summary_lines(doc, amount, currency)

	tax = max(flt(doc.get("total_taxes_and_charges"), 2), 0.0)
	discount = 0.0
	# Rounding adjustments and grand-total discounts end up here.
	diff = flt(amount - flt(lines_total, 2) - tax, 2)
	if diff > 0:
		tax = flt(tax + diff, 2)
	elif diff < 0:
		discount = flt(-diff, 2)
	return {"items": items, "tax": tax, "discount": discount}


def get_contact(doc, phone=None) -> dict:
	customer = frappe.get_cached_doc("Customer", doc.customer) if doc.get("customer") else None
	return frappe._dict(
		name=doc.get("customer_name") or (customer and customer.customer_name) or doc.get("customer"),
		phone=phone
		or doc.get("contact_mobile")
		or doc.get("contact_phone")
		or (customer and (customer.get("mobile_no") or customer.get("phone"))),
		email=doc.get("contact_email") or (customer and customer.get("email_id")),
	)


def _require_mobile(contact, currency) -> str:
	if not contact.phone:
		frappe.throw(_("A customer mobile number is required for Tamara."), title=_("Mobile number"))
	mobile = local_mobile(contact.phone, currency)
	if not mobile:
		frappe.throw(
			_("Tamara needs a mobile number of the invoice's country. {0} is not one.").format(contact.phone),
			title=_("Mobile number"),
		)
	return mobile


def _validate(doc, amount) -> str:
	currency = (doc.get("currency") or "").upper()
	if currency not in SUPPORTED_CURRENCIES:
		frappe.throw(
			_("Tamara supports {0} only. This document is in {1}.").format(
				", ".join(SUPPORTED_CURRENCIES), currency or "-"
			)
		)
	if flt(amount, 2) <= 0:
		frappe.throw(_("Amount to pay with Tamara must be greater than zero."))
	return currency


def build_qr_payload(doc, *, amount, reference, lang, settings, store_code=None) -> dict:
	"""POST /checkout/in-store — the returned deep link is shown as a QR."""
	currency = _validate(doc, amount)
	platform = (settings.get("qr_platform") or "").strip()
	if not platform:
		frappe.throw(_("Set the QR Platform in Tamara Settings. Tamara provides the value."))
	payload = {
		"amount": money(amount, currency),
		"order_reference_id": reference,
		"order_number": clip(doc.name),
		"platform": platform,
		"locale": tamara_locale(lang),
	}
	if store_code:
		payload["additional_data"] = {"store_code": clip(store_code)}
	return payload


def build_sms_payload(doc, *, amount, reference, lang, settings, phone=None, store_code=None) -> dict:
	"""POST /checkout/in-store-session — Tamara sends the customer an SMS with the payment link."""
	currency = _validate(doc, amount)
	contact = get_contact(doc, phone)
	lines = build_order_lines(doc, amount, currency)
	# In-store sessions have no order-level tax / discount: only the items must add up to the total.
	if lines["tax"] or lines["discount"]:
		lines = summary_lines(doc, amount, currency)
	payload = {
		"total_amount": money(amount, currency),
		"phone_number": _require_mobile(contact, currency),
		"order_reference_id": reference,
		"order_number": clip(doc.name),
		"items": lines["items"],
		"locale": tamara_locale(lang),
	}
	if get_session_minutes(settings) != SESSION_DEFAULT_MINUTES:
		payload["expiry_time"] = get_session_minutes(settings)
	if contact.email:
		payload["email"] = clip(contact.email)
	if store_code:
		payload["additional_data"] = {"store_code": clip(store_code)}
	return payload


def _split_name(full_name) -> tuple[str, str]:
	parts = (full_name or "").split()
	if not parts:
		return "", ""
	return parts[0], " ".join(parts[1:]) or parts[0]


def get_shipping_address(doc, contact, mobile, country_code) -> dict:
	address_name = doc.get("shipping_address_name") or doc.get("customer_address")
	address = frappe.get_cached_doc("Address", address_name) if address_name else None
	if not (address and address.city and address.address_line1):
		frappe.throw(_("A customer address with city and street is required for Tamara checkout."))
	first_name, last_name = _split_name(contact.name)
	return {
		"first_name": clip(first_name),
		"last_name": clip(last_name),
		"line1": clip(address.address_line1),
		"line2": clip(address.get("address_line2")) or "",
		"region": clip(address.get("state")) or clip(address.city),
		"postal_code": clip(address.get("pincode")) or "",
		"city": clip(address.city),
		"country_code": country_code,
		"phone_number": mobile,
	}


def build_checkout_payload(doc, *, amount, reference, channel, lang, settings, merchant_urls, phone=None) -> dict:
	"""POST /checkout — the customer is redirected to `checkout_url`."""
	currency = _validate(doc, amount)
	country_code = COUNTRY_BY_CURRENCY[currency]
	contact = get_contact(doc, phone)
	mobile = _require_mobile(contact, currency)
	if not contact.email:
		frappe.throw(_("Customer details required for Tamara checkout: {0}").format(_("Email")))
	first_name, last_name = _split_name(contact.name)
	lines = build_order_lines(doc, amount, currency)
	address = get_shipping_address(doc, contact, mobile, country_code)
	payment_type = settings.get("payment_type") or "PAY_BY_INSTALMENTS"
	payload = {
		"order_reference_id": reference,
		"order_number": clip(doc.name),
		"total_amount": money(amount, currency),
		"description": clip(f"{doc.doctype} {doc.name}"),
		"country_code": country_code,
		"payment_type": payment_type,
		"locale": tamara_locale(lang),
		"items": lines["items"],
		"consumer": {
			"first_name": clip(first_name),
			"last_name": clip(last_name),
			"phone_number": mobile,
			"email": clip(contact.email),
		},
		"shipping_address": address,
		"billing_address": address,
		"discount": {"name": "Discount", "amount": money(lines["discount"], currency)},
		"tax_amount": money(lines["tax"], currency),
		"shipping_amount": money(0, currency),
		"merchant_url": merchant_urls,
		"platform": "ERPNext",
		"risk_assessment": build_risk_assessment(doc, settings),
		"is_mobile": channel == CHANNEL_APP,
	}
	if payment_type == "PAY_BY_INSTALMENTS" and cint(settings.get("instalments")):
		payload["instalments"] = cint(settings.instalments)
	return payload


def build_risk_assessment(doc, settings) -> dict:
	"""Only what ERPNext really knows about this customer. Lines of business with their own required
	details (telecom, travel) stop here: those come from the merchant's systems, and are never made up."""
	if (settings.get("risk_category") or "General") != "General":
		frappe.throw(
			_("Requires Merchant Data: {0} checkouts need risk details ERPNext does not hold.").format(
				settings.risk_category
			)
		)
	if not doc.get("customer"):
		return {}
	customer = frappe.db.get_value("Customer", doc.customer, ["creation", "loyalty_program"], as_dict=True)
	paid = frappe.get_all(
		"Sales Invoice",
		filters={"customer": doc.customer, "docstatus": 1, "is_return": 0, "outstanding_amount": ["<=", 0]},
		fields=["posting_date"],
		order_by="posting_date asc",
	)
	risk = {
		"account_creation_date": getdate(customer.creation).strftime("%d-%m-%Y"),
		"is_premium_customer": bool(customer.loyalty_program),
		"total_order_count": len(paid),
	}
	if paid:
		risk["date_first_paid"] = getdate(paid[0].posting_date).strftime("%d-%m-%Y")
		risk["date_last_paid"] = getdate(paid[-1].posting_date).strftime("%d-%m-%Y")
	return risk


def build_eligibility_payload(amount, currency, phone=None, email=None) -> dict:
	customer = {}
	mobile = local_mobile(phone, currency)
	if mobile:
		customer["phone_number"] = mobile
	if email:
		customer["email"] = clip(email)
	return {"order": money(amount, currency), "customer": customer}


def _order_money(order, field, currency) -> dict:
	value = order.get(field) or {}
	return money(value.get("amount"), currency)


def build_capture_payload(order: dict, order_id, amount, currency, shipping_company) -> dict:
	"""Full capture repeats the order's own lines; capturing a remainder sends one summary line."""
	remainder = bool(flt((order.get("captured_amount") or {}).get("amount")))
	discount = order.get("discount_amount") or {}
	discount = discount.get("amount") if isinstance(discount.get("amount"), dict) else discount
	payload = {
		"order_id": order_id,
		"total_amount": money(amount, currency),
		"shipping_info": {
			"shipped_at": to_tamara_datetime(),
			"shipping_company": clip(shipping_company) or "In-store",
		},
	}
	if remainder or not order.get("items"):
		payload["items"] = [_item(order_id, "Remaining amount", order_id, 1, amount, currency)]
		payload["tax_amount"] = money(0, currency)
		payload["shipping_amount"] = money(0, currency)
		payload["discount_amount"] = money(0, currency)
	else:
		payload["items"] = order["items"]
		payload["tax_amount"] = _order_money(order, "tax_amount", currency)
		payload["shipping_amount"] = _order_money(order, "shipping_amount", currency)
		payload["discount_amount"] = money((discount or {}).get("amount"), currency)
	return payload


def build_cancel_payload(order: dict, order_id, amount, currency) -> dict:
	return {
		"total_amount": money(amount, currency),
		"items": [_item(order_id, "Cancelled amount", order_id, 1, amount, currency)],
		"tax_amount": money(0, currency),
		"shipping_amount": money(0, currency),
		"discount_amount": money(0, currency),
	}
