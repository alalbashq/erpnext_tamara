"""The payment lifecycle end to end against `fake_tamara.FakeTamara`. Needs a throw-away site with
ERPNext and a SAR company: see tests/README.md. Never run on a live site."""

import unittest
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import flt, nowdate

from tamara.payments import api, service, tasks, utils, validations, webhook
from tamara.tests.fake_tamara import FakeTamara

MODE = "Tamara Test"
PHONE = "0501234567"


class TamaraTestCase(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.company = frappe.db.get_single_value("Global Defaults", "default_company") or frappe.get_all("Company", pluck="name")[0]
		cls.abbr = frappe.db.get_value("Company", cls.company, "abbr")
		cls.clearing = cls._account("Tamara Clearing")
		if not frappe.db.exists("Mode of Payment", MODE):
			mop = frappe.get_doc(
				{
					"doctype": "Mode of Payment",
					"mode_of_payment": MODE,
					"type": "Bank",
					"accounts": [{"company": cls.company, "default_account": cls.clearing}],
				}
			)
			mop.flags.ignore_mandatory = True  # other apps may add required fields (ksa_compliance)
			mop.insert()
		if not frappe.db.exists("Customer", "Tamara Buyer"):
			frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": "Tamara Buyer",
					"customer_type": "Individual",
					"customer_group": frappe.get_all("Customer Group", filters={"is_group": 0}, pluck="name")[0],
					"territory": frappe.get_all("Territory", pluck="name")[0],
					"mobile_no": PHONE,
				}
			).insert(ignore_mandatory=True)
		cls.item = cls._item()
		cls.warehouse = cls._warehouse()
		frappe.db.commit()  # each test rolls back

	@classmethod
	def _item(cls):
		"""A service item in a UOM that allows fractions: partial returns sell back part of a unit."""
		if not frappe.db.exists("UOM", "Tamara Unit"):
			frappe.get_doc({"doctype": "UOM", "uom_name": "Tamara Unit", "must_be_whole_number": 0}).insert()
		for code in ("TAMARA-ITEM", "TAMARA-ITEM-FRACTION"):
			if not frappe.db.exists("Item", code):
				frappe.get_doc(
					{
						"doctype": "Item",
						"item_code": code,
						"item_name": "Tamara Item",
						"item_group": frappe.get_all("Item Group", filters={"is_group": 0}, pluck="name")[0],
						"stock_uom": "Tamara Unit",
						"is_stock_item": 0,
					}
				).insert()
			uom = frappe.db.get_value("Item", code, "stock_uom")
			if not frappe.db.get_value("UOM", uom, "must_be_whole_number"):
				return code

	@classmethod
	def _warehouse(cls):
		"""A plain selling warehouse of the company: the site's default may be one sales are refused from
		(a sample retention or transit warehouse)."""
		retention = {
			frappe.db.get_value(doctype, name, "sample_retention_warehouse")
			for doctype, name in (("Company", cls.company), ("Stock Settings", "Stock Settings"))
			if frappe.get_meta(doctype).has_field("sample_retention_warehouse")
		}
		for row in frappe.get_all(
			"Warehouse",
			filters={"company": cls.company, "is_group": 0, "disabled": 0},
			fields=["name", "warehouse_type"],
			order_by="creation asc",
		):
			if row.name not in retention and row.warehouse_type != "Transit":
				return row.name
		return frappe.get_doc(
			{
				"doctype": "Warehouse",
				"warehouse_name": "Tamara Test Store",
				"company": cls.company,
				"parent_warehouse": frappe.db.get_value("Warehouse", {"company": cls.company, "is_group": 1}),
			}
		).insert().name

	@classmethod
	def _account(cls, name):
		existing = frappe.db.get_value("Account", {"account_name": name, "company": cls.company})
		if existing:
			return existing
		parent = frappe.db.get_value(
			"Account", {"company": cls.company, "account_type": "Bank", "is_group": 1}
		) or frappe.db.get_value("Account", {"company": cls.company, "root_type": "Asset", "is_group": 1, "parent_account": ["is", "set"]})
		return frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": name,
				"company": cls.company,
				"parent_account": parent,
				"account_type": "Bank",
				"account_currency": "SAR",
			}
		).insert().name

	def setUp(self):
		self.fake = FakeTamara()
		self.patcher = patch("tamara.payments.client.requests.request", self.fake.request)
		self.patcher.start()
		self.sleep = patch("tamara.payments.client.time.sleep")
		self.sleep.start()
		settings = frappe.get_doc("Tamara Settings")
		settings.update(
			{
				"enabled": 1,
				"environment": "Sandbox",
				"api_token": "test-token",
				"notification_token": "a-notification-token-long-enough-for-hs256",
				"mode_of_payment": MODE,
				"auto_capture": 1,
				"auto_authorise": 0,
				"create_payment_entry": 1,
				"enable_online": 1,
				"enable_qr": 1,
				"enable_sms": 1,
				"qr_platform": "TEST_POS_QR",
				"default_device_id": "TEST-DEVICE",
				"session_timeout": 15,
				"min_order_amount": 0,
				"max_order_amount": 0,
				"enable_split_tender": 0,
				"require_credit_note": 0,
				"require_refund_approval": 0,
				"go_live_approved": 0,
				"max_attempts": 5,
				"risk_category": "General",
				"refund_rules": [],
			}
		)
		settings.save()
		frappe.clear_document_cache("Tamara Settings", "Tamara Settings")
		frappe.clear_messages()

	def tearDown(self):
		self.patcher.stop()
		self.sleep.stop()
		frappe.db.rollback()

	def invoice(self, submit=True, rate=100):
		doc = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"company": self.company,
				"customer": "Tamara Buyer",
				"currency": "SAR",
				"conversion_rate": 1,
				"posting_date": nowdate(),
				"due_date": nowdate(),
				"debit_to": frappe.db.get_value(
					"Account", {"company": self.company, "account_type": "Receivable", "is_group": 0}
				),
				"disable_rounded_total": 1,
				"items": [
					{
						"item_code": self.item,
						"warehouse": self.warehouse,
						"qty": 1,
						"rate": rate,
						"income_account": frappe.db.get_value(
							"Account", {"company": self.company, "root_type": "Income", "is_group": 0}
						),
						"cost_center": frappe.db.get_value("Company", self.company, "cost_center"),
					}
				],
			}
		)
		doc.insert()
		if submit:
			doc.submit()
		return doc

	def pay(self, doc, channel="In-store SMS", **kwargs):
		"""Start a session and have the customer finish it."""
		result = service.start_session(doc.doctype, doc.name, channel, phone=PHONE, **kwargs)
		self.fake.customer_pays(result["order_id"])
		return result

	def online_invoice(self):
		doc = self.invoice()
		address = frappe.get_doc(
			{
				"doctype": "Address",
				"address_title": f"Tamara {doc.name}",
				"address_type": "Billing",
				"address_line1": "King Fahd Road",
				"city": "Riyadh",
				"country": "Saudi Arabia",
				"links": [{"link_doctype": "Customer", "link_name": "Tamara Buyer"}],
			}
		).insert()
		frappe.db.set_value(
			"Sales Invoice", doc.name, {"customer_address": address.name, "contact_email": "buyer@example.com"}
		)
		doc.reload()
		return doc


