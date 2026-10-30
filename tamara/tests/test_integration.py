"""The payment lifecycle end to end against `fake_tamara.FakeTamara`. Needs a throw-away site with
ERPNext and a SAR company: see tests/README.md. Never run on a live site."""

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import flt, nowdate

from tamara.payments import api, service, tasks, validations, webhook
from tamara.payments.client import TamaraAPIError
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
			frappe.get_doc(
				{
					"doctype": "Mode of Payment",
					"mode_of_payment": MODE,
					"type": "Bank",
					"accounts": [{"company": cls.company, "default_account": cls.clearing}],
				}
			).insert()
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
		if not frappe.db.exists("Item", "TAMARA-ITEM"):
			frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": "TAMARA-ITEM",
					"item_name": "Tamara Item",
					"item_group": frappe.get_all("Item Group", filters={"is_group": 0}, pluck="name")[0],
					"stock_uom": frappe.get_all("UOM", pluck="name")[0],
					"is_stock_item": 0,
				}
			).insert()
		frappe.db.commit()  # each test rolls back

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
				"create_payment_entry": 1,
				"enable_online": 1,
			}
		)
		settings.save()
		frappe.clear_document_cache("Tamara Settings", "Tamara Settings")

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
						"item_code": "TAMARA-ITEM",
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

	def pay(self, doc, **kwargs):
		"""Start a session and have the customer finish it."""
		result = service.start_session(doc.doctype, doc.name, phone=PHONE, **kwargs)
		self.fake.customer_pays(result["order_id"])
		return result


class TestLifecycle(TamaraTestCase):
	def test_instore_payment_authorises_captures_and_records(self):
		doc = self.invoice()
		result = service.start_session(doc.doctype, doc.name, phone=PHONE)
		self.assertEqual(result["outcome"], "pending")
		self.assertTrue(result["qr_code"].startswith("data:image/png"))
		body = next(c[2] for c in self.fake.calls if c[1] == "/checkout/in-store-session")
		self.assertEqual(body["phone_number"], "966501234567")
		self.assertEqual(body["order_reference_id"], doc.name)

		self.fake.customer_pays(result["order_id"])
		tp = service.sync_payment(result["name"], source="test")
		self.assertEqual(tp.status, "fully_captured")
		self.assertEqual(flt(tp.captured_amount), 100)
		self.assertEqual(len(tp.captures), 1)
		self.assertTrue(tp.payment_entry)
		self.assertEqual(flt(frappe.db.get_value("Sales Invoice", doc.name, "outstanding_amount")), 0)
		pe = frappe.get_doc("Payment Entry", tp.payment_entry)
		self.assertEqual(pe.paid_to, self.clearing)
		self.assertEqual(pe.reference_no, tp.order_id)
		self.assertEqual(frappe.db.get_value("Sales Invoice", doc.name, "custom_tamara_status"), "fully_captured")

	def test_sync_is_idempotent(self):
		doc = self.invoice()
		result = self.pay(doc)
		first = service.sync_payment(result["name"], source="test")
		second = service.sync_payment(result["name"], source="test")
		self.assertEqual(first.payment_entry, second.payment_entry)
		self.assertEqual(sum(1 for c in self.fake.calls if c[1] == "/payments/capture"), 1)
		self.assertEqual(sum(1 for c in self.fake.calls if c[1].endswith("/authorise")), 1)

	def test_without_auto_capture_stays_authorised(self):
		frappe.db.set_single_value("Tamara Settings", "auto_capture", 0)
		frappe.clear_document_cache("Tamara Settings", "Tamara Settings")
		doc = self.invoice()
		result = self.pay(doc)
		tp = service.sync_payment(result["name"], source="test")
		self.assertEqual(tp.status, "authorised")
		self.assertFalse(tp.payment_entry)
		self.assertEqual(flt(frappe.db.get_value("Sales Invoice", doc.name, "outstanding_amount")), 100)
		# The money is spoken for, so a second session cannot be started for it.
		self.assertRaises(frappe.ValidationError, service.start_session, doc.doctype, doc.name, phone=PHONE)
		tp = service.capture_payment(tp.name)
		self.assertEqual(tp.status, "fully_captured")
		self.assertTrue(tp.payment_entry)

	def test_declined(self):
		doc = self.invoice()
		result = service.start_session(doc.doctype, doc.name, phone=PHONE)
		self.fake.customer_declines(result["order_id"])
		tp = service.sync_payment(result["name"], source="test")
		self.assertEqual(service.summarize(tp)["outcome"], "failed")
		self.assertFalse(tp.payment_entry)

	def test_cancel_voids_the_session(self):
		doc = self.invoice()
		result = service.start_session(doc.doctype, doc.name, phone=PHONE)
		tp = service.cancel_session(result["name"])
		self.assertEqual(tp.status, "canceled")
		self.assertTrue(any(c[1].endswith("/void") for c in self.fake.calls))

	def test_cancel_after_customer_paid_keeps_the_money(self):
		doc = self.invoice()
		result = self.pay(doc)
		tp = service.cancel_session(result["name"])
		self.assertEqual(tp.status, "fully_captured")
		self.assertTrue(tp.payment_entry)
		self.assertFalse(any(c[1].endswith("/void") for c in self.fake.calls))

	def test_new_session_replaces_the_open_one(self):
		doc = self.invoice()
		first = service.start_session(doc.doctype, doc.name, phone=PHONE)
		second = service.start_session(doc.doctype, doc.name, phone=PHONE)
		self.assertNotEqual(first["order_id"], second["order_id"])
		self.assertEqual(frappe.db.get_value("Tamara Payment", first["name"], "status"), "canceled")

	def test_old_session_paid_meanwhile_blocks_a_second_one(self):
		doc = self.invoice()
		self.pay(doc)
		self.assertRaises(frappe.ValidationError, service.start_session, doc.doctype, doc.name, phone=PHONE)

	def test_cancelled_invoice_is_not_authorised(self):
		doc = self.invoice()
		result = self.pay(doc)
		doc.cancel()
		tp = service.sync_payment(result["name"], source="test")
		self.assertEqual(tp.status, "approved")
		self.assertFalse(any(c[1].endswith("/authorise") for c in self.fake.calls))

	def test_wrong_country_mobile_is_refused_before_any_call(self):
		doc = self.invoice()
		self.assertRaises(frappe.ValidationError, service.start_session, doc.doctype, doc.name, phone="+971501234567")
		self.assertEqual(self.fake.calls, [])

	def test_api_refusal_creates_no_record(self):
		doc = self.invoice()
		self.fake.fail_next["/checkout/in-store-session"] = 400
		self.assertRaises(frappe.ValidationError, service.start_session, doc.doctype, doc.name, phone=PHONE)
		self.assertEqual(service.get_reference_payments(doc.doctype, doc.name), [])


