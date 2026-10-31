"""Refund requests: who may ask, who must approve, and when the money goes out.

Requested -> (Pending Approval -> Approved | Rejected) -> Sent -> Succeeded | Failed | Unknown.
Every step is checked here on the server: buttons only reflect it.
"""

import frappe
from frappe import _
from frappe.utils import flt, now_datetime

from . import service
from .utils import dec, get_settings

REQUEST_DOCTYPE = "Tamara Refund Request"
DEFAULT_ROLES = ("System Manager", "Accounts Manager", "Tamara Manager")
OPEN_STATES = ("Requested", "Pending Approval", "Approved", "Sent", "Unknown")


def _rule_for(company, pos_profile, settings=None):
	rows = (settings or get_settings()).get("refund_rules") or []
	return next((r for r in rows if r.company == company and pos_profile and r.pos_profile == pos_profile), None) or next(
		(r for r in rows if r.company == company and not r.pos_profile), None
	)


def _has_role(role) -> bool:
	return role in frappe.get_roles()


def _in_company_scope(company) -> bool:
	return frappe.has_permission("Company", "read", company)


def _required_role(rule, amount):
	"""None: no approval needed. A rule's limits: send, then approver, then escalation."""
	if not rule:
		return "*"  # no rule: another manager approves
	if flt(rule.auto_approve_up_to) and flt(amount) <= flt(rule.auto_approve_up_to):
		return None
	if not flt(rule.approver_limit) or flt(amount) <= flt(rule.approver_limit):
		return rule.approver_role
	return rule.escalation_role or "System Manager"


def _may_decide(request) -> bool:
	if request.required_role == "*":
		return any(_has_role(role) for role in DEFAULT_ROLES)
	return _has_role(request.required_role)


def _open_amount(tamara_payment, excluding=None) -> float:
	rows = frappe.get_all(
		REQUEST_DOCTYPE,
		filters={"tamara_payment": tamara_payment, "state": ["in", list(OPEN_STATES)], "name": ["!=", excluding or ""]},
		pluck="amount",
	)
	return flt(sum(flt(a) for a in rows), 2)


def request_refund(tamara_payment=None, amount=None, reason=None, credit_note=None) -> dict:
	settings = get_settings()
	if credit_note:
		note = frappe.get_doc("Sales Invoice", credit_note)
		note.check_permission("read")
		tamara_payment = tamara_payment or service.find_payment_for_credit_note(credit_note)
	elif settings.get("require_credit_note"):
		frappe.throw(_("A Tamara refund needs an approved credit note."))
	if not tamara_payment:
		frappe.throw(_("Select the Tamara payment to refund."))
	tp = service.get_tamara_payment(tamara_payment)
	if not _in_company_scope(tp.company):
		raise frappe.PermissionError(_("You have no access to company {0}.").format(tp.company))

	rule = _rule_for(tp.company, tp.pos_profile, settings)
	if rule:
		if not _has_role(rule.requester_role):
			raise frappe.PermissionError(_("Your role cannot request Tamara refunds here."))
	elif not any(_has_role(role) for role in DEFAULT_ROLES):
		raise frappe.PermissionError(_("Your role cannot request Tamara refunds here."))

	available = dec(tp.captured_amount) - dec(tp.refunded_amount) - dec(_open_amount(tp.name))
	if credit_note and not amount:
		total = frappe.db.get_value("Sales Invoice", credit_note, ["rounded_total", "grand_total"], as_dict=True)
		# On a split sale the credit note can be larger than Tamara's part: the rest goes back as it was paid.
		amount = min(abs(dec(flt(total.rounded_total) or flt(total.grand_total))), max(available, dec(0)))
	wanted = dec(amount)
	if wanted <= 0 or wanted > available:
		frappe.throw(_("Refund amount must be between 0 and {0}.").format(max(available, dec(0))))

	required = _required_role(rule, wanted) if settings.get("require_refund_approval") else None
	request = frappe.get_doc(
		{
			"doctype": REQUEST_DOCTYPE,
			"tamara_payment": tp.name,
			"company": tp.company,
			"pos_profile": tp.pos_profile,
			"amount": float(wanted),
			"credit_note": credit_note,
			"reason": reason,
			"state": "Requested" if required is None else "Pending Approval",
			"requested_by": frappe.session.user,
			"required_role": required,
			"merchant_refund_id": f"{tp.name}-{frappe.generate_hash(length=10)}",
		}
	).insert(ignore_permissions=True)
	if required is None:
		return _send(request)
	frappe.db.commit()
	return _summary(request)


def approve(name, note=None) -> dict:
	request = _locked(name)
	_check_decider(request)
	request.state = "Approved"
	_decide(request, note)
	return _send(request)


def reject(name, note=None) -> dict:
	request = _locked(name)
	# Withdrawing your own request sends no money, so it needs no second person.
	if request.state != "Pending Approval" or request.requested_by != frappe.session.user:
		_check_decider(request)
	request.state = "Rejected"
	_decide(request, note)
	request.save(ignore_permissions=True)
	return _summary(request)


def _locked(name):
	frappe.db.get_value(REQUEST_DOCTYPE, name, "name", for_update=True)
	return frappe.get_doc(REQUEST_DOCTYPE, name)


def _check_decider(request):
	if request.state != "Pending Approval":
		frappe.throw(_("This request is {0}.").format(request.state))
	# Administrator may decide its own requests. Everyone else needs a second person.
	if request.requested_by == frappe.session.user and frappe.session.user != "Administrator":
		raise frappe.PermissionError(_("You cannot decide your own refund request."))
	if not _in_company_scope(request.company) or not _may_decide(request):
		raise frappe.PermissionError(_("Your role cannot decide this refund."))


def _decide(request, note):
	request.decided_by = frappe.session.user
	request.decided_on = now_datetime()
	request.decision_note = note


def _send(request) -> dict:
	"""Sent is committed first. service.refund_payment commits its own record before calling Tamara."""
	request.state = "Sent"
	request.save(ignore_permissions=True)
	frappe.db.commit()
	try:
		tp = service.refund_payment(
			request.tamara_payment,
			request.amount,
			request.reason,
			request.credit_note,
			merchant_refund_id=request.merchant_refund_id,
		)
	except Exception:
		frappe.db.rollback()
		follow_refund_rows(request.tamara_payment)
		frappe.db.commit()
		raise
	follow_refund_rows(tp.name)
	return service.summarize(tp)


def follow_refund_rows(tamara_payment: str):
	"""Requests follow the refund rows, which is where Tamara's answer lands."""
	rows = frappe.get_all(
		"Tamara Payment Refund",
		filters={"parent": tamara_payment, "merchant_refund_id": ["is", "set"]},
		fields=["merchant_refund_id", "state", "refund_id"],
	)
	for row in rows:
		state = {"Succeeded": "Succeeded", "Failed": "Failed", "Unknown": "Unknown"}.get(row.state)
		request = frappe.db.get_value(REQUEST_DOCTYPE, {"merchant_refund_id": row.merchant_refund_id}, "name")
		if state and request:
			frappe.db.set_value(REQUEST_DOCTYPE, request, {"state": state, "refund_id": row.refund_id})


def _summary(request) -> dict:
	return {
		"request": request.name,
		"state": request.state,
		"amount": flt(request.amount),
		"required_role": request.required_role,
		"message": _("Refund request {0} is waiting for approval.").format(request.name)
		if request.state == "Pending Approval"
		else _("Refund request {0} is {1}.").format(request.name, request.state),
	}
