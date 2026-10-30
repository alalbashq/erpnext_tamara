### Tamara

Tamara buy-now-pay-later payments for ERPNext and the MYSYS POS counter: in-store QR and SMS, an
online checkout API, Payment Entries, refunds, signed webhooks, and a Tamara Reconciliation report.

Endpoints follow the project's integration spec and Tamara's official SDK. Until the sandbox has
confirmed them, treat these as assumptions:

- `GET /orders/{id}` (Tamara's own SDK uses `/merchants/orders/{id}`).
- Mobile numbers sent as `5XXXXXXXX` (`local_mobile` in `payments/utils.py`).
- `GET /merchants/orders/reference-id/{ref}`, used to recover an order after a dropped answer.
- The `orderId` parameter on return URLs.

Not built yet, because they need Tamara's real schema or files: online eligibility pre-check,
`risk_assessment` on online checkouts, and importing settlement reports.

### Installation

```bash
bench pip install -e apps/tamara
printf '\ntamara\n' >> sites/apps.txt
bench --site <site> install-app tamara
bench build --app tamara
bench restart
```

### Setup (Tamara Settings)

1. Enter the API Token and Notification Token from Tamara, and keep the environment on Sandbox.
   A company with its own Tamara account gets a row under Merchant Accounts.
   Set the QR Platform Tamara gave you, and store codes per POS Profile.
2. Choose a Mode of Payment whose account per company is a clearing account for money due from Tamara.
3. Press **Register webhook** (needs an HTTPS site), then **Test connection**.

### Before going live

The automated tests use a fake Tamara. Run these on the sandbox, because the fake cannot prove them:

- In-store session: the SMS arrives, the QR opens the checkout, and the payment reaches Paid in ERPNext.
- A real webhook reaches the site and appears in Tamara Webhook Log as Processed.
- Capture is accepted with the lines ERPNext sends, including VAT and a discount.
- Partial and full refunds, void of an open session, cancel of an uncaptured order.

Then ask Tamara for production credentials and switch the environment to Production.

### License

mit
