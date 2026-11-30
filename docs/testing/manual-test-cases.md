# FinCore — Manual Test Cases

## Prerequisites

1. Docker running: `docker compose up -d` (Postgres, Redis, Kafka, Kafka UI)
2. Ledger Service: `gradle :ledger-service:bootRun` (port 9090)
3. Payment Service: `gradle :payment-service:bootRun` (port 9091)
4. Metrics Projection: `gradle :metrics-projection:bootRun` (port 9095)
5. Checkout BFF: `gradle :checkout-bff:bootRun` (port 8089)
6. Storefront: `cd storefront-web && npm run dev` (port 5173)

## Port Map

| Service             | Port | Role                        |
|---------------------|------|-----------------------------|
| Postgres            | 5432 | Database                    |
| Redis               | 6379 | Session/cache               |
| Kafka               | 9092 | Event backbone              |
| Kafka UI            | 8088 | Kafka topic browser         |
| Ledger Service      | 9090 | Double-entry ledger         |
| Payment Service     | 9091 | Payment state machine       |
| Metrics Projection  | 9095 | Rollup tables for dashboard |
| Checkout BFF        | 8089 | Public API gateway          |
| Storefront (Vite)   | 5173 | React frontend (dev)        |

## Test Cards

| Card Number           | Behavior                 |
|------------------------|--------------------------|
| `4242 4242 4242 4242` | Success (CAPTURED)        |
| `4000 0000 0000 0002` | Decline (generic_decline) |

---

## Part 1 — Storefront UI Tests (browser at `http://127.0.0.1:5173`)

### TC-01: Catalogue loads and displays products

| Step | Action | Expected |
|------|--------|----------|
| 1 | Open `http://127.0.0.1:5173/` | Hero section visible: "The payment platform built for builders" |
| 2 | Scroll down | 7 product cards in a grid, each with name, tagline, price, and "Add to cart" button |
| 3 | Verify prices | "Enterprise Processing" = $499.00, "Wallet Top-up $25" = $25.00, "Instant Transfer" = $4.99, "Developer Plan" = $29.00 |
| 4 | Check badges | "Enterprise Processing" has a "Popular" badge, "Instant Transfer" has a "New" badge |

### TC-02: Category filter works

| Step | Action | Expected |
|------|--------|----------|
| 1 | Click **"Payment Processing"** tab | Only 2 cards: "Enterprise Processing" and "Fraud Shield" |
| 2 | Click **"Digital Wallet"** | Only 3 cards: "Wallet Top-up $25", "Wallet Top-up $100", "Instant Transfer" |
| 3 | Click **"Plans & Billing"** | Only 2 cards: "Developer Plan", "Scale Plan" |
| 4 | Click **"All"** | All 7 cards visible again |

### TC-03: Add to cart (button feedback)

| Step | Action | Expected |
|------|--------|----------|
| 1 | Click "Add to cart" on any product | Button turns green, text changes to "Added" for ~1 second, then reverts |
| 2 | Check the cart icon in the header | Badge appears showing "1" |
| 3 | Click "Add to cart" on the same product again | Cart badge changes to "2" |
| 4 | Click "Add to cart" on a different product | Cart badge changes to "3" |

### TC-04: Cart page — view, quantity, remove

| Step | Action | Expected |
|------|--------|----------|
| 1 | Click the cart icon in the header | Navigates to `/cart`, shows items with product icon, name, unit price, quantity stepper, line total, and remove (X) button |
| 2 | Click the **+** button on an item | Quantity increases by 1, line total updates |
| 3 | Click the **-** button until quantity is 0 | Item is removed from the cart |
| 4 | Click the **X** on an item | Item is removed |
| 5 | Verify the **Total** at the bottom | Matches the sum of all line totals |

### TC-05: Empty cart state

| Step | Action | Expected |
|------|--------|----------|
| 1 | Remove all items from the cart (or go to `/cart` with nothing added) | Shows "Your cart is empty" with a shopping bag icon and "Browse products" link |
| 2 | Click "Browse products" | Navigates back to `/` |

