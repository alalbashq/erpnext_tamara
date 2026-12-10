"""Split tender, posting recovery, refund approvals, events, settlement and online additions.
Against FakeTamara on a throw-away site: this proves our logic, not Tamara's behaviour."""

import csv
import io
import json
from unittest.mock import patch

import frappe
from frappe.utils import flt, nowdate

from tamara.payments import api, events, online, payload, refunds, service, settlement, tasks
from tamara.tests.test_integration import MODE, PHONE, TamaraTestCase


def _commit_settings(**values):
	settings = frappe.get_doc("Tamara Settings")
	settings.update(values)
	settings.save()
	frappe.clear_document_cache("Tamara Settings", "Tamara Settings")
	# Settings warnings stay in the message log, and ksa_compliance raises whatever it finds there.
	frappe.clear_messages()


def _cash_mode(company, cash):
	if frappe.db.exists("Mode of Payment", "Tamara Test Cash"):
		return
	mop = frappe.get_doc(
		{
			"doctype": "Mode of Payment",
			"mode_of_payment": "Tamara Test Cash",
			"type": "Cash",
			"accounts": [{"company": company, "default_account": cash}],
		}
	)
	mop.flags.ignore_mandatory = True  # other apps may add required fields (ksa_compliance)
	mop.insert()


def _set_by_hand(doctype, name):
	doc = frappe.get_doc(doctype, name)
	doc.check_permission("write")


