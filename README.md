### Tamara

Tamara buy-now-pay-later payments for ERPNext, the MYSYS POS counter and the mobile sales app: in-store QR
and SMS, an online checkout API, Payment Entries, refund approvals, an event log, settlement import and
reconciliation. Status and test evidence: `TAMARA_COMPLETION_STATUS.md`. External needs:
`TAMARA_GO_LIVE_BLOCKERS.md`. **Not ready for production until the sandbox tests pass.**

### Installation

```bash
bench pip install -e apps/tamara
printf '\ntamara\n' >> sites/apps.txt
bench --site <site> install-app tamara
bench build --app tamara
bench restart
```

### Setup

**Mode of Payment.** Create `Tamara`, with a clearing account per company. Add it to each POS Profile that offers it.

**Tamara Settings.**

1. Keep the environment on Sandbox. Enter the API and Notification Tokens.
2. A company with its own Tamara account gets a row under Merchant Accounts, with its clearing, fees,
   fees VAT and settlement bank accounts. Settlement posting needs that row.
3. Set the QR Platform from Tamara, and a store code per POS Profile under Stores.
4. Press **Register webhook** (needs HTTPS), then **Test connection**.
5. Leave Allow Split Payments off until Tamara confirms partial amounts.

**Refund approval.** Refunds Need Manager Approval is off by default: a refund goes out as soon as an allowed
user asks for it. Turn it on to use the rules below.

**Refund Rules.** One row per company, or per POS Profile. Up to Send Without Approval it goes at once, up to
Approver Limit the approver role decides, above it the escalation role. Nobody decides their own request.
Without a rule, managers may request and another manager approves.

**Settlement.** Create a Tamara Settlement Batch, attach the report, press Import Report and map its columns.
Differences stop at Needs Review. A reconciled batch shows the Journal Entry before posting.

### Migration and rollback

`bench migrate` creates the DocTypes and two custom fields on Sales Invoice and Sales Order. No existing
record changes. To roll back, disable Tamara in Tamara Settings: the POS and mobile screens hide it. Do not
uninstall once real payments exist. Accounting is undone by reversing documents, never by deleting.

### Before going live

The automated tests use a fake Tamara. Run these on the sandbox, because the fake cannot prove them:

- In-store session: the SMS arrives, the QR opens the checkout, and the payment reaches Paid in ERPNext.
- A real webhook reaches the site and appears in Tamara Webhook Log as Processed.
- Capture is accepted with the lines ERPNext sends, including VAT and a discount.
- Partial and full refunds, void of an open session, cancel of an uncaptured order.

Then ask Tamara for production credentials and switch the environment to Production.

### License

mit
