"""Tamara settlements: import a statement, compare it with our records and the bank, then post.

Tamara has no settlement API to rely on, and the report's columns are not assumed: a report is read
through a Tamara Settlement Format mapping its columns, and anything unclear stops at Needs Review.
Amounts come only from the statement. A fee is never calculated here.
"""

import csv
import hashlib
import io
import json
from decimal import Decimal, InvalidOperation

import frappe
from frappe import _
from frappe.utils import add_days, flt, now_datetime

from .utils import PAYMENT_DOCTYPE, account_for, dec

BATCH_DOCTYPE = "Tamara Settlement Batch"
FINANCE_ROLES = ("System Manager", "Accounts Manager")
BANK_MATCH_DAYS = 7
COLUMNS = (
	"order_id",
	"order_reference_id",
	"capture_id",
	"refund_id",
	"transaction_type",
	"gross_amount",
	"fee",
	"fee_vat",
	"net_amount",
	"transaction_date",
)


def _only_finance():
	frappe.only_for(FINANCE_ROLES)


def _file_content(file_url: str) -> tuple[bytes, str]:
	file_doc = frappe.get_doc("File", {"file_url": file_url})
	file_doc.check_permission("read")
	return file_doc.get_content(), file_doc.file_name or file_url


def read_table(content, filename: str) -> list[list]:
	if isinstance(content, str):
		content = content.encode("utf-8")
	if filename.lower().endswith((".xlsx", ".xlsm")):
		from frappe.utils.xlsxutils import read_xlsx_file_from_attached_file

		return [list(r) for r in read_xlsx_file_from_attached_file(fcontent=content)]
	if filename.lower().endswith(".csv"):
		text = content.decode("utf-8-sig")
		return [row for row in csv.reader(io.StringIO(text)) if any(str(c).strip() for c in row)]
	frappe.throw(_("Only CSV or XLSX reports can be imported."))


def _header_row(table: list[list]) -> int:
	"""Skips title lines above the table, such as the mark on the mock sample."""
	for index, row in enumerate(table):
		if sum(1 for cell in row if str(cell or "").strip()) >= 2:
			return index
	frappe.throw(_("The report has no table."))


def mapping_from_format(format_name: str) -> dict:
	doc = frappe.get_doc("Tamara Settlement Format", format_name)
	return {c: doc.get(f"col_{c}") for c in COLUMNS if doc.get(f"col_{c}")}


def _amount(value, label, row_number) -> Decimal:
	text = str(value if value is not None else "").replace(",", "").strip()
	if not text:
		return Decimal("0.00")
	try:
		return dec(Decimal(text))
	except (InvalidOperation, ValueError):
		frappe.throw(_("Row {0}: {1} is not a number: {2}").format(row_number, label, value))


def _getter(cells, mapping):
	return lambda field: cells.get(mapping[field]) if mapping.get(field) else None


def parse_report(content, filename: str, mapping: dict) -> list[dict]:
	"""Unknown layouts are refused with the reason, never guessed at."""
	table = read_table(content, filename)
	start = _header_row(table)
	headers = [str(h or "").strip() for h in table[start]]
	missing = [col for col in mapping.values() if col and col not in headers]
	if missing:
		frappe.throw(_("The report has no column: {0}").format(", ".join(missing)))
	if "gross_amount" not in mapping:
		frappe.throw(_("Map the gross amount column."))
	if not (mapping.get("order_id") or mapping.get("order_reference_id")):
		frappe.throw(_("Map the order id or the order reference column."))

	rows = []
	for number, raw in enumerate(table[start + 1 :], start=start + 2):
		cells = dict(zip(headers, raw, strict=False))
		get = _getter(cells, mapping)
		gross = _amount(get("gross_amount"), mapping["gross_amount"], number)
		fee = _amount(get("fee"), "fee", number)
		vat = _amount(get("fee_vat"), "fee VAT", number)
		net = _amount(get("net_amount"), "net", number)
		kind = str(get("transaction_type") or "").strip().lower()
		is_refund = "refund" in kind or gross < 0
		row = {
			"line_type": "Refund" if is_refund else "Sale",
			"order_id": str(get("order_id") or "").strip() or None,
			"order_reference_id": str(get("order_reference_id") or "").strip() or None,
			"capture_id": str(get("capture_id") or "").strip() or None,
			"refund_id": str(get("refund_id") or "").strip() or None,
			"gross_amount": float(abs(gross)),
			"fee": float(fee),
			"fee_vat": float(vat),
			"net_amount": float(net),
			"transaction_date": str(get("transaction_date") or "").strip() or None,
			"source_row": number,
			"match_status": "Pending",
		}
		if not (row["order_id"] or row["order_reference_id"]):
			frappe.throw(_("Row {0}: no order id or reference.").format(number))
		fields = json.dumps([row[k] for k in ("line_type", "order_id", "order_reference_id", "capture_id", "refund_id", "gross_amount")])
		row["row_fingerprint"] = hashlib.sha256(fields.encode()).hexdigest()
		rows.append(row)
	if not rows:
		frappe.throw(_("The report has no rows."))
	return rows