class TestSplitTender(TamaraTestCase):
	def pos_invoice(self, rate=1000):
		doc = self.invoice(submit=False, rate=rate)
		doc.is_pos = 1
		doc.append("payments", {"mode_of_payment": MODE, "amount": 0, "account": self.clearing})
		return doc

	def test_partial_amount_is_refused_until_enabled(self):
		doc = self.invoice(rate=1000)
		self.assertRaises(frappe.ValidationError, service.start_session, doc.doctype, doc.name, phone=PHONE, amount=400)
		self.assertEqual(self.fake.calls, [])

	def test_amount_is_decided_on_the_server(self):
		_commit_settings(enable_split_tender=1)
		doc = self.invoice(rate=1000)
		for bad in (-5, 1000.01, 5000):
			self.assertRaises(frappe.ValidationError, service.start_session, doc.doctype, doc.name, phone=PHONE, amount=bad)
		self.assertEqual(service.start_session(doc.doctype, doc.name, phone=PHONE, amount=400)["amount"], 400)

	def _split_sale(self):
		_commit_settings(enable_split_tender=1)
		cash = frappe.db.get_value("Account", {"company": self.company, "account_type": "Cash", "is_group": 0})
		_cash_mode(self.company, cash)
		doc = self.invoice(submit=False, rate=1000)
		result = self.pay(doc, amount=400)
		service.sync_payment(result["name"], source="test")
		doc.reload()
		doc.is_pos = 1
		doc.append("payments", {"mode_of_payment": MODE, "amount": 400, "account": self.clearing})
		doc.append("payments", {"mode_of_payment": "Tamara Test Cash", "amount": 600, "account": cash})
		return doc, result, cash

	def test_600_cash_and_400_tamara_post_once(self):
		doc, result, cash = self._split_sale()
		doc.save()
		doc.submit()
		tp = service.sync_payment(result["name"], source="test")
		self.assertTrue(tp.settled_in_invoice)
		self.assertFalse(tp.payment_entry)
		self.assertEqual(tp.internal_status, "Paid")
		self.assertEqual(flt(frappe.db.get_value("Sales Invoice", doc.name, "outstanding_amount")), 0)
		gl = frappe.get_all("GL Entry", filters={"voucher_no": doc.name, "is_cancelled": 0}, fields=["account", "debit", "credit"])
		self.assertEqual(sum(flt(g.debit) for g in gl if g.account == self.clearing), 400)
		self.assertEqual(sum(flt(g.debit) for g in gl if g.account == cash), 600)
		income = sum(flt(g.credit) for g in gl if frappe.db.get_value("Account", g.account, "root_type") == "Income")
		# A site may sell VAT-inclusive by default: income and VAT together are the sale.
		doc.reload()
		vat = sum(flt(t.base_tax_amount_after_discount_amount) for t in doc.get("taxes") or [])
		self.assertEqual(flt(income + vat, 2), 1000)
		self.assertEqual(sum(flt(g.debit) for g in gl), sum(flt(g.credit) for g in gl))

	def test_tenders_must_equal_the_total(self):
		doc, _result, _cash = self._split_sale()
		doc.payments[1].amount = 500
		doc.save()
		self.assertRaises(frappe.ValidationError, doc.submit)

	def test_row_cannot_leave_out_money_tamara_took(self):
		doc, _result, _cash = self._split_sale()
		doc.payments[0].amount = 300
		doc.payments[1].amount = 700
		doc.save()
		self.assertRaises(frappe.ValidationError, doc.submit)

	def test_second_tender_failing_leaves_the_money_visible(self):
		_doc, result, _cash = self._split_sale()
		# The sale was never submitted: the Tamara money stays on record, unposted and not cancelled.
		tp = frappe.get_doc("Tamara Payment", result["name"])
		self.assertEqual(tp.status, "fully_captured")
		self.assertEqual(tp.erp_posting_state, "Pending")
		self.assertEqual(tp.internal_status, service.PAID_POSTING_PENDING)

	def test_partial_return_on_a_split_sale_refunds_only_tamaras_part(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return

		doc, result, _cash = self._split_sale()
		doc.save()
		doc.submit()
		service.sync_payment(result["name"], source="test")
		note = make_sales_return(doc.name)
		note.insert()
		note.submit()
		_commit_settings(refund_rules=[])
		frappe.set_user("Administrator")
		with patch("tamara.payments.refunds._required_role", return_value=None):
			summary = refunds.request_refund(credit_note=note.name)
		self.assertEqual(summary["refunded_amount"], 400)
		self.assertEqual(summary["remaining_refundable"], 0)
		self.assertRaises(frappe.ValidationError, refunds.request_refund, result["name"], 1, None, None)


class TestPosReturn(TamaraTestCase):
	def paid_till_sale(self, rate=100):
		"""A till sale: the Tamara money in the invoice's own payment row."""
		_commit_settings(enable_split_tender=1)
		doc = self.invoice(submit=False, rate=rate)
		result = self.pay(doc, amount=40)
		service.sync_payment(result["name"], source="test")
		doc.reload()
		doc.is_pos = 1
		cash = frappe.db.get_value("Account", {"company": self.company, "account_type": "Cash", "is_group": 0})
		_cash_mode(self.company, cash)
		doc.append("payments", {"mode_of_payment": MODE, "amount": 40, "account": self.clearing})
		doc.append("payments", {"mode_of_payment": "Tamara Test Cash", "amount": rate - 40, "account": cash})
		doc.save()
		doc.submit()
		return doc, result["name"], cash

	def till_return(self, doc, cash, tamara, in_cash, qty=None):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return

		note = make_sales_return(doc.name)
		if qty:
			note.items[0].qty = qty
		note.is_pos = 1
		note.set("payments", [])
		if tamara:
			note.append("payments", {"mode_of_payment": MODE, "amount": -tamara, "account": self.clearing})
		if in_cash:
			note.append("payments", {"mode_of_payment": "Tamara Test Cash", "amount": -in_cash, "account": cash})
		note.insert()
		return note

	def test_plan_tells_the_till_what_tamara_took(self):
		doc, _name, _cash = self.paid_till_sale()
		self.assertEqual(api.get_return_plan(doc.name)["refundable"], 40)

	def test_cash_cannot_replace_tamaras_part(self):
		doc, _name, cash = self.paid_till_sale()
		note = self.till_return(doc, cash, 0, 100)
		self.assertRaises(frappe.ValidationError, note.submit)

	def test_full_return_refunds_tamaras_part_once(self):
		doc, name, cash = self.paid_till_sale()
		note = self.till_return(doc, cash, 40, 60)
		note.submit()
		first = api.refund_pos_return(note.name)
		self.assertEqual(first["state"], "Succeeded")
		self.assertEqual(flt(frappe.db.get_value("Tamara Payment", name, "refunded_amount")), 40)
		again = api.refund_pos_return(note.name)
		self.assertEqual(again["state"], "Succeeded")
		self.assertEqual(sum(1 for c in self.fake.calls if "simplified-refund" in c[1]), 1)
		self.assertEqual(api.get_return_plan(doc.name)["refundable"], 0)
		self.assertEqual(flt(frappe.db.get_value("Sales Invoice", note.name, "outstanding_amount")), 0)

	def test_cashier_without_a_manager_role_can_refund_their_return(self):
		doc, name, cash = self.paid_till_sale()
		note = self.till_return(doc, cash, 40, 60)
		note.submit()
		email = "tamara.till@example.com"
		if not frappe.db.exists("User", email):
			user = frappe.get_doc({"doctype": "User", "email": email, "first_name": "Till", "send_welcome_email": 0})
			user.flags.no_welcome_mail = True
			user.insert(ignore_permissions=True)
			user.add_roles("Sales User", "Accounts User")
		frappe.db.commit()
		frappe.set_user(email)
		try:
			self.assertEqual(api.refund_pos_return(note.name)["state"], "Succeeded")
			self.assertEqual(frappe.session.user, email)
		finally:
			frappe.set_user("Administrator")

	def test_partial_return_goes_to_tamara_first(self):
		doc, name, cash = self.paid_till_sale(rate=100)
		doc2 = doc
		note = self.till_return(doc2, cash, 40, 0)
		note.items[0].qty = -0.4
		note.save()
		note.submit()
		self.assertEqual(flt(note.grand_total), -40)
		api.refund_pos_return(note.name)
		self.assertEqual(flt(frappe.db.get_value("Tamara Payment", name, "refunded_amount")), 40)

	def test_with_approval_on_it_waits(self):
		doc, name, cash = self.paid_till_sale()
		_commit_settings(require_refund_approval=1)
		note = self.till_return(doc, cash, 40, 60)
		note.submit()
		self.assertEqual(api.refund_pos_return(note.name)["state"], "Pending Approval")
		self.assertFalse(any("simplified-refund" in c[1] for c in self.fake.calls))

	def test_return_without_payment_rows_refunds_up_to_tamaras_part(self):
		"""A field rep's return is a plain credit note: Tamara's part goes back, posted as a refund entry."""
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return

		doc = self.invoice()
		name = self.pay(doc)["name"]
		service.sync_payment(name, source="test")
		note = make_sales_return(doc.name)
		note.items[0].qty = -0.25
		note.insert()
		note.submit()
		first = api.refund_pos_return(note.name)
		self.assertEqual(first["state"], "Succeeded")
		self.assertEqual(flt(first["amount"]), abs(flt(note.rounded_total) or flt(note.grand_total)))
		api.refund_pos_return(note.name)
		self.assertEqual(sum(1 for c in self.fake.calls if "simplified-refund" in c[1]), 1)
		self.assertEqual(flt(frappe.db.get_value("Sales Invoice", note.name, "outstanding_amount")), 0)

	def test_non_return_or_no_row_sends_nothing(self):
		doc, _name, _cash = self.paid_till_sale()
		self.assertRaises(frappe.ValidationError, api.refund_pos_return, doc.name)


class TestPostingRecovery(TamaraTestCase):
	def test_paid_but_posting_failed_then_retried_once(self):
		doc = self.invoice()
		result = self.pay(doc)
		with patch("tamara.payments.accounting.create_receipt", side_effect=RuntimeError("ledger down")):
			tp = service.sync_payment(result["name"], source="test")
		self.assertEqual(tp.status, "fully_captured")
		self.assertEqual(tp.erp_posting_state, "Failed")
		self.assertEqual(tp.internal_status, service.PAID_POSTING_PENDING)
		self.assertEqual(service.summarize(tp)["outcome"], "paid")
		self.assertTrue(tp.next_posting_retry)
		self.assertFalse(frappe.db.exists("Payment Entry", {"reference_no": tp.order_id}))
		# A restart changes nothing: the state is on the record, and the retry finds it.
		frappe.db.commit()
		frappe.db.set_value("Tamara Payment", tp.name, "next_posting_retry", "2020-01-01 00:00:00", update_modified=False)
		frappe.db.commit()
		tasks.poll_pending()
		tp.reload()
		self.assertEqual(tp.erp_posting_state, "Posted")
		self.assertEqual(tp.internal_status, "Paid")
		self.assertEqual(frappe.db.count("Payment Entry", {"reference_no": tp.order_id, "docstatus": 1}), 1)

	def test_automatic_retries_stop_at_the_limit(self):
		_commit_settings(max_attempts=2)
		doc = self.invoice()
		result = self.pay(doc)
		with patch("tamara.payments.accounting.create_receipt", side_effect=RuntimeError("ledger down")):
			service.sync_payment(result["name"], source="test")
			tp = service.sync_payment(result["name"], source="test")
		self.assertEqual(tp.posting_attempts, 2)
		self.assertFalse(tp.next_posting_retry)
		tp = service.retry_posting(tp.name)
		self.assertEqual(tp.erp_posting_state, "Posted")


class TestRefundApprovals(TamaraTestCase):
	def setUp(self):
		super().setUp()
		for email, roles in (
			("tamara.cashier@example.com", ["Sales User", "Accounts User"]),
			("tamara.manager@example.com", ["Accounts Manager", "Accounts User"]),
			("tamara.cfo@example.com", ["System Manager", "Accounts Manager"]),
		):
			if not frappe.db.exists("User", email):
				user = frappe.get_doc({"doctype": "User", "email": email, "first_name": email.split("@")[0], "send_welcome_email": 0})
				user.flags.no_welcome_mail = True
				user.insert(ignore_permissions=True)
				user.add_roles(*roles)
		frappe.db.commit()
		_commit_settings(
			require_refund_approval=1,
			refund_rules=[
				{
					"company": self.company,
					"requester_role": "Accounts User",
					"auto_approve_up_to": 20,
					"approver_role": "Accounts Manager",
					"approver_limit": 50,
					"escalation_role": "System Manager",
				}
			]
		)

	def tearDown(self):
		frappe.set_user("Administrator")
		super().tearDown()

	def captured(self):
		frappe.set_user("Administrator")
		doc = self.invoice()
		result = self.pay(doc)
		return service.sync_payment(result["name"], source="test")

	def request(self, user, tp, amount):
		frappe.set_user(user)
		try:
			return refunds.request_refund(tp.name, amount)
		finally:
			frappe.set_user("Administrator")

	def test_small_refund_goes_out_at_once(self):
		tp = self.captured()
		summary = self.request("tamara.cashier@example.com", tp, 15)
		self.assertEqual(summary["refunded_amount"], 15)
		state = frappe.db.get_value("Tamara Refund Request", {"tamara_payment": tp.name}, "state")
		self.assertEqual(state, "Succeeded")

	def test_large_refund_waits_and_nothing_reaches_tamara(self):
		tp = self.captured()
		summary = self.request("tamara.cashier@example.com", tp, 40)
		self.assertEqual(summary["state"], "Pending Approval")
		self.assertFalse(any("simplified-refund" in c[1] for c in self.fake.calls))

	def test_no_self_approval_and_right_role_only(self):
		tp = self.captured()
		name = self.request("tamara.manager@example.com", tp, 40)["request"]
		frappe.set_user("tamara.manager@example.com")
		self.assertRaises(frappe.PermissionError, refunds.approve, name)
		frappe.set_user("tamara.cashier@example.com")
		self.assertRaises(frappe.PermissionError, refunds.approve, name)
		frappe.set_user("tamara.cfo@example.com")
		summary = refunds.approve(name, "checked")
		self.assertEqual(summary["refunded_amount"], 40)
		frappe.set_user("Administrator")
		row = frappe.get_doc("Tamara Refund Request", name)
		self.assertEqual(row.state, "Succeeded")
		self.assertEqual(row.decided_by, "tamara.cfo@example.com")

	def test_above_the_limit_escalates(self):
		tp = self.captured()
		name = self.request("tamara.cashier@example.com", tp, 80)["request"]
		frappe.set_user("tamara.manager@example.com")
		self.assertRaises(frappe.PermissionError, refunds.approve, name)
		frappe.set_user("tamara.cfo@example.com")
		self.assertEqual(refunds.approve(name)["refunded_amount"], 80)

	def test_nobody_edits_a_request_or_payment_by_hand(self):
		tp = self.captured()
		name = self.request("tamara.cashier@example.com", tp, 40)["request"]
		frappe.set_user("tamara.cfo@example.com")
		self.assertRaises(frappe.PermissionError, _set_by_hand, "Tamara Refund Request", name)
		self.assertRaises(frappe.PermissionError, _set_by_hand, "Tamara Payment", tp.name)
		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value("Tamara Refund Request", name, "state"), "Pending Approval")

	def test_requester_may_withdraw_but_not_approve(self):
		tp = self.captured()
		name = self.request("tamara.manager@example.com", tp, 40)["request"]
		frappe.set_user("tamara.manager@example.com")
		self.assertRaises(frappe.PermissionError, refunds.approve, name)
		self.assertEqual(refunds.reject(name, "my mistake")["state"], "Rejected")
		self.assertFalse(any("simplified-refund" in c[1] for c in self.fake.calls))

	def test_administrator_may_approve_its_own_request(self):
		tp = self.captured()
		name = self.request("Administrator", tp, 40)["request"]
		frappe.set_user("Administrator")
		self.assertEqual(refunds.approve(name, "checked")["refunded_amount"], 40)
		self.assertEqual(frappe.db.get_value("Tamara Refund Request", name, "decided_by"), "Administrator")

	def test_with_the_setting_off_a_large_refund_goes_at_once(self):
		_commit_settings(require_refund_approval=0)
		tp = self.captured()
		summary = self.request("tamara.cashier@example.com", tp, 80)
		self.assertEqual(summary["refunded_amount"], 80)
		self.assertEqual(frappe.db.get_value("Tamara Refund Request", {"tamara_payment": tp.name}, "state"), "Succeeded")

	def test_with_the_setting_off_the_role_is_still_checked(self):
		_commit_settings(require_refund_approval=0)
		tp = self.captured()
		frappe.set_user("Guest")
		self.assertRaises(frappe.PermissionError, refunds.request_refund, tp.name, 5)

	def test_reject(self):
		tp = self.captured()
		name = self.request("tamara.cashier@example.com", tp, 40)["request"]
		frappe.set_user("tamara.manager@example.com")
		self.assertEqual(refunds.reject(name, "no")["state"], "Rejected")
		self.assertRaises(frappe.ValidationError, refunds.approve, name)

	def test_requests_waiting_count_against_what_is_left(self):
		tp = self.captured()
		self.request("tamara.cashier@example.com", tp, 40)
		self.request("tamara.cashier@example.com", tp, 40)
		frappe.set_user("tamara.cashier@example.com")
		self.assertRaises(frappe.ValidationError, refunds.request_refund, tp.name, 40)

	def test_unknown_role_cannot_ask(self):
		tp = self.captured()
		frappe.set_user("tamara.manager@example.com")
		_commit_rules = frappe.get_doc("Tamara Settings").refund_rules[0]
		self.assertEqual(_commit_rules.requester_role, "Accounts User")
		frappe.set_user("Guest")
		self.assertRaises(frappe.PermissionError, refunds.request_refund, tp.name, 5)

	def test_unknown_answer_shows_on_the_request(self):
		tp = self.captured()
		self.fake.fail_next["/simplified-refund/" + tp.order_id] = "timeout"
		frappe.set_user("tamara.cashier@example.com")
		self.assertRaises(frappe.ValidationError, refunds.request_refund, tp.name, 15)
		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value("Tamara Refund Request", {"tamara_payment": tp.name}, "state"), "Unknown")