class TestFailures(TamaraTestCase):
	def test_capture_timeout_after_processing_is_not_repeated(self):
		doc = self.invoice()
		result = self.pay(doc)
		self.fake.timeout_after.add("/payments/capture")
		tp = service.sync_payment(result["name"], source="test")
		self.assertEqual(tp.status, "fully_captured")
		self.assertEqual(sum(1 for c in self.fake.calls if c[1] == "/payments/capture"), 1)
		self.assertTrue(tp.payment_entry)

	def test_capture_failure_is_retried_by_the_scheduler(self):
		doc = self.invoice()
		result = self.pay(doc)
		self.fake.fail_next["/payments/capture"] = 500
		tp = service.sync_payment(result["name"], source="test")
		self.assertEqual(tp.status, "authorised")
		self.assertFalse(tp.payment_entry)
		frappe.db.set_value("Tamara Payment", tp.name, "modified", "2020-01-01 00:00:00", update_modified=False)
		with patch("tamara.payments.tasks.frappe.db.commit"):
			tasks.poll_pending()
		tp.reload()
		self.assertEqual(tp.status, "fully_captured")
		self.assertTrue(tp.payment_entry)

	def test_authorise_refused_because_already_authorised(self):
		doc = self.invoice()
		result = service.start_session(doc.doctype, doc.name, phone=PHONE)
		self.fake.orders[result["order_id"]]["status"] = "approved"
		self.fake.fail_next["/authorise"] = 409
		self.fake.orders[result["order_id"]]["status"] = "authorised"
		tp = service.sync_payment(result["name"], source="test")
		self.assertEqual(tp.status, "fully_captured")

	def test_unknown_session_expires_after_a_day(self):
		doc = self.invoice()
		result = service.start_session(doc.doctype, doc.name, phone=PHONE)
		del self.fake.orders[result["order_id"]]
		frappe.db.set_value(
			"Tamara Payment", result["name"], {"creation": "2020-01-01 00:00:00", "modified": "2020-01-01 00:00:00"}, update_modified=False
		)
		with patch("tamara.payments.tasks.frappe.db.commit"), patch("tamara.payments.tasks.frappe.db.rollback"):
			tasks.poll_pending()
		self.assertEqual(frappe.db.get_value("Tamara Payment", result["name"], "status"), "expired")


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
		result = api.refund_payment(credit_note=note.name)
		self.assertEqual(result["status"], "fully_refunded")
		tp.reload()
		self.assertEqual(tp.refunds[0].credit_note, note.name)
		self.assertTrue(tp.refunds[0].payment_entry)
		self.assertEqual(flt(frappe.db.get_value("Sales Invoice", note.name, "outstanding_amount")), 0)
		# The same credit note cannot be refunded twice.
		self.assertRaises(frappe.ValidationError, service.refund_payment, tp.name, 1, None, note.name)

	def test_partial_and_over_refund(self):
		_doc, tp = self.captured()
		tp = service.refund_payment(tp.name, 30, "damaged")
		self.assertEqual(tp.status, "partially_refunded")
		self.assertEqual(flt(tp.refunded_amount), 30)
		self.assertEqual(tp.refunds[0].comment, "damaged")
		self.assertRaises(frappe.ValidationError, service.refund_payment, tp.name, 71)

	def test_refund_timeout_after_processing_is_not_repeated(self):
		_doc, tp = self.captured()
		self.fake.timeout_after.add("/simplified-refund/" + tp.order_id)
		tp = service.refund_payment(tp.name, 30)
		self.assertEqual(flt(tp.refunded_amount), 30)
		self.assertEqual(sum(1 for c in self.fake.calls if "simplified-refund" in c[1]), 1)

	def test_refund_timeout_not_processed_is_reported(self):
		_doc, tp = self.captured()
		self.fake.fail_next["/simplified-refund/" + tp.order_id] = "timeout"
		with patch("tamara.payments.service.frappe.db.commit"):
			self.assertRaises(frappe.ValidationError, service.refund_payment, tp.name, 30)
		self.assertEqual(sum(1 for c in self.fake.calls if "simplified-refund" in c[1]), 1)
		self.assertEqual(self.fake.orders[tp.order_id]["refunded_amount"]["amount"], 0)

	def test_cancel_order_before_capture(self):
		frappe.db.set_single_value("Tamara Settings", "auto_capture", 0)
		frappe.clear_document_cache("Tamara Settings", "Tamara Settings")
		doc = self.invoice()
		result = self.pay(doc)
		tp = service.sync_payment(result["name"], source="test")
		tp = service.cancel_order(tp.name)
		self.assertEqual(tp.status, "canceled")
		self.assertEqual(flt(tp.canceled_amount), 100)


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
		tp = service.sync_payment(tp.name, source="test")
		self.assertFalse(tp.payment_entry)


class TestOnlineAndWebhook(TamaraTestCase):
	def test_online_needs_address_and_email(self):
		doc = self.invoice()
		self.assertRaises(frappe.ValidationError, service.start_session, doc.doctype, doc.name, "Online", phone=PHONE)

	def test_return_url_must_be_allowed(self):
		doc = self.invoice()
		self.assertRaises(
			frappe.ValidationError,
			service.start_session,
			doc.doctype,
			doc.name,
			"Online",
			phone=PHONE,
			return_urls={"success": "https://evil.example/x"},
		)

	def test_register_webhook(self):
		settings = frappe.get_doc("Tamara Settings")
		with patch("tamara.payments.api.get_webhook_url", return_value="https://shop.example/hook"):
			result = api.register_webhook()
			self.assertTrue(result["webhook_id"])
			self.assertIn("order_approved", self.fake.webhooks[result["webhook_id"]]["events"])
			again = api.register_webhook()
		self.assertEqual(result["webhook_id"], again["webhook_id"])
		self.assertEqual(len(self.fake.webhooks), 1)
		self.assertTrue(settings)