class TestInStore(TamaraTestCase):
	def test_sms_is_captured_by_tamara_and_recorded(self):
		doc = self.invoice()
		result = service.start_session(doc.doctype, doc.name, "In-store SMS", phone=PHONE)
		self.assertEqual(result["outcome"], "pending")
		body = next(c[2] for c in self.fake.calls if c[1] == "/checkout/in-store-session")
		self.assertEqual(body["phone_number"], "501234567")
		self.assertEqual(body["order_reference_id"], f"{doc.name}-1")
		self.assertEqual(body["order_number"], doc.name)
		self.assertNotIn("expiry_time", body)

		self.fake.customer_pays(result["order_id"])
		tp = service.sync_payment(result["name"], source="test")
		self.assertEqual(tp.status, "fully_captured")
		self.assertEqual(flt(tp.captured_amount), 100)
		self.assertTrue(tp.payment_entry)
		self.assertEqual(flt(frappe.db.get_value("Sales Invoice", doc.name, "outstanding_amount")), 0)
		pe = frappe.get_doc("Payment Entry", tp.payment_entry)
		self.assertEqual(pe.paid_to, self.clearing)
		self.assertEqual(pe.reference_no, tp.order_id)
		self.assertEqual(frappe.db.get_value("Sales Invoice", doc.name, "custom_tamara_status"), "fully_captured")
		# In-store: Tamara captures. Calling authorise or capture would be an error at Tamara.
		self.assertFalse(any(c[1].endswith("/authorise") or c[1] == "/payments/capture" for c in self.fake.calls))

	def test_qr_sends_device_and_platform_and_shows_the_link(self):
		doc = self.invoice()
		result = service.start_session(doc.doctype, doc.name, "In-store QR", device_id="TILL-7")
		self.assertTrue(result["qr_code"].startswith("data:image/png"))
		body = next(c[2] for c in self.fake.calls if c[1] == "/checkout/in-store")
		self.assertEqual(body["platform"], "TEST_POS_QR")
		self.assertEqual(body["amount"]["amount"], 100)
		self.assertEqual(self.fake.headers.get("X-Device-Id") and frappe.db.get_value("Tamara Payment", result["name"], "device_id"), "TILL-7")

	def test_qr_needs_the_approved_platform(self):
		frappe.db.set_single_value("Tamara Settings", "qr_platform", "")
		frappe.clear_document_cache("Tamara Settings", "Tamara Settings")
		doc = self.invoice()
		self.assertRaises(frappe.ValidationError, service.start_session, doc.doctype, doc.name, "In-store QR")
		self.assertEqual(self.fake.calls, [])

	def test_sync_is_idempotent(self):
		doc = self.invoice()
		result = self.pay(doc)
		first = service.sync_payment(result["name"], source="test")
		second = service.sync_payment(result["name"], source="test")
		self.assertEqual(first.payment_entry, second.payment_entry)
		self.assertEqual(frappe.db.count("Payment Entry", {"reference_no": first.order_id, "docstatus": 1}), 1)

	def test_declined(self):
		doc = self.invoice()
		result = service.start_session(doc.doctype, doc.name, phone=PHONE)
		self.fake.customer_declines(result["order_id"])
		tp = service.sync_payment(result["name"], source="test")
		self.assertEqual(service.summarize(tp)["outcome"], "failed")
		self.assertFalse(tp.payment_entry)

	def test_void_uses_the_query_string(self):
		doc = self.invoice()
		result = service.start_session(doc.doctype, doc.name, phone=PHONE)
		tp = service.cancel_session(result["name"])
		self.assertEqual(tp.status, "canceled")
		self.assertTrue(any(c[1].endswith("/void") and not c[2] for c in self.fake.calls))

	def test_cancel_after_customer_paid_keeps_the_money(self):
		doc = self.invoice()
		result = self.pay(doc)
		tp = service.cancel_session(result["name"])
		self.assertEqual(tp.status, "fully_captured")
		self.assertTrue(tp.payment_entry)
		self.assertFalse(any(c[1].endswith("/void") for c in self.fake.calls))

	def test_reload_resumes_the_open_session_instead_of_a_second_one(self):
		doc = self.invoice()
		first = service.start_session(doc.doctype, doc.name, phone=PHONE)
		again = service.start_session(doc.doctype, doc.name, phone=PHONE)
		self.assertEqual(first["order_id"], again["order_id"])
		self.assertEqual(len(self.fake.orders), 1)

	def test_paid_while_the_screen_was_gone_comes_back_as_paid(self):
		doc = self.invoice()
		first = service.start_session(doc.doctype, doc.name, phone=PHONE)
		self.fake.customer_pays(first["order_id"])
		again = service.start_session(doc.doctype, doc.name, phone=PHONE)
		self.assertEqual(again["outcome"], "paid")
		self.assertEqual(len(self.fake.orders), 1)

	def test_new_session_replaces_the_open_one_with_a_new_reference(self):
		doc = self.invoice()
		first = service.start_session(doc.doctype, doc.name, phone=PHONE)
		second = service.start_session(doc.doctype, doc.name, "In-store QR")
		self.assertNotEqual(first["order_id"], second["order_id"])
		self.assertEqual(frappe.db.get_value("Tamara Payment", first["name"], "status"), "canceled")
		references = {o["order_reference_id"] for o in self.fake.orders.values()}
		self.assertEqual(references, {f"{doc.name}-1", f"{doc.name}-2"})

	def test_old_session_paid_meanwhile_blocks_a_second_one(self):
		doc = self.invoice()
		self.pay(doc)
		self.assertRaises(frappe.ValidationError, service.start_session, doc.doctype, doc.name, "In-store QR")

	def test_wrong_country_mobile_is_refused_before_any_call(self):
		doc = self.invoice()
		self.assertRaises(frappe.ValidationError, service.start_session, doc.doctype, doc.name, phone="+971501234567")
		self.assertEqual(self.fake.calls, [])

	def test_amount_outside_merchant_limits_is_refused(self):
		frappe.db.set_single_value("Tamara Settings", "max_order_amount", 50)
		frappe.clear_document_cache("Tamara Settings", "Tamara Settings")
		doc = self.invoice()
		self.assertRaises(frappe.ValidationError, service.start_session, doc.doctype, doc.name, phone=PHONE)
		self.assertEqual(self.fake.calls, [])

	def test_api_refusal_closes_the_attempt(self):
		doc = self.invoice()
		self.fake.fail_next["/checkout/in-store-session"] = 400
		self.assertRaises(frappe.ValidationError, service.start_session, doc.doctype, doc.name, phone=PHONE)
		row = service.get_reference_payments(doc.doctype, doc.name)[0]
		self.assertEqual(row.request_state, "Refused")
		self.assertEqual(row.status, "canceled")
		# A refused attempt does not hold the sale back.
		self.assertEqual(service.start_session(doc.doctype, doc.name, phone=PHONE)["outcome"], "pending")