@frappe.whitelist()
def preview_report(file_url: str, settlement_format: str | None = None):
	_only_finance()
	content, filename = _file_content(file_url)
	table = read_table(content, filename)
	start = _header_row(table)
	result = {"headers": [str(h or "").strip() for h in table[start]], "sample": table[start + 1 : start + 6]}
	if settlement_format:
		rows = parse_report(content, filename, mapping_from_format(settlement_format))
		result.update(row_count=len(rows), totals=_totals(rows))
	return result


def _totals(rows) -> dict:
	sales = sum(dec(r["gross_amount"]) for r in rows if r["line_type"] == "Sale")
	refunds = sum(dec(r["gross_amount"]) for r in rows if r["line_type"] == "Refund")
	fees = sum(dec(r["fee"]) for r in rows)
	vat = sum(dec(r["fee_vat"]) for r in rows)
	return {
		"gross_sales": float(sales),
		"refunds": float(refunds),
		"fees": float(fees),
		"fee_vat": float(vat),
		"net_payable": float(dec(sales) - dec(refunds) - dec(fees) - dec(vat)),
	}


@frappe.whitelist(methods=["POST"])
def import_report(batch: str, settlement_format: str, file_url: str):
	_only_finance()
	doc = frappe.get_doc(BATCH_DOCTYPE, batch)
	if doc.status != "Draft" or doc.lines:
		frappe.throw(_("This batch already has a report. Start a new batch."))
	content, filename = _file_content(file_url)
	file_hash = hashlib.sha256(content if isinstance(content, bytes) else content.encode()).hexdigest()
	repeat = frappe.db.get_value(
		BATCH_DOCTYPE, {"company": doc.company, "file_hash": file_hash, "name": ["!=", doc.name]}, "name"
	)
	if repeat:
		frappe.throw(_("This report was already imported in {0}.").format(repeat), title=_("Duplicate report"))
	rows = parse_report(content, filename, mapping_from_format(settlement_format))
	doc.settlement_format = settlement_format
	doc.source_file = file_url
	doc.file_hash = file_hash
	doc.imported_at = now_datetime()
	doc.imported_by = frappe.session.user
	for row in rows:
		doc.append("lines", row)
	doc.update(_totals(rows))
	doc.save()
	return reconcile(doc.name)


def _find_payment(line):
	if line.order_id:
		found = frappe.db.get_value(PAYMENT_DOCTYPE, {"order_id": line.order_id}, "name")
		if found:
			return found
	if line.order_reference_id:
		return frappe.db.get_value(PAYMENT_DOCTYPE, {"merchant_reference": line.order_reference_id}, "name")
	return None