class TestEvents(TamaraTestCase):
	def receive(self, order_id, event="order_captured", **extra):
		data = {"order_id": order_id, "order_reference_id": "R", "event_type": event, "data": [], **extra}
		raw = json.dumps(data).encode()
		answers = []

		def respond(code, text):
			answers.append(code)
			return text

		settings = frappe.get_cached_doc("Tamara Settings")
		import jwt

		token = jwt.encode({}, "a-notification-token-long-enough-for-hs256", algorithm="HS256")
		with patch("frappe.enqueue") as enqueue:
			result = events.receive(data, raw, token, settings, respond)
		return result, answers, enqueue

	def event_of(self, order_id):
		return frappe.get_doc("Tamara Event", {"order_id": order_id})

	def test_processed_once_and_repeat_is_ignored(self):
		doc = self.invoice()
		result = self.pay(doc)
		self.assertEqual(self.receive(result["order_id"])[0], "ok")
		event = self.event_of(result["order_id"])
		events.process_event(event.name, "Test")
		self.assertEqual(frappe.db.get_value("Tamara Event", event.name, "processing_status"), "Processed")
		self.assertEqual(frappe.db.count("Tamara Event Attempt", {"event": event.name}), 1)
		_, _, enqueue = self.receive(result["order_id"])
		enqueue.assert_not_called()
		self.assertEqual(frappe.db.count("Tamara Event", {"order_id": result["order_id"]}), 1)
		self.assertEqual(frappe.db.count("Payment Entry", {"reference_no": result["order_id"], "docstatus": 1}), 1)

	def test_out_of_order_event_cannot_undo_a_capture(self):
		doc = self.invoice()
		result = self.pay(doc)
		tp = service.sync_payment(result["name"], source="test")
		self.receive(result["order_id"], event="order_approved")
		event = self.event_of(result["order_id"])
		events.process_event(event.name)
		tp.reload()
		self.assertEqual(tp.status, "fully_captured")

	def test_event_before_the_order_is_committed(self):
		_, answers, _ = self.receive("not-saved-yet")
		self.assertEqual(answers, [404])
		event = self.event_of("not-saved-yet")
		self.assertEqual(event.processing_status, "Unknown Order")
		self.assertTrue(event.next_retry)

	def test_failure_backs_off_then_dead_then_manual_retry(self):
		_commit_settings(max_attempts=2)
		doc = self.invoice()
		result = self.pay(doc)
		self.receive(result["order_id"])
		event = self.event_of(result["order_id"])
		self.fake.fail_next["/orders/" + result["order_id"]] = 404
		events.process_event(event.name)
		self.assertEqual(frappe.db.get_value("Tamara Event", event.name, "processing_status"), "Failed")
		self.assertTrue(frappe.db.get_value("Tamara Event", event.name, "next_retry"))
		self.fake.fail_next["/orders/" + result["order_id"]] = 404
		events.process_event(event.name)
		self.assertEqual(frappe.db.get_value("Tamara Event", event.name, "processing_status"), "Dead")
		outcome = api.retry_event(event.name)
		self.assertEqual(outcome.processing_status, "Processed")
		self.assertEqual(frappe.db.count("Tamara Event Attempt", {"event": event.name}), 3)

	def test_receipts_cannot_be_changed_or_deleted(self):
		self.receive("locked-order")
		event = self.event_of("locked-order")
		event.event_type = "tampered"
		self.assertRaises(frappe.ValidationError, event.save)
		frappe.db.rollback()
		self.receive("locked-order-2")
		self.assertRaises(frappe.ValidationError, frappe.delete_doc, "Tamara Event", self.event_of("locked-order-2").name)

	def test_personal_details_and_tokens_are_not_kept(self):
		self.receive("private-order", phone_number="0501234567", tamaraToken="secret-value", consumer={"email": "a@b.co"})
		payload_text = self.event_of("private-order").payload
		for secret in ("0501234567", "secret-value", "a@b.co"):
			self.assertNotIn(secret, payload_text)


