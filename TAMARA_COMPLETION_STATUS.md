# Tamara: completion status

Reviewed 2026-10-30. Test levels are kept apart on purpose:

- **Mock**: our logic against `tests/fake_tamara.py`, written from the spec and Tamara's SDK.
- **Local**: real MariaDB 10.6, real Redis, real RQ worker, real Frappe HTTP stack. Tamara is still the fake.
- **Sandbox**: Tamara's real API. **Nothing has run at this level**: there are no keys yet.

| Requirement | Current | Test | Result | Blocker |
|---|---|---|---|---|
| Split tender, off by default | Per account. Amount decided on the server. Tenders must equal the total | Mock + Local DB | PASS | Tamara must allow partial amounts |
| Split: return on a split sale | Refund capped at Tamara's part | Mock | PASS | |
| Split: POS screen | Sends Tamara's part as the amount | Typecheck only | NOT RUN | POS runtime below |
| One accounting effect, 2 processes | Row lock on the payment | Local, 2 OS processes, 5+5 runs | PASS | |
| Paid / ERP Posting Pending | Separate state, backoff, manual retry | Mock + Local scheduler | PASS | |
| Refund approvals | Company, POS Profile, role, amount. No self-approval. Checked on each step | Mock | PASS | |
| Refund merchant id and Unknown state | Committed before the call, no blind repeat | Mock | PASS | Tamara's real behaviour |
| Tamara Event, attempts, monitor, retry | Append-only from the app, backoff, Dead state | Mock + Local worker | PASS | |
| Webhook to queue to worker | Real HTTP, Redis, worker | Local | PASS | Real Tamara webhook |
| Forged, `alg=none`, wrong-account JWT | Refused | Local HTTP | PASS | |
| Accounts per company | Must belong to the company | Mock | PASS | |
| Settlement import | CSV and XLSX, explicit column mapping | Mock + Browser | PASS | Real report sample |
| Reconcile with ERP and bank | Differences stop at Needs Review | Mock | PASS | Real report sample |
| Journal Entry, reversal | Standard documents, preview, never twice | Local DB | PASS | |
| Seven review views | Run without error | Mock | PASS | Not checked by eye |
| Eligibility | From the SDK's schema, short timeout never refuses | Mock | PASS | Sandbox |
| Risk assessment | ERPNext's real data only | Mock | PASS | Field list from search snippets; Sandbox |
| Telecom and travel risk details | Refused as Requires Merchant Data | Mock | PASS | Merchant data |
| POS: logo, history, config | Built, typecheck, 156 existing tests pass | Typecheck + build | PASS | |
| POS: the dialog | Real component in Chrome against a stub bridge: QR, SMS, unverified, paid, cancel, refusal, history, RTL | Browser | PASS | Styles of the POS screen not loaded |
| POS: whole app | Real Electron and POS screen against the local site: full QR sale, and split SMS sale of 160 cash with 100 change and 40 Tamara. One invoice, right ledger, no second entry | Local | PASS | Tamara is the fake. Not run on Windows |
| POS: web counter | The bundle builds with Tamara in it. Not run in a browser, and not built into `public/primepos` | Build | PARTIAL | Run `npm run pos:web` |
| Windows installer | Not built: needs Windows or wine | | BLOCKED | Build machine |
| Mobile: the sheet | Real component in Chrome against a stub: QR, paid, Arabic, no untranslated text | Browser | PASS | |
| Mobile: whole app, APK | Not run: no Java on this server | | BLOCKED | Android build machine |
| Desk screens | Chrome against the local site: settings, payment, event monitor, both reports, QR to paid, SMS to cancel, settlement import, refund rejection | Browser | PASS | Tamara is the fake |
| ZATCA Phase 1 | Tax, totals and QR inputs unchanged by Tamara | Local | PASS | |
| ZATCA Phase 2 reporting | Not run | | BLOCKED | ZATCA onboarding |
| Sandbox E2E, all of it | Not run | | BLOCKED_EXTERNAL | See TAMARA_GO_LIVE_BLOCKERS.md |

## Bugs the real stack found that the fake did not

- `frappe.enqueue` keeps the keyword `event` for itself, so the worker failed and no event was processed.
- Control run with the payment lock removed: one of two processes failed with `TimestampMismatchError`.
  With the lock both succeed and one Payment Entry exists.

- The SMS countdown was placed in the QR part of the POS dialog and mobile sheet, so it never showed.
- Tamara Payment and Tamara Refund Request could be edited by hand by a System Manager. They are read-only now.

- An invoice submitted with its Tamara row kept reading Paid / ERP Posting Pending until the next sync.
- The till's device id relied on Electron's file system, which the web counter does not have.

## Known gaps

- Money is compared in `Decimal` on the server, and stored and sent in Frappe's float fields as ERPNext does.
- A signature that fails is refused but not stored, so a flood of forged calls cannot fill the table.
- Matching a bank credit reads Bank Transaction. Clearing it stays with ERPNext's Bank Reconciliation.
- Refunds at the counter stay in ERPNext, as with Tabby. There is no web-store checkout page, only its API.
- Widgets and Claims are not built: they are optional, and there is no storefront here for Widgets.
- Only SAR and AED, because amounts have two decimals here.
