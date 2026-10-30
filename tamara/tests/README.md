# Tamara tests

- `test_logic.py` — totals, statuses, mobile numbers, capture payload, webhook signature. No site needed:
  `cd sites && ../env/bin/python -m unittest tamara.tests.test_logic -v`
- `test_integration.py` — the lifecycle end to end (authorise, capture, accounting, void, refunds,
  timeouts, scheduler retries) against `fake_tamara.FakeTamara`, an in-memory Tamara API.
  No real keys or network are used.

The fake follows Tamara's official SDK, so it proves our flow, not Tamara's real behaviour. Run the
sandbox checklist in the README before going live.

- `test_completion.py` — split tender, posting recovery, refund approvals, events, settlement, online additions, ZATCA Phase 1.
- `mock_settlement_report.csv` — **Mock Sample**. Invented, and its columns are not Tamara's. These can only be
  confirmed from a real report: every column name, and how fees, VAT and refunds appear per row.

## Test site

Never run the integration tests on a live site. Use a throw-away SQLite site in its own `sites`
folder, created the way `mysys_tabby/tests/README.md` describes, with a SAR company, then:

```bash
$PY -m frappe.utils.bench_helper frappe --site tamara-test.localhost set-config allow_tests true
$PY -m frappe.utils.bench_helper frappe --site tamara-test.localhost run-tests --app tamara
```