### TC-06: Cart persists across page reload

| Step | Action | Expected |
|------|--------|----------|
| 1 | Add 2 items to the cart | Cart badge shows count |
| 2 | Hard-refresh the page (Cmd+Shift+R) | Cart badge still shows the same count |
| 3 | Navigate to `/cart` | Same items and quantities are there |

### TC-07: Checkout — happy path (success card)

| Step | Action | Expected |
|------|--------|----------|
| 1 | Add "Wallet Top-up $25" to cart, go to `/cart`, click "Continue to checkout" | Button shows "Creating session...", then navigates to `/checkout/{sessionId}` |
| 2 | On checkout page | Shows: live dark card preview (with dots), yellow test-card notice, card form (number, expiry, CVV), order summary sidebar with "Wallet Top-up $25" and "$25.00" |
| 3 | Type `4242424242424242` in card number | Auto-formats to `4242 4242 4242 4242`, card preview updates with the number, brand shows "Visa" |
| 4 | Type `1228` in expiry | Auto-formats to `12/28`, card preview shows "12/28" |
| 5 | Type `123` in CVV | Accepted (3 digits) |
| 6 | Click **"Pay $25.00"** | Button changes to "Processing...", becomes disabled. After 1-2 seconds, navigates to `/result/{sessionId}` |
| 7 | Result page | Green animated checkmark, "Payment succeeded", receipt card showing: Order = "1x Wallet Top-up $25", Amount = "$25.00", Payment ID = a UUID. "Back to dashboard" link visible |

### TC-08: Checkout — declined card

| Step | Action | Expected |
|------|--------|----------|
| 1 | Add any product, go through to checkout | Checkout page loads |
| 2 | Enter card: `4000 0000 0000 0002`, expiry: `12/28`, CVV: `123` | Card preview shows the number, brand shows "Visa" |
| 3 | Click Pay | Navigates to result page |
| 4 | Result page | Red animated X, "Payment failed", reason: "generic_decline", two buttons: "Try again" and "Back to dashboard" |

### TC-09: Checkout — "Try again" after failure

| Step | Action | Expected |
|------|--------|----------|
| 1 | After TC-08 (failed payment), click **"Try again"** | Goes back to `/checkout/{same sessionId}` |
| 2 | Enter success card `4242 4242 4242 4242`, expiry `12/28`, CVV `123` | Form fills normally |
| 3 | Click Pay | Navigates to result, shows success. Same session = same idempotency key |

### TC-10: Checkout — form validation (empty fields)

| Step | Action | Expected |
|------|--------|----------|
| 1 | On checkout page, click **Pay** without entering anything | Red validation messages: "Card number must be 13-19 digits", "Expiry must be MM/YY", "CVV must be 3-4 digits". No network request fires |

### TC-11: Checkout — form validation (invalid card number / Luhn)

| Step | Action | Expected |
|------|--------|----------|
| 1 | Enter card `1234 5678 9012 3456` (fails Luhn), expiry `12/28`, CVV `123` | Click Pay — validation error: "Card number is invalid" |
| 2 | Enter card `123` (too short) | Validation error: "Card number must be 13-19 digits" |

### TC-12: Checkout — form validation (invalid expiry)

| Step | Action | Expected |
|------|--------|----------|
| 1 | Enter valid card, expiry `13/28` (invalid month), CVV `123` | Validation error: "Expiry must be MM/YY" |
| 2 | Enter expiry `AB/CD` | Same validation error |

### TC-13: Checkout — form validation (invalid CVV)

| Step | Action | Expected |
|------|--------|----------|
| 1 | Enter valid card, valid expiry, CVV `12` (too short) | Validation error: "CVV must be 3-4 digits" |
| 2 | Type letters in CVV field | Only digits are accepted (non-digits stripped on input) |

### TC-14: Double-submit protection (same session)

| Step | Action | Expected |
|------|--------|----------|
| 1 | Complete a successful payment (TC-07) | Success on result page |
| 2 | Browser back button to `/checkout/{same sessionId}` | Checkout page loads again |
| 3 | Enter card details and click Pay again | Returns same successful result — no second payment. Same payment ID on result page |

