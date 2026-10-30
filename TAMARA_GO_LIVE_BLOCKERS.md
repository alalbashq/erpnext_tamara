# Tamara: what must come from outside

Production stays refused until **Approved for Production** is ticked in Tamara Settings.

From Tamara:

1. Sandbox API Token and Notification Token, per company with its own account.
2. QR, SMS and online enabled on each account, and the approved `platform` value for QR.
3. Store codes and the policy for `X-Device-Id`.
4. Whether a partial order amount (split payment) is allowed on the account.
5. Which online flags are on: auto-authorise, auto-capture.
6. Order limits per country and currency.
7. The webhook events the API accepts on the account, or registration from the Partners Portal.
8. A real settlement report sample, and any settlement API under contract.
9. The fee agreement and VAT documents.
10. The official logo file and its usage rules.
11. Production credentials, after Tamara verifies the sandbox tests.

To confirm on the sandbox, because the sources disagree or only suggest them:

- `GET /orders/{id}` (the spec) against `/merchants/orders/{id}` (Tamara's SDK).
- Void by query string (the spec) against a request body (the SDK).
- Mobile format `5XXXXXXXX` (`local_mobile`).
- `GET /merchants/orders/reference-id/{ref}`, used to recover a dropped answer.
- `orderId` on return URLs, and the real shape of `transactions` on an order.
- `risk_assessment` field names, which come from search snippets of the docs.
- `merchant_refund_id` being listed on refunds, and tax fields on SMS sessions.

From your side:

- ZATCA Phase 2 onboarding on a test environment.
- A Windows till for the POS at runtime, and a machine with Java for the Android build.