def _check_line(line, batch_name, company) -> str | None:
	"""The reason a line needs a person, or None when it agrees with our records."""
	duplicate = frappe.db.sql(
		"""select parent from `tabTamara Settlement Line`
		where row_fingerprint=%s and parent!=%s limit 1""",
		(line.row_fingerprint, batch_name),
	)
	if duplicate:
		return f"Duplicate of a line in {duplicate[0][0]}"
	name = _find_payment(line)
	line.tamara_payment = name
	if not name:
		return "Unknown reference"
	tp = frappe.db.get_value(
		PAYMENT_DOCTYPE, name, ["company", "captured_amount", "refunded_amount", "payment_entry", "settled_in_invoice"], as_dict=True
	)
	if tp.company != company:
		return "Order of another company"
	if line.line_type == "Sale":
		if flt(tp.captured_amount) <= 0:
			return "Missing order: not captured in ERPNext"
		if dec(line.gross_amount) != dec(tp.captured_amount):
			return f"Wrong amount: ERPNext has {flt(tp.captured_amount, 2)}"
		if not (tp.payment_entry or tp.settled_in_invoice):
			return "Captured but not posted in ERPNext"
	else:
		rows = frappe.get_all("Tamara Payment Refund", filters={"parent": name, "state": "Succeeded"}, fields=["refund_id", "amount"])
		match = next((r for r in rows if line.refund_id and r.refund_id == line.refund_id), None) or next(
			(r for r in rows if dec(r.amount) == dec(line.gross_amount)), None
		)
		if not match:
			return "Unexpected refund: not in ERPNext"
	if line.net_amount:
		expected = dec(line.gross_amount) - dec(line.fee) - dec(line.fee_vat)
		signed = -dec(line.gross_amount) - dec(line.fee) - dec(line.fee_vat)
		if dec(line.net_amount) not in (expected, signed):
			return "Fees variance: gross less fees is not the net"
	return None


def _find_bank_credit(doc, settings_account):
	bank_gl = settings_account.get("settlement_bank_account")
	if not bank_gl:
		return None, "No settlement bank account for this company"
	bank_accounts = frappe.get_all("Bank Account", filters={"account": bank_gl, "company": doc.company}, pluck="name")
	if not bank_accounts:
		return None, "No Bank Account uses the settlement account"
	filters = {
		"bank_account": ["in", bank_accounts],
		"docstatus": 1,
		"deposit": flt(doc.net_payable, 2),
		"allocated_amount": 0,
	}
	if doc.period_to:
		filters["date"] = ["between", [doc.period_from or doc.period_to, add_days(doc.period_to, BANK_MATCH_DAYS)]]
	credits = frappe.get_all("Bank Transaction", filters=filters, pluck="name")
	if len(credits) == 1:
		return credits[0], None
	if credits:
		return None, "Several bank credits have this amount"
	return None, "Unmatched: no bank credit has this amount"


@frappe.whitelist(methods=["POST"])
def reconcile(batch: str):
	"""Our records, the statement and the bank. Nothing is settled by guessing: Needs Review stays."""
	_only_finance()
	doc = frappe.get_doc(BATCH_DOCTYPE, batch)
	if doc.status in ("Posted", "Closed"):
		frappe.throw(_("This batch is already posted."))
	seen = set()
	for line in doc.lines:
		if line.match_status == "Accepted":
			continue
		reason = "Report duplicate" if line.row_fingerprint in seen else _check_line(line, doc.name, doc.company)
		seen.add(line.row_fingerprint)
		line.difference_reason = reason
		line.match_status = "Needs Review" if reason else "Matched"
	account = account_for(doc.company)
	transaction, problem = _find_bank_credit(doc, account)
	doc.bank_transaction = transaction
	doc.bank_received = flt(doc.net_payable, 2) if transaction else 0
	doc.difference = flt(dec(doc.net_payable) - dec(doc.bank_received), 2)
	open_lines = [l for l in doc.lines if l.match_status == "Needs Review"]
	doc.status = "Reconciled" if not open_lines and transaction else "Needs Review"
	doc.save()
	return {
		"status": doc.status,
		"open_lines": len(open_lines),
		"bank_transaction": transaction,
		"bank_problem": problem,
		"difference": doc.difference,
	}


@frappe.whitelist(methods=["POST"])
def accept_line(batch: str, line: str, note: str):
	"""A reviewer accepts a difference by name, with the reason on record."""
	_only_finance()
	if not (note or "").strip():
		frappe.throw(_("Give the reason for accepting this difference."))
	doc = frappe.get_doc(BATCH_DOCTYPE, batch)
	if doc.status in ("Posted", "Closed"):
		frappe.throw(_("This batch is already posted."))
	row = next((r for r in doc.lines if r.name == line), None)
	if not row:
		frappe.throw(_("No such line."))
	row.match_status = "Accepted"
	row.difference_reason = f"{row.difference_reason or ''} | {note} ({frappe.session.user})"[:140]
	doc.reviewed_by = frappe.session.user
	doc.save()
	doc.add_comment("Info", _("Line {0} accepted: {1}").format(row.source_row, note))
	return reconcile(batch)