### TC-15: Dark mode toggle

| Step | Action | Expected |
|------|--------|----------|
| 1 | Click the **moon icon** (top right of header) | Entire UI switches to dark mode. Icon changes to a sun |
| 2 | Click the **sun icon** | Switches back to light mode |
| 3 | Set dark mode, then refresh | Dark mode persists (saved in localStorage) |

### TC-16: "Back to cart" link on checkout

| Step | Action | Expected |
|------|--------|----------|
| 1 | On checkout page, click "Back to cart" (top left) | Navigates to `/cart` |

### TC-17: Direct URL navigation to non-existent session

| Step | Action | Expected |
|------|--------|----------|
| 1 | Navigate to `http://127.0.0.1:5173/checkout/fake-session-id` | Checkout page loads, order summary shows loading skeleton (no crash). Paying would show an error |
| 2 | Navigate to `http://127.0.0.1:5173/result/fake-session-id` | Spinner briefly, then "Could not load session" error with red X |

---

## Part 2 — Admin Dashboard UI Tests (browser at `http://127.0.0.1:5173/admin.html`)

### TC-18: Admin gate — login required

| Step | Action | Expected |
|------|--------|----------|
| 1 | Open `http://127.0.0.1:5173/admin.html` | Login form: "Admin Console", token input, "Enter" button (disabled when empty) |
| 2 | Type `dev-admin-token` and click Enter | Dashboard loads |

### TC-19: Admin gate — wrong token

| Step | Action | Expected |
|------|--------|----------|
| 1 | Enter `wrong-token` and click Enter | Shows "Invalid admin token. Refresh and try again." |

### TC-20: Admin dashboard — KPI cards

| Step | Action | Expected |
|------|--------|----------|
| 1 | Log in with `dev-admin-token` | 4 KPI cards: "Total Payments", "Volume", "Success Rate", "Declined" |
| 2 | If payments were made in storefront | Cards show real numbers (e.g. Total=3, Volume=$75.00, Success Rate=66.7%, Declined=1) |
| 3 | If no payments yet | Cards show 0, $0.00, —, 0 |

### TC-21: Admin dashboard — timeseries chart

| Step | Action | Expected |
|------|--------|----------|
| 1 | Look at "Payment Volume" section | Bar chart showing payment counts by hour |
| 2 | Click **24h / 7d / 30d** range buttons | Chart range changes, bars update |
| 3 | If no data for the range | Shows "No data for this range" |

### TC-22: Admin dashboard — top decline reasons

| Step | Action | Expected |
|------|--------|----------|
| 1 | Look at "Top Decline Reasons" | If decline card was used (TC-08), shows `generic_decline` with count badge |
| 2 | If no declines yet | Shows "No declines recorded" |

### TC-23: Admin dashboard — ledger integrity

| Step | Action | Expected |
|------|--------|----------|
| 1 | Look at "Ledger Integrity" section | Green checkmark, "All balances consistent", "4 accounts checked" |
| 2 | After making payments | Account count may increase; status remains green/healthy |

### TC-24: Admin dashboard — auto-refresh

| Step | Action | Expected |
|------|--------|----------|
| 1 | Leave admin open, make a payment in storefront (another tab) | Wait ~30 seconds — KPI cards and chart update automatically |

### TC-25: Admin token persistence

| Step | Action | Expected |
|------|--------|----------|
| 1 | Log into admin, close the tab | — |
| 2 | Reopen `http://127.0.0.1:5173/admin.html` | Dashboard loads directly — no login prompt |
| 3 | DevTools > Application > Local Storage > delete `fincore-admin-token`, refresh | Login gate appears again |

---

## Part 3 — Postman-Only Test Cases

> These test things the UI cannot reach: internal services, validation error shapes, direct
> ledger writes, and idempotency at the service level.
> Import the collections from `docs/testing/postman/`.

### Checkout BFF (port 8089)

