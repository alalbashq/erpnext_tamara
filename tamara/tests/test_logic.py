"""Pure-logic tests (no site / database needed).

Run from the bench's sites folder: ../env/bin/python -m unittest tamara.tests.test_logic -v
"""

import time
import unittest
from unittest.mock import patch

import frappe
import jwt
from frappe.utils import flt

from tamara.payments import payload, service, utils, webhook

_settings_patch = patch.object(frappe, "get_system_settings", return_value=None)


def setUpModule():
	_settings_patch.start()


def tearDownModule():
	_settings_patch.stop()


def invoice(items, taxes=0.0, grand_total=None, rounded_total=None):
	rows = [frappe._dict(r) for r in items]
	net = sum(flt(r.get("net_amount", r.get("amount"))) for r in rows)
	return frappe._dict(
		doctype="Sales Invoice",
		name="ACC-SINV-0001",
		items=rows,
		total_taxes_and_charges=taxes,
		grand_total=grand_total if grand_total is not None else flt(net + taxes, 2),
		rounded_total=rounded_total,
		disable_rounded_total=0 if rounded_total else 1,
	)


def order_total(lines):
	items = sum(i["total_amount"]["amount"] for i in lines["items"])
	return flt(items + lines["tax"] - lines["discount"], 2)


class TestOrderLines(unittest.TestCase):
	def test_items_and_vat_add_up(self):
		doc = invoice(
			[
				{"item_code": "A", "item_name": "Shoes", "qty": 2, "net_amount": 200},
				{"item_code": "B", "item_name": "Bag", "qty": 1, "net_amount": 33.33},
			],
			taxes=35,
		)
		lines = payload.build_order_lines(doc, doc.grand_total, "SAR")
		self.assertEqual(order_total(lines), 268.33)
		self.assertEqual(lines["items"][0]["quantity"], 2)
		self.assertEqual(lines["items"][0]["unit_price"]["amount"], 100)
		self.assertEqual(lines["items"][0]["total_amount"]["amount"], 200)

	def test_fractional_quantity_is_one_line(self):
		doc = invoice([{"item_code": "A", "item_name": "Cloth", "qty": 1.5, "uom": "m", "net_amount": 15}])
		lines = payload.build_order_lines(doc, 15, "SAR")
		self.assertEqual(lines["items"][0]["quantity"], 1)
		self.assertIn("1.5", lines["items"][0]["name"])

	def test_rounding_down_becomes_discount(self):
		doc = invoice([{"item_code": "A", "item_name": "A", "qty": 1, "net_amount": 100.4}], rounded_total=100)
		lines = payload.build_order_lines(doc, 100, "SAR")
		self.assertEqual(lines["discount"], 0.4)
		self.assertEqual(order_total(lines), 100)

	def test_partial_amount_is_a_summary_line(self):
		doc = invoice([{"item_code": "A", "item_name": "A", "qty": 1, "net_amount": 100}])
		lines = payload.build_order_lines(doc, 40, "SAR")
		self.assertEqual(len(lines["items"]), 1)
		self.assertEqual(order_total(lines), 40)


class TestStatuses(unittest.TestCase):
	def test_outcomes(self):
		for status in ("new", "approved", "", "something_new"):
			self.assertEqual(service.compute_outcome(status), "pending", status)
		for status in ("authorised", "partially_captured", "fully_captured", "fully_refunded"):
			self.assertEqual(service.compute_outcome(status), "paid", status)
		self.assertEqual(service.compute_outcome("declined"), "failed")
		self.assertEqual(service.compute_outcome("expired"), "cancelled")
		self.assertEqual(service.compute_outcome("AUTHORISED"), "paid")

	def test_in_store_is_paid_only_when_captured(self):
		for status in ("approved", "authorised"):
			self.assertEqual(service.compute_outcome(status, "In-store QR"), "pending", status)
		self.assertEqual(service.compute_outcome("fully_captured", "In-store SMS"), "paid")
		self.assertEqual(service.compute_outcome("authorised", "Online"), "paid")

	def test_next_status(self):
		self.assertEqual(service.next_status("new", "approved"), "approved")
		self.assertEqual(service.next_status("canceled", "new"), "canceled")
		self.assertEqual(service.next_status("canceled", "approved"), "approved")
		self.assertEqual(service.next_status("authorised", "made_up"), "authorised")
		# An old event or a stale read never takes the money back.
		self.assertEqual(service.next_status("fully_captured", "new"), "fully_captured")
		self.assertEqual(service.next_status("fully_captured", "approved"), "fully_captured")

	def test_mismatch(self):
		tp = frappe._dict(amount=100, currency="SAR", merchant_reference="INV-1")
		same = {"total_amount": {"amount": 100, "currency": "SAR"}, "order_reference_id": "INV-1"}
		self.assertIsNone(service.find_mismatch(tp, same))
		for bad in (
			{**same, "total_amount": {"amount": 90, "currency": "SAR"}},
			{**same, "total_amount": {"amount": 100, "currency": "AED"}},
			{**same, "order_reference_id": "INV-2"},
		):
			self.assertTrue(service.find_mismatch(tp, bad), bad)


