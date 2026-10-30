"""An in-memory Tamara API behind `requests.request`. No real keys or network are used."""

import json
import uuid
from urllib.parse import urlparse


class FakeResponse:
	def __init__(self, status_code, data):
		self.status_code = status_code
		self._data = data
		self.content = json.dumps(data).encode()
		self.text = self.content.decode()
		self.headers = {}

	def json(self):
		return self._data


def _money(amount, currency="SAR"):
	return {"amount": round(amount, 2), "currency": currency}


class FakeTamara:
	def __init__(self):
		self.orders = {}
		self.calls = []
		self.fail_next = {}  # path suffix -> status code, or "timeout" (call not processed)
		self.timeout_after = set()  # path suffix: processed, then the connection drops
		self.webhooks = {}
		self.eligible = True
		self.params = {}
		self.headers = {}

	# What the customer does on Tamara's page ---------------------------------
	def customer_pays(self, order_id):
		"""In-store orders are captured by Tamara on the spot; online ones wait for our calls."""
		order = self.orders[order_id]
		if not order["in_store"]:
			order["status"] = "approved"
			return
		total = order["total_amount"]["amount"]
		order["status"] = "fully_captured"
		order["captured_amount"] = _money(total)
		order["transactions"]["captures"].append(
			{"capture_id": str(uuid.uuid4()), "total_amount": _money(total), "created_at": "2026-10-30T10:01:00Z"}
		)

	def customer_declines(self, order_id):
		self.orders[order_id]["status"] = "declined"

	# requests.request ---------------------------------------------------------
	def request(self, method, url, data=None, params=None, headers=None, timeout=None, **kwargs):
		import requests

		path = urlparse(url).path
		body = json.loads(data) if data else {}
		self.calls.append((method, path, body))
		self.params = params or {}
		self.headers = headers or {}
		for suffix in list(self.fail_next):
			if path.endswith(suffix):
				code = self.fail_next.pop(suffix)
				if code == "timeout":
					raise requests.Timeout()
				return FakeResponse(code, {"message": "forced failure"})
		if not (headers or {}).get("Authorization", "").startswith("Bearer "):
			return FakeResponse(401, {"message": "no token"})
		response = self._route(method, path, body)
		for suffix in list(self.timeout_after):
			if path.endswith(suffix):
				self.timeout_after.discard(suffix)
				raise requests.Timeout()
		return response

	def _route(self, method, path, body):
		parts = path.strip("/").split("/")
		if path == "/checkout/payment-types":
			return FakeResponse(200, [])
		if path == "/checkout/in-store":
			if not self.headers.get("X-Device-Id"):
				return FakeResponse(400, {"message": "X-Device-Id is required"})
			return self._create(body, "checkout_deeplink", in_store=True)
		if path == "/checkout/in-store-session":
			return self._create(body, "checkout_deeplink", in_store=True)
		if path == "/checkout":
			return self._create(body, "checkout_url")
		if parts[0] == "checkout" and parts[-1] == "void":
			return self._void(self.params)
		if parts[:3] == ["merchants", "orders", "reference-id"]:
			order = next((o for o in self.orders.values() if o["order_reference_id"] == parts[3]), None)
			return FakeResponse(200, order) if order else FakeResponse(404, {"message": "not found"})
		if parts[0] == "orders" and len(parts) == 2 and method == "GET":
			order = self.orders.get(parts[1])
			return FakeResponse(200, order) if order else FakeResponse(404, {"message": "not found"})
		if path == "/pre-checkout/v1/eligibility":
			return FakeResponse(200, {"is_eligible": self.eligible})
		if parts[0] == "orders" and parts[-1] == "authorise":
			return self._authorise(parts[1])
		if parts[0] == "orders" and parts[-1] == "cancel":
			return self._cancel(parts[1], body)
		if parts[0] == "orders" and parts[-1] == "reference-id":
			self.orders[parts[1]]["order_reference_id"] = body["order_reference_id"]
			return FakeResponse(200, {"message": "updated"})
		if path == "/payments/capture":
			return self._capture(body)
		if parts[:2] == ["payments", "simplified-refund"]:
			return self._refund(parts[2], body)
		if path == "/webhooks" and method == "POST":
			webhook_id = str(uuid.uuid4())
			self.webhooks[webhook_id] = body
			return FakeResponse(200, {"webhook_id": webhook_id})
		if parts[0] == "webhooks" and method == "PUT":
			self.webhooks[parts[1]] = body
			return FakeResponse(200, {"webhook_id": parts[1]})
		return FakeResponse(404, {"message": f"no route {method} {path}"})

	def _create(self, body, link_field, in_store=False):
		total = (body.get("total_amount") or body["amount"])["amount"]
		lines = sum(i["total_amount"]["amount"] for i in body["items"]) if body.get("items") else total
		tax = (body.get("tax_amount") or {}).get("amount", 0)
		discount = (body.get("discount") or {}).get("amount", {}).get("amount", 0)
		if abs(lines + tax - discount - total) > 0.005:
			return FakeResponse(400, {"message": f"totals do not add up: {lines}+{tax}-{discount} != {total}"})
		order_id, checkout_id = str(uuid.uuid4()), str(uuid.uuid4())
		self.orders[order_id] = {
			"order_id": order_id,
			"order_reference_id": body["order_reference_id"],
			"status": "new",
			"in_store": in_store,
			"payment_type": body.get("payment_type") or "PAY_BY_INSTALMENTS",
			"total_amount": _money(total),
			"captured_amount": _money(0),
			"refunded_amount": _money(0),
			"canceled_amount": _money(0),
			"tax_amount": _money(tax),
			"shipping_amount": _money(0),
			"discount_amount": {"name": "", "amount": _money(discount)},
			"items": body.get("items") or [],
			"transactions": {"captures": [], "refunds": [], "cancels": []},
			"created_at": "2026-10-30T10:00:00Z",
			"request_body": body,
		}
		return FakeResponse(
			200,
			{
				"order_id": order_id,
				"checkout_id": checkout_id,
				link_field: f"https://checkout-sandbox.tamara.co/{checkout_id}",
			},
		)

	def _void(self, body):
		order = self.orders[body["order_id"]]
		if order["status"] != "new":
			return FakeResponse(400, {"message": "session is finished"})
		order["status"] = "canceled"
		return FakeResponse(200, {"message": "voided"})

	def _authorise(self, order_id):
		order = self.orders[order_id]
		if order["in_store"]:
			return FakeResponse(400, {"message": "in-store orders are not authorised by the merchant"})
		if order["status"] != "approved":
			return FakeResponse(409, {"message": "not approved"})
		order["status"] = "authorised"
		return FakeResponse(200, {"order_id": order_id, "status": "authorised", "auto_captured": False})

	def _capture(self, body):
		order = self.orders[body["order_id"]]
		if order["in_store"]:
			return FakeResponse(400, {"message": "in-store orders are captured by Tamara"})
		amount = body["total_amount"]["amount"]
		left = order["total_amount"]["amount"] - order["canceled_amount"]["amount"] - order["captured_amount"]["amount"]
		if order["status"] not in ("authorised", "partially_captured") or amount > left + 0.005:
			return FakeResponse(400, {"message": "cannot capture"})
		capture_id = str(uuid.uuid4())
		order["captured_amount"] = _money(order["captured_amount"]["amount"] + amount)
		order["transactions"]["captures"].append(
			{"capture_id": capture_id, "total_amount": _money(amount), "created_at": "2026-10-30T10:01:00Z"}
		)
		order["status"] = "fully_captured" if amount >= left - 0.005 else "partially_captured"
		return FakeResponse(200, {"order_id": order["order_id"], "capture_id": capture_id})

	def _refund(self, order_id, body):
		order = self.orders[order_id]
		amount = body["total_amount"]["amount"]
		if amount > order["captured_amount"]["amount"] - order["refunded_amount"]["amount"] + 0.005:
			return FakeResponse(400, {"message": "too much"})
		refund_id = str(uuid.uuid4())
		order["refunded_amount"] = _money(order["refunded_amount"]["amount"] + amount)
		order["transactions"]["refunds"].append(
			{"refund_id": refund_id, "merchant_refund_id": body.get("merchant_refund_id"), "capture_id": "c", "total_amount": _money(amount), "created_at": "2026-10-30T10:02:00Z"}
		)
		full = order["refunded_amount"]["amount"] >= order["captured_amount"]["amount"] - 0.005
		order["status"] = "fully_refunded" if full else "partially_refunded"
		return FakeResponse(
			200,
			{
				"order_id": order_id,
				"refund_id": refund_id,
				"capture_id": "c",
				"comment": body.get("comment"),
				"status": order["status"],
				"refunded_amount": _money(amount),
			},
		)

	def _cancel(self, order_id, body):
		order = self.orders[order_id]
		order["canceled_amount"] = _money(order["canceled_amount"]["amount"] + body["total_amount"]["amount"])
		order["status"] = "canceled" if not order["captured_amount"]["amount"] else "fully_captured"
		return FakeResponse(200, {"order_id": order_id, "status": order["status"]})