def build_entries(doc) -> list[dict]:
	account = account_for(doc.company)
	if account.doctype == "Tamara Settings":
		frappe.throw(_("Add a Merchant Account row for {0} with its settlement accounts.").format(doc.company))
	clearing = account.tamara_clearing_account
	if not (clearing and account.settlement_bank_account):
		frappe.throw(_("Set the clearing and settlement bank accounts for {0}.").format(doc.company))
	fees, vat = dec(doc.fees), dec(doc.fee_vat)
	if fees and not account.tamara_fees_account:
		frappe.throw(_("Set the Tamara fees account for {0}.").format(doc.company))
	if vat and not account.fees_vat_account:
		frappe.throw(_("Set the fees VAT account for {0}.").format(doc.company))
	receivable = dec(doc.gross_sales) - dec(doc.refunds) + dec(doc.adjustments)
	bank = dec(doc.net_payable) + dec(doc.adjustments)
	entries = [{"account": account.settlement_bank_account, "debit": float(bank), "credit": 0.0}]
	if fees:
		entries.append({"account": account.tamara_fees_account, "debit": float(fees), "credit": 0.0})
	if vat:
		entries.append({"account": account.fees_vat_account, "debit": float(vat), "credit": 0.0})
	entries.append({"account": clearing, "debit": 0.0, "credit": float(receivable)})
	if dec(sum(e["debit"] for e in entries)) != dec(sum(e["credit"] for e in entries)):
		frappe.throw(_("The statement does not balance: bank, fees and VAT do not add up to {0}.").format(receivable))
	return entries


@frappe.whitelist()
def preview_entries(batch: str):
	_only_finance()
	return build_entries(frappe.get_doc(BATCH_DOCTYPE, batch))


@frappe.whitelist(methods=["POST"])
def post_settlement(batch: str):
	"""A standard Journal Entry, after a finance user has seen the preview."""
	_only_finance()
	frappe.db.get_value(BATCH_DOCTYPE, batch, "name", for_update=True)
	doc = frappe.get_doc(BATCH_DOCTYPE, batch)
	if doc.journal_entry:
		return doc.journal_entry
	if doc.status != "Reconciled":
		frappe.throw(_("Only a reconciled batch can be posted. It is {0}.").format(doc.status))
	entry = frappe.get_doc(
		{
			"doctype": "Journal Entry",
			"voucher_type": "Bank Entry",
			"company": doc.company,
			"posting_date": frappe.utils.nowdate(),
			"cheque_no": doc.statement_reference,
			"cheque_date": doc.period_to or frappe.utils.nowdate(),
			"user_remark": _("Tamara settlement {0} ({1})").format(doc.statement_reference, doc.name),
			"accounts": [
				{
					"account": row["account"],
					"debit_in_account_currency": row["debit"],
					"credit_in_account_currency": row["credit"],
				}
				for row in build_entries(doc)
			],
		}
	).insert()
	entry.submit()
	doc.journal_entry = entry.name
	doc.status = "Posted"
	doc.reviewed_by = frappe.session.user
	doc.save()
	return entry.name


@frappe.whitelist(methods=["POST"])
def close_batch(batch: str):
	_only_finance()
	doc = frappe.get_doc(BATCH_DOCTYPE, batch)
	if doc.status != "Posted":
		frappe.throw(_("Only a posted batch can be closed."))
	doc.status = "Closed"
	doc.closed_at = now_datetime()
	doc.save()
	return doc.status


@frappe.whitelist(methods=["POST"])
def reverse_settlement(batch: str):
	"""Undo by a reversing document: submitted entries are never removed."""
	_only_finance()
	doc = frappe.get_doc(BATCH_DOCTYPE, batch)
	if not doc.journal_entry or doc.reversal_entry:
		frappe.throw(_("Nothing to reverse on this batch."))
	from erpnext.accounts.doctype.journal_entry.mapper import make_reverse_journal_entry

	reversal = make_reverse_journal_entry(doc.journal_entry)
	reversal.posting_date = frappe.utils.nowdate()
	reversal.cheque_no = doc.statement_reference
	reversal.cheque_date = frappe.utils.nowdate()
	reversal.insert()
	reversal.submit()
	doc.reversal_entry = reversal.name
	doc.status = "Reversed"
	doc.save()
	return reversal.name
