### Tamara

Tamara buy-now-pay-later payments for ERPNext: in-store (SMS link + QR) from Sales Invoice and
Sales Order, online checkout API, automatic authorise and capture, Payment Entries and refunds.

Tamara's plugin route (Salla, Zid, Shopify, Woo…) does not cover ERPNext, so this app uses the
direct API. Endpoints follow Tamara's official SDK (github.com/tamara-solution/php-sdk).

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