class TestAmbiguity(TamaraTestCase):
	def test_dropped_answer_blocks_a_second_session_until_verified(self):
		doc = self.invoice()
		self.fake.timeout_after.add("/checkout/in-store-session")
		self.assertRaises(frappe.ValidationError, service.start_session, doc.doctype, doc.name, phone=PHONE)
		row = service.get_reference_payments(doc.doctype, doc.name)[0]
		self.assertEqual(row.request_state, "Unknown")
		self.assertEqual(len(self.fake.orders), 1)
		# The order exists at Tamara, so the next attempt finds it instead of opening a parallel one.
		order_id = next(iter(self.fake.orders))
		result = service.sync_payment(row.name, source="test")
		self.assertEqual(result.order_id, order_id)
		self.assertEqual(result.request_state, "Created")
		self.fake.customer_pays(order_id)
		tp = service.sync_payment(row.name, source="test")
		self.assertEqual(tp.status, "fully_captured")
		self.assertTrue(tp.payment_entry)

	def test_request_that_never_arrived_closes_after_the_wait(self):
		doc = self.invoice()
		self.fake.fail_next["/checkout/in-store-session"] = "timeout"
		self.fake.fail_next["/checkout/in-store-session/"] = "timeout"
		self.assertRaises(frappe.ValidationError, service.start_session, doc.doctype, doc.name, phone=PHONE)
		row = service.get_reference_payments(doc.doctype, doc.name)[0]
		self.assertRaises(frappe.ValidationError, service.start_session, doc.doctype, doc.name, phone=PHONE)
		frappe.db.set_value("Tamara Payment", row.name, "creation", "2020-01-01 00:00:00", update_modified=False)
		tp = service.sync_payment(row.name, source="test")
		self.assertEqual(tp.request_state, "Refused")
		self.assertEqual(service.start_session(doc.doctype, doc.name, phone=PHONE)["outcome"], "pending")

	def test_order_that_does_not_match_records_no_money(self):
		doc = self.invoice()
		result = self.pay(doc)
		self.fake.orders[result["order_id"]]["total_amount"]["amount"] = 90
		tp = service.sync_payment(result["name"], source="test")
		self.assertTrue(tp.verification_error)
		self.assertFalse(tp.payment_entry)
		summary = service.summarize(tp)
		self.assertEqual(summary["outcome"], "pending")
		self.assertTrue(summary["unverified"])
		self.assertEqual(flt(frappe.db.get_value("Sales Invoice", doc.name, "outstanding_amount")), 100)