class TestMobile(unittest.TestCase):
	def test_saudi_formats(self):
		for phone in ("0501234567", "501234567", "966501234567", "+966 50 123 4567", "00966501234567"):
			self.assertEqual(utils.local_mobile(phone, "SAR"), "501234567", phone)

	def test_rejected(self):
		for phone in ("+971501234567", "0112345678", "05012", "", None):
			self.assertIsNone(utils.local_mobile(phone, "SAR"), phone)
		self.assertEqual(utils.local_mobile("+971501234567", "AED"), "501234567")


class TestCapturePayload(unittest.TestCase):
	def test_full_capture_repeats_order_lines(self):
		order = {
			"items": [{"name": "x"}],
			"tax_amount": {"amount": 15},
			"shipping_amount": {"amount": 0},
			"discount_amount": {"name": "", "amount": {"amount": 2}},
			"captured_amount": {"amount": 0},
		}
		body = payload.build_capture_payload(order, "o1", 113, "SAR", "In-store")
		self.assertEqual(body["items"], [{"name": "x"}])
		self.assertEqual(body["tax_amount"]["amount"], 15)
		self.assertEqual(body["discount_amount"]["amount"], 2)
		self.assertEqual(body["total_amount"], {"amount": 113, "currency": "SAR"})

	def test_remainder_is_a_summary_line(self):
		order = {"items": [{"name": "x"}], "captured_amount": {"amount": 10}}
		body = payload.build_capture_payload(order, "o1", 5, "SAR", None)
		self.assertEqual(body["items"][0]["total_amount"]["amount"], 5)
		self.assertEqual(body["tax_amount"]["amount"], 0)


class FakeSettings(frappe._dict):
	def get_password(self, fieldname, raise_exception=True):
		return self.get(fieldname)


class TestWebhookToken(unittest.TestCase):
	SECRET = "a-notification-token-long-enough-for-hs256"
	settings = FakeSettings(notification_token=SECRET)

	def encode(self, key=None, algorithm="HS256", **claims):
		return jwt.encode(claims, key or self.SECRET, algorithm=algorithm)

	def test_signed_token_is_accepted(self):
		self.assertTrue(webhook.is_valid_token(self.encode(iat=int(time.time())), self.settings))

	def test_refused(self):
		wrong = self.encode(key="another-key-that-is-long-enough-for-hs256")
		none = jwt.encode({"a": 1}, None, algorithm="none")
		expired = self.encode(exp=int(time.time()) - 3600)
		for token in (wrong, none, expired, "garbage", "", None):
			self.assertFalse(webhook.is_valid_token(token, self.settings), token)

	def test_refused_without_a_configured_token(self):
		self.assertFalse(webhook.is_valid_token(self.encode(), FakeSettings()))


class TestStoreCode(unittest.TestCase):
	"""POS Profile row, then branch row (its company's first), then company account, then Settings."""

	def settings(self, stores=(), store_code="DEFAULT"):
		return frappe._dict(stores=[frappe._dict(r) for r in stores], store_code=store_code)

	def code(self, settings, account=None, pos_profile="POS-1", branch="Riyadh", company="C1"):
		return utils.get_store_code(settings, frappe._dict(account or {}), pos_profile, branch, company)

	def test_order(self):
		account = {"company": "C1", "store_code": "ACCOUNT"}
		rows = [
			{"pos_profile": "POS-1", "store_code": "POS"},
			{"branch": "Riyadh", "store_code": "BRANCH"},
			{"branch": "Riyadh", "for_company": "C1", "store_code": "BRANCH-C1"},
		]
		self.assertEqual(self.code(self.settings(rows), account), "POS")
		self.assertEqual(self.code(self.settings(rows[1:]), account), "BRANCH-C1")
		self.assertEqual(self.code(self.settings(rows[1:2]), account), "BRANCH")
		self.assertEqual(self.code(self.settings(), account), "ACCOUNT")
		self.assertEqual(self.code(self.settings()), "DEFAULT")

	def test_rows_of_others_do_not_apply(self):
		rows = [
			{"branch": "Riyadh", "for_company": "C2", "store_code": "OTHER-COMPANY"},
			{"branch": "Jeddah", "store_code": "OTHER-BRANCH"},
			{"pos_profile": "POS-2", "store_code": "OTHER-POS"},
		]
		self.assertEqual(self.code(self.settings(rows)), "DEFAULT")
		self.assertEqual(self.code(self.settings(rows), pos_profile=None, branch=None), "DEFAULT")

	def test_a_branch_row_with_a_pos_profile_is_that_profile_s(self):
		rows = [{"branch": "Riyadh", "pos_profile": "POS-2", "store_code": "POS-2"}]
		self.assertEqual(self.code(self.settings(rows)), "DEFAULT")
		self.assertEqual(self.code(self.settings(rows), pos_profile="POS-2"), "POS-2")

	def test_old_pos_profile_rows_still_work(self):
		settings = self.settings([{"pos_profile": "POS-1", "store_code": "OLD"}])
		self.assertEqual(utils.get_store_code(settings, frappe._dict(), "POS-1"), "OLD")


if __name__ == "__main__":
	unittest.main()