class TestSettlement(TamaraTestCase):
	FORMAT = "Mock Format"

	def setUp(self):
		super().setUp()
		if not frappe.db.exists("Tamara Settlement Format", self.FORMAT):
			frappe.get_doc(
				{
					"doctype": "Tamara Settlement Format",
					"format_name": self.FORMAT,
					"col_order_id": "Order",
					"col_order_reference_id": "Reference",
					"col_refund_id": "Refund",
					"col_transaction_type": "Kind",
					"col_gross_amount": "Gross",
					"col_fee": "Fee",
					"col_fee_vat": "Fee VAT",
					"col_net_amount": "Net",
					"col_transaction_date": "Date",
				}
			).insert()
		self.bank_gl = self._account("Tamara Settlement Bank")
		self.fees_gl = self._expense("Tamara Fees")
		self.vat_gl = self._expense("Tamara Fee VAT")
		bank = frappe.db.exists("Bank", "Tamara Test Bank") or frappe.get_doc({"doctype": "Bank", "bank_name": "Tamara Test Bank"}).insert().name
		self.bank_account = frappe.db.get_value("Bank Account", {"account": self.bank_gl}) or frappe.get_doc(
			{
				"doctype": "Bank Account",
				"account_name": "Tamara Settlement",
				"bank": bank,
				"is_company_account": 1,
				"company": self.company,
				"account": self.bank_gl,
			}
		).insert().name
		frappe.db.commit()
		_commit_settings(
			merchant_accounts=[
				{
					"company": self.company,
					"environment": "Sandbox",
					"api_token": "test-token",
					"notification_token": "a-notification-token-long-enough-for-hs256",
					"tamara_clearing_account": self.clearing,
					"tamara_fees_account": self.fees_gl,
					"fees_vat_account": self.vat_gl,
					"settlement_bank_account": self.bank_gl,
				}
			]
		)

	def tearDown(self):
		_commit_settings(merchant_accounts=[])
		frappe.db.commit()
		super().tearDown()

	@classmethod
	def _expense(cls, name):
		existing = frappe.db.get_value("Account", {"account_name": name, "company": cls.company})
		if existing:
			return existing
		parent = frappe.db.get_value("Account", {"company": cls.company, "root_type": "Expense", "is_group": 1, "parent_account": ["is", "set"]})
		return frappe.get_doc(
			{"doctype": "Account", "account_name": name, "company": cls.company, "parent_account": parent, "root_type": "Expense", "account_currency": "SAR"}
		).insert().name

	def paid_order(self, rate):
		doc = self.invoice(rate=rate)
		result = self.pay(doc)
		return service.sync_payment(result["name"], source="test")

	def report(self, rows):
		output = io.StringIO()
		writer = csv.writer(output)
		writer.writerow(["MOCK SAMPLE - invented for tests"])
		writer.writerow(["Order", "Reference", "Capture", "Refund", "Kind", "Gross", "Fee", "Fee VAT", "Net", "Date"])
		writer.writerows(rows)
		return output.getvalue()

	def batch(self, text, reference="STMT"):
		file_doc = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": f"{frappe.generate_hash(length=8)}.csv",
				"content": text,
				"is_private": 1,
			}
		).insert()
		doc = frappe.get_doc(
			{
				"doctype": "Tamara Settlement Batch",
				"company": self.company,
				"statement_reference": f"{reference}-{frappe.generate_hash(length=6)}",
				"source_file": file_doc.file_url,
				"currency": "SAR",
			}
		).insert()
		return doc, file_doc.file_url

	def imported(self, rows):
		doc, url = self.batch(self.report(rows))
		settlement.import_report(doc.name, self.FORMAT, url)
		doc.reload()
		return doc, url

	def bank_credit(self, amount):
		# Earlier runs left credits behind on this throw-away site.
		for name in frappe.get_all("Bank Transaction", filters={"deposit": amount, "docstatus": 1}, pluck="name"):
			frappe.db.set_value("Bank Transaction", name, "docstatus", 2)
		frappe.get_doc(
			{
				"doctype": "Bank Transaction",
				"date": nowdate(),
				"bank_account": self.bank_account,
				"company": self.company,
				"deposit": amount,
				"currency": "SAR",
				"description": "Tamara transfer",
			}
		).insert().submit()

	def test_1000_less_20_and_3_is_977_and_clears_to_zero(self):
		tp1, tp2 = self.paid_order(600), self.paid_order(400)
		before = self._balance(self.clearing)
		self.bank_credit(977)
		doc, _url = self.imported(
			[
				[tp1.order_id, "", "", "", "Sale", "600.00", "12.00", "1.80", "586.20", nowdate()],
				[tp2.order_id, "", "", "", "Sale", "400.00", "8.00", "1.20", "390.80", nowdate()],
			]
		)
		self.assertEqual(doc.status, "Reconciled")
		self.assertEqual(flt(doc.net_payable), 977)
		self.assertEqual(flt(doc.difference), 0)
		preview = settlement.preview_entries(doc.name)
		self.assertEqual(sum(r["debit"] for r in preview), 1000)
		self.assertEqual(sum(r["credit"] for r in preview), 1000)
		journal = settlement.post_settlement(doc.name)
		self.assertEqual(self._balance(self.clearing), before - 1000)
		self.assertEqual(self._balance(self.bank_gl) >= 977, True)
		self.assertEqual(settlement.post_settlement(doc.name), journal)  # never twice
		settlement.close_batch(doc.name)
		reversal = settlement.reverse_settlement(doc.name)
		self.assertTrue(reversal)
		self.assertEqual(self._balance(self.clearing), before)
		self.assertEqual(frappe.db.get_value("Journal Entry", journal, "docstatus"), 1)

	def _balance(self, account):
		row = frappe.db.sql("select coalesce(sum(debit-credit),0) from `tabGL Entry` where account=%s and is_cancelled=0", account)
		return flt(row[0][0], 2)

	def test_duplicate_report_is_refused(self):
		tp = self.paid_order(100)
		rows = [[tp.order_id, "", "", "", "Sale", "100.00", "2.00", "0.30", "97.70", nowdate()]]
		first, url = self.imported(rows)
		second, _ = self.batch(self.report(rows))
		self.assertRaises(frappe.ValidationError, settlement.import_report, second.name, self.FORMAT, url)
		self.assertTrue(first.lines)

	def test_xlsx_report_reads_like_the_csv_one(self):
		from frappe.utils.xlsxutils import make_xlsx

		tp = self.paid_order(100)
		rows = [
			["MOCK SAMPLE - invented for tests"],
			["Order", "Reference", "Capture", "Refund", "Kind", "Gross", "Fee", "Fee VAT", "Net", "Date"],
			[tp.order_id, "", "", "", "Sale", 100, 2, 0.3, 97.7, nowdate()],
		]
		content = make_xlsx(rows, "Report").getvalue()
		file_doc = frappe.get_doc(
			{"doctype": "File", "file_name": f"{frappe.generate_hash(length=8)}.xlsx", "content": content, "is_private": 1}
		).insert()
		doc = frappe.get_doc(
			{
				"doctype": "Tamara Settlement Batch",
				"company": self.company,
				"statement_reference": f"XLSX-{frappe.generate_hash(length=6)}",
				"source_file": file_doc.file_url,
				"currency": "SAR",
			}
		).insert()
		settlement.import_report(doc.name, self.FORMAT, file_doc.file_url)
		doc.reload()
		self.assertEqual(flt(doc.gross_sales), 100)
		self.assertEqual(flt(doc.net_payable), 97.7)
		self.assertEqual(doc.lines[0].match_status, "Matched")
		self.assertEqual(doc.lines[0].source_row, 3)

	def test_missing_column_is_refused_with_the_reason(self):
		text = "Order,Amount\nabc,5\n"
		doc, url = self.batch(text)
		with self.assertRaises(frappe.ValidationError) as caught:
			settlement.import_report(doc.name, self.FORMAT, url)
		self.assertIn("Gross", str(caught.exception))

	def test_bad_number_names_the_row(self):
		tp = self.paid_order(100)
		doc, url = self.batch(self.report([[tp.order_id, "", "", "", "Sale", "lots", "", "", "", ""]]))
		with self.assertRaises(frappe.ValidationError) as caught:
			settlement.import_report(doc.name, self.FORMAT, url)
		self.assertIn("Row 3", str(caught.exception))

	def test_differences_stay_for_a_person(self):
		tp_wrong, tp_fees = self.paid_order(100), self.paid_order(200)
		doc, _ = self.imported(
			[
				[tp_wrong.order_id, "", "", "", "Sale", "90.00", "0", "0", "90.00", ""],
				[f"no-such-{frappe.generate_hash(length=8)}", "", "", "", "Sale", "50.00", "0", "0", "50.00", ""],
				[tp_fees.order_id, "", "", "", "Sale", "200.00", "4.00", "0.60", "150.00", ""],
			]
		)
		self.assertEqual(doc.status, "Needs Review")
		reasons = [line.difference_reason for line in doc.lines]
		self.assertIn("Wrong amount", reasons[0])
		self.assertEqual(reasons[1], "Unknown reference")
		self.assertIn("Fees variance", reasons[2])
		self.assertRaises(frappe.ValidationError, settlement.post_settlement, doc.name)
		self.assertRaises(frappe.ValidationError, settlement.accept_line, doc.name, doc.lines[0].name, "")

	def test_no_bank_credit_means_no_posting(self):
		tp = self.paid_order(100)
		doc, _ = self.imported([[tp.order_id, "", "", "", "Sale", "100.00", "1.50", "0.22", "98.28", nowdate()]])
		self.assertEqual(doc.status, "Needs Review")
		self.assertEqual(flt(doc.difference), 98.28)

	def test_unexpected_refund_and_a_known_one(self):
		tp = self.paid_order(100)
		service.refund_payment(tp.name, 30)
		doc, _ = self.imported(
			[
				[tp.order_id, "", "", "", "Refund", "30.00", "0", "0", "-30.00", ""],
				[tp.order_id, "", "", "", "Refund", "11.00", "0", "0", "-11.00", ""],
			]
		)
		self.assertEqual(doc.lines[0].match_status, "Matched")
		self.assertIn("Unexpected refund", doc.lines[1].difference_reason)

	def test_same_row_in_two_reports(self):
		tp = self.paid_order(100)
		row = [tp.order_id, "", "", "", "Sale", "100.00", "2.00", "0.30", "97.70", nowdate()]
		self.imported([row])
		doc, _ = self.imported([row, [f"x-{frappe.generate_hash(length=8)}", "", "", "", "Sale", "1.00", "0", "0", "1.00", ""]])
		self.assertIn("Duplicate", doc.lines[0].difference_reason)

	def test_account_of_another_company_is_refused(self):
		other = frappe.get_doc(
			{"doctype": "Company", "company_name": "Tamara Other", "abbr": "TMO", "default_currency": "SAR", "country": "Saudi Arabia"}
		)
		if not frappe.db.exists("Company", "Tamara Other"):
			other.insert()
		foreign = frappe.db.get_value("Account", {"company": "Tamara Other", "is_group": 0})
		settings = frappe.get_doc("Tamara Settings")
		settings.merchant_accounts[0].tamara_fees_account = foreign
		self.assertRaises(frappe.ValidationError, settings.save)

	def test_review_views_run(self):
		self.paid_order(100)
		from tamara.tamara.report.tamara_settlement_review.tamara_settlement_review import VIEWS, execute

		for view in VIEWS:
			columns, rows = execute({"view": view})
			self.assertTrue(columns, view)