class TestOnline(TamaraTestCase):
	def test_authorise_and_capture(self):
		frappe.db.set_single_value("Tamara Settings", "auto_capture", 0)
		frappe.clear_document_cache("Tamara Settings", "Tamara Settings")
		doc = self.online_invoice()
		result = self.pay(doc, "Online")
		self.assertTrue(result["checkout_url"])
		tp = service.sync_payment(result["name"], source="test")
		self.assertEqual(tp.status, "authorised")
		self.assertEqual(service.summarize(tp)["outcome"], "paid")
		self.assertFalse(tp.payment_entry)
		# The money is spoken for, so a second session cannot be started for it.
		self.assertRaises(frappe.ValidationError, service.start_session, doc.doctype, doc.name, phone=PHONE)
		tp = service.capture_payment(tp.name)
		self.assertEqual(tp.status, "fully_captured")
		self.assertTrue(tp.payment_entry)

	def test_auto_authorise_makes_no_call(self):
		frappe.db.set_single_value("Tamara Settings", "auto_authorise", 1)
		frappe.clear_document_cache("Tamara Settings", "Tamara Settings")
		doc = self.online_invoice()
		result = self.pay(doc, "Online")
		tp = service.sync_payment(result["name"], source="test")
		self.assertEqual(tp.status, "approved")
		self.assertFalse(any(c[1].endswith("/authorise") for c in self.fake.calls))

	def test_cancelled_invoice_is_not_authorised(self):
		doc = self.online_invoice()
		result = self.pay(doc, "Online")
		doc.cancel()
		tp = service.sync_payment(result["name"], source="test")
		self.assertEqual(tp.status, "approved")
		self.assertFalse(any(c[1].endswith("/authorise") for c in self.fake.calls))

	def test_capture_timeout_after_processing_is_not_repeated(self):
		doc = self.online_invoice()
		result = self.pay(doc, "Online")
		self.fake.timeout_after.add("/payments/capture")
		tp = service.sync_payment(result["name"], source="test")
		self.assertEqual(tp.status, "fully_captured")
		self.assertEqual(sum(1 for c in self.fake.calls if c[1] == "/payments/capture"), 1)
		self.assertTrue(tp.payment_entry)

	def test_capture_failure_is_retried_by_the_scheduler(self):
		doc = self.online_invoice()
		result = self.pay(doc, "Online")
		self.fake.fail_next["/payments/capture"] = 500
		tp = service.sync_payment(result["name"], source="test")
		self.assertEqual(tp.status, "authorised")
		self.assertFalse(tp.payment_entry)
		frappe.db.set_value("Tamara Payment", tp.name, "modified", "2020-01-01 00:00:00", update_modified=False)
		frappe.db.commit()
		tasks.poll_pending()
		tp.reload()
		self.assertEqual(tp.status, "fully_captured")
		self.assertTrue(tp.payment_entry)

	def test_cancel_order_before_capture(self):
		frappe.db.set_single_value("Tamara Settings", "auto_capture", 0)
		frappe.clear_document_cache("Tamara Settings", "Tamara Settings")
		doc = self.online_invoice()
		result = self.pay(doc, "Online")
		tp = service.sync_payment(result["name"], source="test")
		tp = service.cancel_order(tp.name)
		self.assertEqual(tp.status, "canceled")
		self.assertEqual(flt(tp.canceled_amount), 100)

	def test_needs_address_and_email(self):
		doc = self.invoice()
		self.assertRaises(frappe.ValidationError, service.start_session, doc.doctype, doc.name, "Online", phone=PHONE)

	def test_return_url_must_be_allowed(self):
		doc = self.online_invoice()
		self.assertRaises(
			frappe.ValidationError,
			service.start_session,
			doc.doctype,
			doc.name,
			"Online",
			phone=PHONE,
			return_urls={"success": "https://evil.example/x"},
		)