| ID    | Test                              | Method | URL                                                              | Expected |
|-------|-----------------------------------|--------|------------------------------------------------------------------|----------|
| PC-01 | Zero amount                       | POST   | `/v1/checkout/sessions`                                          | `400`    |
| PC-02 | Missing currency                  | POST   | `/v1/checkout/sessions`                                          | `400`    |
| PC-03 | Missing card number on pay        | POST   | `/v1/checkout/sessions/{id}/pay`                                 | `400`    |
| PC-04 | Admin overview — no token         | GET    | `/v1/admin/overview`                                             | `401`    |
| PC-05 | Admin overview — wrong token      | GET    | `/v1/admin/overview`                                             | `401`    |
| PC-06 | Invalid metric name               | GET    | `/v1/admin/metrics/timeseries?metric=credit_card_numbers&...`    | `400`    |
| PC-07 | Range > 31 days                   | GET    | `/v1/admin/metrics/timeseries?metric=payment_count&...`          | `400`    |

### Ledger Service (port 9090)

| ID    | Test                              | Method | URL                                              | Expected                                                          |
|-------|-----------------------------------|--------|--------------------------------------------------|-------------------------------------------------------------------|
| PC-08 | Create custom account             | POST   | `/v1/accounts`                                   | `201` with `id`, `accountRef`, `accountType`, `currency`, `createdAt` |
| PC-09 | Get seeded account balance        | GET    | `/v1/accounts/ASSET:PROCESSOR_CLEARING/balance`   | `200` with `balance`, `currency`                                  |
| PC-10 | Post balanced transaction         | POST   | `/v1/transactions`                               | `201` with `id`, `reference`, `createdAt`                         |
| PC-11 | Post UNBALANCED transaction       | POST   | `/v1/transactions`                               | `500`/`400` — DB trigger rejects                                  |
| PC-12 | Duplicate reference               | POST   | `/v1/transactions`                               | Error — duplicate rejected                                        |
| PC-13 | Verify balances changed           | GET    | `/v1/accounts/.../balance` (x2)                  | Balances increased by posted amount                               |
| PC-14 | Ledger integrity check            | GET    | `/v1/integrity/balances`                         | `healthy: true`, `driftedAccounts: []`                            |

### Payment Service (port 9091)

| ID    | Test                              | Method | URL                            | Expected                                                       |
|-------|-----------------------------------|--------|--------------------------------|----------------------------------------------------------------|
| PC-15 | Create payment — success card     | POST   | `/v1/payments`                 | `201`, `status: "CAPTURED"`                                    |
| PC-16 | Create payment — decline card     | POST   | `/v1/payments`                 | `201`, `status: "DECLINED"`, `declineReason: "generic_decline"` |
| PC-17 | Replay same Idempotency-Key       | POST   | `/v1/payments`                 | Same `id` as PC-15 — no new payment                            |
| PC-18 | Get payment by ID                 | GET    | `/v1/payments/{paymentId}`     | `200` — same payment                                           |
| PC-19 | Missing Idempotency-Key header    | POST   | `/v1/payments`                 | `400`                                                          |

### Metrics Projection (port 9095)

| ID    | Test                              | Method | URL                                               | Expected                                 |
|-------|-----------------------------------|--------|---------------------------------------------------|------------------------------------------|
| PC-20 | Payment summary                   | GET    | `/metrics/payments/summary?from=...&to=...`       | `200` with `byStatus`, `topDeclines`     |
| PC-21 | Payment timeseries                | GET    | `/metrics/payments/timeseries?from=...&to=...`    | `200` — array of hourly buckets          |
| PC-22 | Invalid range (> 31 days)         | GET    | `/metrics/payments/summary?from=...&to=...`       | `400`                                    |

---

## Summary

| Category       | Count          | Where                          |
|----------------|----------------|--------------------------------|
| Storefront UI  | TC-01 to TC-17 | Browser at `:5173`             |
| Admin UI       | TC-18 to TC-25 | Browser at `:5173/admin.html`  |
| Postman only   | PC-01 to PC-22 | Postman / cURL                 |
| **Total**      | **47**         |                                |