class TestOnlineAdditions(TamaraTestCase):
	def test_eligible_and_not(self):
		self.assertEqual(online.check_eligibility(100, "SAR", PHONE)["status"], "eligible")
		body = next(c[2] for c in self.fake.calls if "eligibility" in c[1])
		self.assertEqual(body["order"], {"amount": 100.0, "currency": "SAR"})
		self.assertEqual(body["customer"]["phone_number"], "501234567")
		self.fake.eligible = False
		self.assertFalse(online.check_eligibility(100, "SAR", PHONE)["available"])

	def test_slow_answer_keeps_tamara_offered_and_uses_the_short_timeout(self):
		seen = {}
		original = self.fake.request

		def spy(method, url, **kwargs):
			seen["timeout"] = kwargs.get("timeout")
			return original(method, url, **kwargs)

		with patch("tamara.payments.client.requests.request", spy):
			self.fake.fail_next["/pre-checkout/v1/eligibility"] = "timeout"
			result = online.check_eligibility(100, "SAR", PHONE)
		self.assertEqual(result, {"available": True, "status": "unknown"})
		self.assertEqual(seen["timeout"], 0.2)

	def test_risk_details_are_only_what_erpnext_knows(self):
		doc = self.online_invoice()
		self.pay(doc, "Online")
		risk = next(iter(self.fake.orders.values()))["request_body"]["risk_assessment"]
		self.assertRegex(risk["account_creation_date"], r"^\d{2}-\d{2}-\d{4}$")
		self.assertIsInstance(risk["total_order_count"], int)
		self.assertNotIn("risk_score", risk)

	def test_other_lines_of_business_need_merchant_data(self):
		_commit_settings(risk_category="Telecom")
		doc = self.online_invoice()
		with self.assertRaises(frappe.ValidationError) as caught:
			service.start_session(doc.doctype, doc.name, "Online", phone=PHONE)
		self.assertIn("Requires Merchant Data", str(caught.exception))

	def test_changed_cart_amount_is_a_new_session(self):
		_commit_settings(enable_split_tender=1)
		doc = self.invoice(rate=500)
		first = service.start_session(doc.doctype, doc.name, phone=PHONE, amount=200)
		second = service.start_session(doc.doctype, doc.name, phone=PHONE, amount=300)
		self.assertNotEqual(first["order_id"], second["order_id"])
		self.assertEqual(frappe.db.get_value("Tamara Payment", first["name"], "status"), "canceled")