class TestRefunds(TamaraTestCase):
	def captured(self):
		doc = self.invoice()
		result = self.pay(doc)
		return doc, service.sync_payment(result["name"], source="test")

	def credit_note(self, doc):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return

		note = make_sales_return(doc.name)
		note.insert()
		note.submit()
		return note

	def test_refund_against_credit_note_records_payment(self):
		doc, tp = self.captured()
		note = self.credit_note(doc)
		result = service.refund_payment(tp.name, 100, None, note.name)
		self.assertEqual(result.status, "fully_refunded")
		tp.reload()
		self.assertEqual(tp.refunds[0].credit_note, note.name)
		self.assertEqual(tp.refunds[0].state, "Succeeded")
		self.assertTrue(tp.refunds[0].payment_entry)
		self.assertEqual(flt(frappe.db.get_value("Sales Invoice", note.name, "outstanding_amount")), 0)
		body = next(c[2] for c in self.fake.calls if "simplified-refund" in c[1])
		self.assertEqual(body["merchant_refund_id"], tp.refunds[0].merchant_refund_id)
		# The same credit note cannot be refunded twice.
		self.assertRaises(frappe.ValidationError, service.refund_payment, tp.name, 1, None, note.name)

	def test_partial_and_over_refund(self):
		_doc, tp = self.captured()
		tp = service.refund_payment(tp.name, 30, "damaged")
		self.assertEqual(tp.status, "partially_refunded")
		self.assertEqual(flt(tp.refunded_amount), 30)
		self.assertEqual(tp.refunds[0].comment, "damaged")
		self.assertRaises(frappe.ValidationError, service.refund_payment, tp.name, 71)
		tp = service.refund_payment(tp.name, 70)
		self.assertEqual(tp.status, "fully_refunded")
		self.assertEqual(len(tp.refunds), 2)

	def test_refund_timeout_after_processing_is_not_repeated(self):
		_doc, tp = self.captured()
		self.fake.timeout_after.add("/simplified-refund/" + tp.order_id)
		tp = service.refund_payment(tp.name, 30)
		self.assertEqual(flt(tp.refunded_amount), 30)
		self.assertEqual(tp.refunds[0].state, "Succeeded")
		self.assertTrue(tp.refunds[0].refund_id)
		self.assertEqual(sum(1 for c in self.fake.calls if "simplified-refund" in c[1]), 1)

	def test_refund_timeout_not_processed_blocks_until_verified(self):
		_doc, tp = self.captured()
		self.fake.fail_next["/simplified-refund/" + tp.order_id] = "timeout"
		self.assertRaises(frappe.ValidationError, service.refund_payment, tp.name, 30)
		self.assertEqual(frappe.db.get_value("Tamara Payment Refund", {"parent": tp.name}, "state"), "Unknown")
		# Not repeated, and no second refund until the first is settled either way.
		self.assertRaises(frappe.ValidationError, service.refund_payment, tp.name, 30)
		self.assertEqual(sum(1 for c in self.fake.calls if "simplified-refund" in c[1]), 1)
		self.assertEqual(self.fake.orders[tp.order_id]["refunded_amount"]["amount"], 0)
		# After the wait Tamara's order is final: it can go again, under the same merchant id.
		first = frappe.db.get_value("Tamara Payment Refund", {"parent": tp.name}, ["name", "merchant_refund_id"], as_dict=True)
		frappe.db.set_value("Tamara Payment Refund", first.name, "modified", "2020-01-01 00:00:00", update_modified=False)
		tp = service.refund_payment(tp.name, 30)
		self.assertEqual(flt(tp.refunded_amount), 30)
		self.assertEqual(len(tp.refunds), 1)
		self.assertEqual(tp.refunds[0].merchant_refund_id, first.merchant_refund_id)