class TestGoLive(TamaraTestCase):
	def test_production_needs_the_flag(self):
		settings = frappe.get_doc("Tamara Settings")
		settings.environment = "Production"
		self.assertRaises(frappe.ValidationError, settings.save)

	def test_client_refuses_production_without_the_flag(self):
		from tamara.payments.client import TamaraClient

		frappe.db.set_single_value("Tamara Settings", "environment", "Production")
		frappe.clear_document_cache("Tamara Settings", "Tamara Settings")
		try:
			self.assertRaises(frappe.ValidationError, TamaraClient)
		finally:
			frappe.db.set_single_value("Tamara Settings", "environment", "Sandbox")
			frappe.clear_document_cache("Tamara Settings", "Tamara Settings")
		self.assertTrue(payload)


class TestZatcaCoexistence(TamaraTestCase):
	"""With ksa_compliance installed, without any ZATCA certificates. Live ZATCA reporting needs its own
	onboarding: see TAMARA_GO_LIVE_BLOCKERS.md."""

	def test_tamara_leaves_tax_and_totals_alone(self):
		if "ksa_compliance" not in frappe.get_installed_apps():
			self.skipTest("ksa_compliance is not installed on this site")
		doc = self.invoice(submit=False)
		vat = self._tax_account()
		self._enable_zatca_phase_1()
		doc.append("taxes", {"charge_type": "On Net Total", "account_head": vat, "description": "VAT 15%", "rate": 15})
		doc.save()
		doc.submit()
		self.assertEqual(flt(doc.grand_total), 115)
		result = self.pay(doc)
		tp = service.sync_payment(result["name"], source="test")
		self.assertEqual(flt(tp.captured_amount), 115)
		doc.reload()
		self.assertEqual(flt(doc.total_taxes_and_charges), 15)
		self.assertEqual(flt(doc.grand_total), 115)
		self.assertEqual(flt(doc.outstanding_amount), 0)
		tax_gl = frappe.get_all(
			"GL Entry", filters={"voucher_no": doc.name, "account": vat, "is_cancelled": 0}, pluck="credit"
		)
		self.assertEqual(flt(sum(tax_gl)), 15)
		# The Payment Entry adds no tax of its own.
		self.assertFalse(frappe.db.get_value("Payment Entry", tp.payment_entry, "total_taxes_and_charges"))
		# A submitted invoice is not re-touched by a later sync.
		modified = frappe.db.get_value("Sales Invoice", doc.name, "modified")
		service.sync_payment(result["name"], source="test")
		self.assertEqual(frappe.db.get_value("Sales Invoice", doc.name, "modified"), modified)
		# The Phase 1 QR still reads the invoice's own VAT: total and tax are in its TLV fields.
		from ksa_compliance.jinja import _get_qr_inputs

		inputs = [str(value) for value in _get_qr_inputs(doc.name)]
		self.assertTrue(any(value.startswith("115") for value in inputs), inputs)
		self.assertTrue(any(value.startswith("15") and value != "115" for value in inputs), inputs)

	def _tax_account(self):
		existing = frappe.db.get_value("Account", {"account_name": "Tamara Test VAT", "company": self.company})
		if existing:
			return existing
		parent = frappe.db.get_value(
			"Account", {"company": self.company, "root_type": "Liability", "is_group": 1, "parent_account": ["is", "set"]}
		)
		return frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": "Tamara Test VAT",
				"company": self.company,
				"parent_account": parent,
				"account_type": "Tax",
				"tax_rate": 15,
				"account_currency": "SAR",
			}
		).insert().name

	def tearDown(self):
		# Left active, ksa_compliance refuses every other test's invoice without tax.
		if frappe.db.exists("DocType", "ZATCA Phase 1 Business Settings"):
			frappe.db.set_value("ZATCA Phase 1 Business Settings", {"company": self.company}, "status", "Disabled")
			frappe.db.commit()
		super().tearDown()

	def _enable_zatca_phase_1(self):
		if frappe.db.exists("ZATCA Phase 1 Business Settings", self.company):
			frappe.db.set_value("ZATCA Phase 1 Business Settings", self.company, "status", "Active")
			return
		address = frappe.db.get_value("Dynamic Link", {"link_doctype": "Company", "link_name": self.company, "parenttype": "Address"}, "parent")
		if not address:
			address = frappe.get_doc(
				{
					"doctype": "Address",
					"address_title": self.company,
					"address_type": "Billing",
					"address_line1": "King Fahd Road",
					"city": "Riyadh",
					"country": "Saudi Arabia",
					"is_primary_address": 1,
					"links": [{"link_doctype": "Company", "link_name": self.company}],
				}
			).insert().name
		frappe.get_doc(
			{
				"doctype": "ZATCA Phase 1 Business Settings",
				"company": self.company,
				"vat_registration_number": "300000000000003",
				"type_of_transaction": "Simplified Tax Invoice",
				"address": address,
				"status": "Active",
			}
		).insert()