class TestAccounts(TamaraTestCase):
	def test_company_account_is_used_and_webhook_token_is_tied_to_it(self):
		import jwt

		settings = frappe.get_doc("Tamara Settings")
		settings.append(
			"merchant_accounts",
			{
				"company": self.company,
				"environment": "Sandbox",
				"api_token": "company-token",
				"notification_token": "the-companys-own-notification-token-long-enough",
			},
		)
		settings.save()
		frappe.clear_document_cache("Tamara Settings", "Tamara Settings")
		try:
			seen = {}
			original = self.fake.request

			def spy(method, url, **kwargs):
				seen[url] = kwargs["headers"]["Authorization"]
				return original(method, url, **kwargs)

			with patch("tamara.payments.client.requests.request", spy):
				doc = self.invoice()
				service.start_session(doc.doctype, doc.name, phone=PHONE)
			self.assertTrue(all(v == "Bearer company-token" for v in seen.values()), seen)

			account = utils.account_for(self.company)
			own = jwt.encode({}, "the-companys-own-notification-token-long-enough", algorithm="HS256")
			other = jwt.encode({}, "a-notification-token-long-enough-for-hs256", algorithm="HS256")
			self.assertTrue(webhook.is_valid_token(own, account))
			self.assertFalse(webhook.is_valid_token(other, account))
		finally:
			settings = frappe.get_doc("Tamara Settings")
			settings.set("merchant_accounts", [])
			settings.save()
			frappe.db.commit()
			frappe.clear_document_cache("Tamara Settings", "Tamara Settings")

	def test_register_webhook(self):
		with patch("tamara.payments.api.get_webhook_url", return_value="https://shop.example/hook"):
			first = api.register_webhook()[0]
			body = self.fake.webhooks[first["webhook_id"]]
			self.assertEqual(body["type"], "order")
			self.assertIn("order_approved", body["events"])
			frappe.clear_document_cache("Tamara Settings", "Tamara Settings")
			again = api.register_webhook()[0]
		self.assertEqual(first["webhook_id"], again["webhook_id"])
		self.assertEqual(len(self.fake.webhooks), 1)
		frappe.db.set_single_value("Tamara Settings", "webhook_id", None)


	def test_register_webhook_for_every_company_account(self):
		settings = frappe.get_doc("Tamara Settings")
		settings.append(
			"merchant_accounts",
			{
				"company": self.company,
				"environment": "Sandbox",
				"api_token": "company-token",
				"notification_token": "the-companys-own-notification-token-long-enough",
			},
		)
		settings.save()
		frappe.clear_document_cache("Tamara Settings", "Tamara Settings")
		try:
			with patch("tamara.payments.api.get_webhook_url", return_value="https://shop.example/hook"):
				results = api.register_webhook()
				self.assertEqual(len(results), 2, results)
				status = api.test_connection()["status"]
			self.assertNotIn("webhook is not registered", status)
			row = frappe.get_doc("Tamara Settings").merchant_accounts[0]
			self.assertTrue(row.webhook_id)
		finally:
			settings = frappe.get_doc("Tamara Settings")
			settings.set("merchant_accounts", [])
			settings.webhook_id = None
			settings.save()
			frappe.db.commit()
			frappe.clear_document_cache("Tamara Settings", "Tamara Settings")


	def test_company_on_the_default_merchant_shares_its_webhook(self):
		settings = frappe.get_doc("Tamara Settings")
		settings.append(
			"merchant_accounts",
			{"company": self.company, "environment": "Sandbox", "api_token": "test-token"},
		)
		settings.save()
		frappe.clear_document_cache("Tamara Settings", "Tamara Settings")
		try:
			with patch("tamara.payments.api.get_webhook_url", return_value="https://shop.example/hook"):
				results = api.register_webhook()
			self.assertEqual(len(self.fake.webhooks), 1)
			self.assertEqual(results[0]["webhook_id"], results[1]["webhook_id"])
			self.assertEqual(frappe.get_doc("Tamara Settings").merchant_accounts[0].webhook_id, results[0]["webhook_id"])
		finally:
			settings = frappe.get_doc("Tamara Settings")
			settings.set("merchant_accounts", [])
			settings.webhook_id = None
			settings.save()
			frappe.db.commit()
			frappe.clear_document_cache("Tamara Settings", "Tamara Settings")

	def test_a_refused_account_does_not_undo_the_others(self):
		settings = frappe.get_doc("Tamara Settings")
		settings.append(
			"merchant_accounts",
			{"company": self.company, "environment": "Sandbox", "api_token": "company-token"},
		)
		settings.save()
		frappe.clear_document_cache("Tamara Settings", "Tamara Settings")
		original = self.fake.request

		def refuse_company(method, url, **kwargs):
			if url.endswith("/webhooks") and kwargs["headers"]["Authorization"] == "Bearer company-token":
				from tamara.tests.fake_tamara import FakeResponse

				return FakeResponse(422, {"message": "Webhook URL already exists"})
			return original(method, url, **kwargs)

		try:
			with (
				patch("tamara.payments.api.get_webhook_url", return_value="https://shop.example/hook"),
				patch("tamara.payments.client.requests.request", refuse_company),
			):
				with self.assertRaises(frappe.ValidationError) as caught:
					api.register_webhook()
			self.assertIn(self.company, str(caught.exception))
			frappe.clear_document_cache("Tamara Settings", "Tamara Settings")
			self.assertTrue(frappe.db.get_single_value("Tamara Settings", "webhook_id"))
		finally:
			settings = frappe.get_doc("Tamara Settings")
			settings.set("merchant_accounts", [])
			settings.webhook_id = None
			settings.save()
			frappe.db.commit()
			frappe.clear_document_cache("Tamara Settings", "Tamara Settings")


class TestInvoiceRows(TamaraTestCase):
	def test_unconfirmed_row_blocks_submit(self):
		doc = self.invoice(submit=False)
		doc.is_pos = 1
		doc.append("payments", {"mode_of_payment": MODE, "amount": 100, "account": self.clearing})
		self.assertRaises(frappe.ValidationError, validations.validate_tamara_payment_rows, doc)

	def test_confirmed_row_passes_and_needs_no_payment_entry(self):
		doc = self.invoice(submit=False)
		result = self.pay(doc)
		tp = service.sync_payment(result["name"], source="test")
		self.assertFalse(tp.payment_entry)  # still a draft
		doc.reload()
		doc.is_pos = 1
		doc.append("payments", {"mode_of_payment": MODE, "amount": 100, "account": self.clearing})
		doc.save()
		doc.submit()
		tp.reload()
		self.assertTrue(tp.settled_in_invoice)
		# Recorded by the submit itself: it must not read as pending until the next sync.
		self.assertEqual(tp.erp_posting_state, "Posted")
		self.assertEqual(tp.internal_status, "Paid")
		tp = service.sync_payment(tp.name, source="test")
		self.assertFalse(tp.payment_entry)


BRANCH = "Tamara Test Branch"
POS = "Tamara Test POS"


class TestBranches(TamaraTestCase):
	"""Account per company, store per branch: a till's POS Profile names its branch."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not utils.has_branch_field("POS Profile"):
			raise unittest.SkipTest("POS Profile has no branch field on this site")
		if not frappe.db.exists("Branch", BRANCH):
			frappe.get_doc({"doctype": "Branch", "branch": BRANCH}).insert(ignore_mandatory=True)
		if not frappe.db.exists("POS Profile", POS):
			profile = frappe.get_doc(
				{
					"doctype": "POS Profile",
					"name": POS,
					"__newname": POS,
					"company": cls.company,
					"currency": "SAR",
					"warehouse": cls.warehouse,
					"write_off_account": frappe.db.get_value(
						"Account", {"company": cls.company, "root_type": "Expense", "is_group": 0}
					),
					"write_off_cost_center": frappe.db.get_value("Company", cls.company, "cost_center"),
					"payments": [{"mode_of_payment": MODE, "default": 1}],
				}
			)
			# mysys_pos asks every POS Profile for a unique numeric branch number.
			if profile.meta.has_field("mysys_posa_branch_number"):
				number = 9901
				while frappe.db.exists("POS Profile", {"mysys_posa_branch_number": str(number)}):
					number += 1
				profile.set("mysys_posa_branch_number", str(number))
			profile.flags.ignore_mandatory = True
			profile.insert()
		frappe.db.set_value("POS Profile", POS, {"branch": BRANCH, "disabled": 0})
		cls.default_store = frappe.db.get_single_value("Tamara Settings", "store_code")
		frappe.db.commit()

	def set_stores(self, stores, accounts=None, store_code=None):
		settings = frappe.get_doc("Tamara Settings")
		settings.set("stores", stores)
		settings.set("merchant_accounts", accounts or [])
		settings.store_code = store_code
		settings.save()
		frappe.clear_document_cache("Tamara Settings", "Tamara Settings")
		frappe.clear_messages()

	def tearDown(self):
		super().tearDown()
		self.set_stores([], store_code=self.default_store)
		frappe.db.commit()

	def test_sale_takes_its_branch_store_and_its_company_account(self):
		self.set_stores(
			[{"branch": BRANCH, "store_code": "BRANCH-STORE"}],
			accounts=[
				{
					"company": self.company,
					"environment": "Sandbox",
					"api_token": "company-token",
					"notification_token": "the-companys-own-notification-token-long-enough",
					"store_code": "COMPANY-STORE",
				}
			],
			store_code="DEFAULT-STORE",
		)
		seen = []
		original = self.fake.request

		def spy(method, url, **kwargs):
			seen.append(kwargs["headers"]["Authorization"])
			return original(method, url, **kwargs)

		with patch("tamara.payments.client.requests.request", spy):
			doc = self.invoice()
			result = service.start_session(doc.doctype, doc.name, "In-store SMS", phone=PHONE, pos_profile=POS)
		body = next(c[2] for c in self.fake.calls if c[1] == "/checkout/in-store-session")
		self.assertEqual(body["additional_data"]["store_code"], "BRANCH-STORE")
		self.assertTrue(seen and all(v == "Bearer company-token" for v in seen), seen)
		tp = frappe.get_doc(utils.PAYMENT_DOCTYPE, result["name"])
		self.assertEqual((tp.branch, tp.store_code, tp.pos_profile), (BRANCH, "BRANCH-STORE", POS))

	def test_resolution_order(self):
		settings = lambda: utils.get_settings()  # noqa: E731
		account_row = {"company": self.company, "environment": "Sandbox", "api_token": "t", "store_code": "COMPANY-STORE"}
		self.set_stores(
			[
				{"pos_profile": POS, "store_code": "POS-STORE"},
				{"branch": BRANCH, "store_code": "BRANCH-STORE"},
				{"branch": BRANCH, "for_company": self.company, "store_code": "BRANCH-COMPANY-STORE"},
			],
			accounts=[account_row],
			store_code="DEFAULT-STORE",
		)
		self.assertEqual(utils.store_for(self.company, POS, settings=settings()).store_code, "POS-STORE")
		self.set_stores(
			[
				{"branch": BRANCH, "store_code": "BRANCH-STORE"},
				{"branch": BRANCH, "for_company": self.company, "store_code": "BRANCH-COMPANY-STORE"},
			],
			accounts=[account_row],
			store_code="DEFAULT-STORE",
		)
		self.assertEqual(utils.store_for(self.company, POS, settings=settings()).store_code, "BRANCH-COMPANY-STORE")
		self.set_stores([{"branch": BRANCH, "store_code": "BRANCH-STORE"}], accounts=[account_row], store_code="DEFAULT-STORE")
		self.assertEqual(utils.store_for(self.company, POS, settings=settings()).store_code, "BRANCH-STORE")
		self.set_stores([], accounts=[account_row], store_code="DEFAULT-STORE")
		self.assertEqual(utils.store_for(self.company, POS, settings=settings()).store_code, "COMPANY-STORE")
		self.set_stores([], store_code="DEFAULT-STORE")
		self.assertEqual(utils.store_for(self.company, POS, settings=settings()).store_code, "DEFAULT-STORE")

	def test_disabled_branch_does_not_offer_tamara(self):
		self.set_stores([{"branch": BRANCH, "disabled": 1}])
		self.assertFalse(api.get_pos_config(pos_profile=POS)["enabled"])
		self.assertTrue(api.get_pos_config()["enabled"])
		doc = self.invoice()
		self.assertRaises(
			frappe.ValidationError, service.start_session, doc.doctype, doc.name, "In-store SMS", phone=PHONE, pos_profile=POS
		)
		self.assertEqual(self.fake.calls, [])

	def test_rows_are_validated(self):
		for bad in (
			[{"store_code": "X"}],
			[{"branch": BRANCH}],
			[{"branch": BRANCH, "store_code": "A"}, {"branch": BRANCH, "store_code": "B"}],
			[{"pos_profile": POS, "store_code": "A"}, {"pos_profile": POS, "store_code": "B"}],
		):
			self.assertRaises(frappe.ValidationError, self.set_stores, bad)
			frappe.db.rollback()

	def test_connection_names_a_branch_without_store_code(self):
		self.set_stores([])
		self.assertIn(BRANCH, api.test_connection()["status"])
		self.set_stores([{"branch": BRANCH, "store_code": "BRANCH-STORE"}])
		self.assertNotIn(BRANCH, api.test_connection()["status"])
