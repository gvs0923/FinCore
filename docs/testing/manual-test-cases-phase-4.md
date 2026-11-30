# FinCore — Manual Acceptance Tests Through Phase 4

Step-by-step local testing for checkout, risk-service, analyst review,
outage fallback, metrics, and financial correctness. Updated 2026-11-12.

This is a new acceptance guide; [the earlier manual cases](manual-test-cases.md)
remain unchanged. Use the earlier catalogue/cart/theme/form-validation cases
for visual regression, then use this guide for the current integrated flows.
Where older instructions disagree, use the ports and routes below.

## 1. Ground rules and prerequisites

- Local test environment only. Test cards and stub processor; no real money.
- These tests create payment/assessment history and expiring Redis state.
  Never delete ledger entries, flush Redis, truncate tables, rebuild metrics,
  or delete Docker volumes to prepare or clean up a test run.
- Run one tester at a time. Do not run Playwright and manual checkouts together.
- Before each independent integrated scenario, allow card/IP counters to expire.
  Wait at least 61 seconds with no payments or assessments using those keys.
  Waiting does not erase 30-day device baselines.
- Keep BFF running throughout a shopper scenario: its sessions are in memory.
  Restarting BFF loses session lookup, not durable payment history.
- Capture IDs and masked evidence; never capture PAN/CVV in logs or screenshots.
- Record PASS/FAIL/NOT RUN. This document is a procedure, not a claim that every
  manual scenario has been executed in this session.

### Startup

From the repository root:

```bash
docker-compose up -d
docker-compose ps
```

Run each service in its own terminal, only if it is not already running:

```bash
gradle :ledger-service:bootRun
gradle :risk-service:bootRun
gradle :payment-service:bootRun
gradle :metrics-projection:bootRun
gradle :notification-service:bootRun
gradle :checkout-bff:bootRun
```

From `storefront-web`:

```bash
npm ci
npm run dev
```

| Component | Local address/port |
|---|---|
| Storefront | `http://127.0.0.1:5173/` |
| Admin overview | `http://127.0.0.1:5173/admin` |
| Analyst queue | `http://127.0.0.1:5173/admin/risk` |
| Dev velocity harness | `http://127.0.0.1:5173/dev/risk` |
| BFF | `http://localhost:8089` |
| Ledger | `http://localhost:9090` |
| Payment | `http://localhost:9091` |
| Risk | `http://localhost:9096` |
| Metrics | `http://localhost:9095` |
| Kafka UI | `http://localhost:8088` |
| PostgreSQL / Redis / Kafka | 5432 / 6379 / 9092 |

The admin token is `dev-admin-token` unless `ADMIN_TOKEN` was overridden for
BFF. Internal service URLs are for local diagnostic requests only. The browser
must use the BFF for shopper and admin operations.

## 2. Postman setup and reusable request recipes

Import [FinCore-Risk.postman.json](../../FinCore-Risk.postman.json). Its
`riskUrl` defaults to `http://localhost:9096`. Run its folders in order with
Collection Runner, one iteration and no delay.

For the integrated cases below, create a separate Postman folder with these
variables. Do not assume the older checkout collection has the correct URLs:
it currently contains historical `9092` URLs; **9092 is Kafka, not the BFF**.

| Variable | Value |
|---|---|
| `bffUrl` | `http://localhost:8089` |
| `riskUrl` | `http://localhost:9096` |
| `adminToken` | Your local BFF admin token |
| `sessionId` | Copy from the latest create-session response |
| `paymentId` | Copy from the session response or Query A below |
| `deviceId` | A new UUID for an independent scenario; reuse only when instructed |

For a new UUID, use Postman's `{{$guid}}` generator and save the generated
value when a scenario requires device reuse. Never reuse a resolved session
for a new scenario.

### Recipe S — create a shopper session

`POST {{bffUrl}}/v1/checkout/sessions`, header `Content-Type: application/json`:

```json
{
  "amount": 5000,
  "currency": "USD",
  "description": "Manual Phase 4 acceptance"
}
```

Expected: HTTP 201. Save `sessionId`. Change amount only as instructed by the
scenario. Amounts are minor units: 5000 = USD 50.00.

### Recipe P — pay that session

`POST {{bffUrl}}/v1/checkout/sessions/{{sessionId}}/pay`, JSON header and:

```json
{
  "cardNumber": "4242424242424242",
  "cardBrand": "VISA",
  "cardLast4": "4242",
  "deviceId": "{{deviceId}}",
  "context": { "country": "US", "timezone": "UTC" }
}
```

This is a test PAN. For processor decline use test PAN `4000000000000002`
and `cardLast4: "0002"`. Expiry/CVV are browser validation inputs, not required
in this API body. Set `Accept-Language: en-US` consistently unless testing drift.

Do not supply a shopper `Idempotency-Key`: BFF owns one stable key per session.

### Recipe G — read shopper status

`GET {{bffUrl}}/v1/checkout/sessions/{{sessionId}}`.

Expected: HTTP 200, with status `OPEN`, `PROCESSING`, `REVIEW`, `SUCCEEDED`, or
`FAILED` as appropriate. Capture may be reported before its asynchronous
ledger projection exists; poll the ledger checks rather than assuming both
commit at the same instant.

### Recipe Q — read the public analyst queue

`GET {{bffUrl}}/v1/admin/risk/queue`, header:

```text
X-Admin-Token: {{adminToken}}
```

### Recipe R — resolve a real payment

`POST {{bffUrl}}/v1/admin/risk/{{paymentId}}/resolve?action=approve`, with admin
header. Substitute `reject` when instructed. The URL uses **paymentId**, not
sessionId. Never resolve integrated payments directly through the risk
service's history-marker endpoint.

## 3. Read-only financial verification

Open a local SQL session:

```bash
docker exec -it fincore-postgres-1 psql -U fincore -d fincore
```

Replace the example UUID when setting the variable:

```sql
\set sid '11111111-1111-4111-8111-111111111111'
```

### Query A — payment and idempotency identity for the session

```sql
SELECT id, merchant_ref, idempotency_key, status, decline_reason, ledger_ref
FROM payments
WHERE merchant_ref = 'checkout-' || :'sid';
```

Expected: exactly one payment row after a submitted attempt. Save its `id` as
`paymentId`. A failed shopper session may not expose a payment ID itself.

### Query B — payment-scoped counts (not global database totals)

```sql
WITH selected AS (
  SELECT * FROM payments WHERE merchant_ref = 'checkout-' || :'sid'
), journals AS (
  SELECT t.id FROM ledger_transactions t
  JOIN selected p ON t.reference = 'payment:' || p.id
)
SELECT
  (SELECT count(*) FROM selected) AS payments,
  (SELECT count(DISTINCT idempotency_key) FROM selected) AS idempotency_keys,
  (SELECT count(*) FROM payment_attempts a JOIN selected p ON a.payment_id=p.id
   WHERE a.status='CAPTURED') AS captures,
  (SELECT count(*) FROM journals) AS transactions,
  (SELECT count(*) FROM ledger_entries e JOIN journals j ON e.transaction_id=j.id)
    AS entries;
```

| Outcome | payments | idempotency_keys | captures | transactions | entries |
|---|---:|---:|---:|---:|---:|
| Successful capture, after ledger catches up | 1 | 1 | 1 | 1 | 2 |
| REVIEW before resolution | 1 | 1 | 0 | 0 | 0 |
| Processor decline / risk BLOCK / analyst rejection | 1 | 1 | 0 | 0 | 0 |

### Query C — scoped journal balance and amounts

```sql
SELECT t.reference, e.currency,
  SUM(CASE WHEN e.entry_type='DEBIT' THEN e.amount ELSE 0 END) AS debits,
  SUM(CASE WHEN e.entry_type='CREDIT' THEN e.amount ELSE 0 END) AS credits
FROM ledger_transactions t
JOIN ledger_entries e ON e.transaction_id=t.id
JOIN payments p ON t.reference='payment:' || p.id
WHERE p.merchant_ref='checkout-' || :'sid'
GROUP BY t.reference, e.currency;
```

Expected after a USD 50 capture: one row, debits = credits = 50.0000.
REVIEW/decline/rejection must return no rows. For negative assertions, repeat
after allowing consumers to catch up; do not stop at an immediate zero count.

## Part A — Baseline application and checkout

### P4-01: Application loads and core UI regression

| Step | Action | Expected |
|---|---|---|
| 1 | Check `docker-compose ps` and service startup terminals | Infrastructure up; no port conflicts or failed migrations |
| 2 | Open storefront; add one item, change quantity, refresh cart | Catalogue/cart render and saved cart survives refresh |
| 3 | Switch theme, navigate to checkout, submit an empty form | Theme works; validation errors appear without payment submission |
| 4 | Complete earlier catalogue/cart/form cases as needed | No regression; record each failure separately |

### P4-02: Successful shopper checkout and balanced ledger

Precondition: quiet risk window; a small USD purchase.

| Step | Action | Expected |
|---|---|---|
| 1 | Add a low-value product, open cart, continue to checkout | `/checkout/{sessionId}`; save ID |
| 2 | Note signal disclosure and selected country | No claim that these signals identify the shopper |
| 3 | Enter success test card, future expiry such as `12/29`, CVV `123`; pay once | Pay button disables; result page opens |
| 4 | Wait for final result | “Payment succeeded”; payment UUID displayed |
| 5 | Run Queries A/B/C for that session | CAPTURED; counts 1/1/1/1/2; equal debits/credits |
| 6 | Check browser Network requests | Browser calls BFF `/v1`, not internal risk/payment/ledger URLs |

### P4-03: Processor decline writes no financial postings

| Step | Action | Expected |
|---|---|---|
| 1 | Create a fresh small session via UI or Recipe S | New session ID |
| 2 | Pay with decline test card | Shopper sees FAILED / generic decline, not REVIEW |
| 3 | Run Query A | One payment, DECLINED, `generic_decline` |
| 4 | Run Query B/C; repeat after a few seconds | 1/1/0/0/0; no journal rows |
| 5 | Inspect assessment history for the payment if needed | No assessment from this authorization-declined attempt: risk runs after authorization |

### P4-04: Concurrent submission and safe replay

Precondition: quiet risk window. Use a new small session. A double-click alone
is not sufficient proof: the disabled button can prevent the second request.

| Step | Action | Expected |
|---|---|---|
| 1 | Create session with Recipe S; save ID and a fresh device ID | OPEN session |
| 2 | Open storefront origin, then browser DevTools Console; run the snippet below after replacing IDs | Two actual BFF pay requests start concurrently |
| 3 | Inspect both response bodies and Recipe G | Same session; ultimately SUCCEEDED, not a false unavailable failure |
| 4 | Run Query A/B/C after ledger catches up | Exactly one payment/key/capture/transaction, two balanced entries |
| 5 | Send Recipe P again for the same session | Same successful payment ID; no new capture |
| 6 | Repeat Query B | Still 1/1/1/1/2 |

```javascript
const sessionId = 'PASTE-SESSION-UUID';
const deviceId = 'PASTE-FRESH-DEVICE-UUID';
const submit = () => fetch(`/v1/checkout/sessions/${sessionId}/pay`, {
  method: 'POST',
  headers: { 'Content-Type': 'application/json', 'Accept-Language': 'en-US' },
  body: JSON.stringify({
    cardNumber: '4242'.repeat(4), cardBrand: 'VISA', cardLast4: '4242',
    deviceId, context: { country: 'US', timezone: 'UTC' }
  })
}).then(async response => ({ http: response.status, session: await response.json() }));
await Promise.all([submit(), submit()]);
```

Do not print request bodies or use real cards. Expected protection is backed
by idempotency-key row provisioning and locking, not just UI button disabling.

## Part B — Direct risk-service scenarios in Postman

These requests use synthetic assessment/payment IDs. They do not create real
payment rows or ledger entries and do not publish `risk.assessed` from the
payment outbox. Do not expect the public analyst queue/dashboard to show them.

### P4-05: Run the supplied risk collection

| Step | Action | Expected |
|---|---|---|
| 1 | Import `FinCore-Risk.postman.json`; inspect `riskUrl` | Port 9096 |
| 2 | Open Runner, select all four folders, one iteration, no delay | Requests run in the supplied order |
| 3 | Run collection | 18 executed requests, 21 passing assertions, zero failures |
| 4 | Inspect folders 1–3 | Amount, context, details, marker idempotency, and invalid-input checks pass |
| 5 | Inspect folder 4 | Hits loop automatically through hit 6; ALLOW then REVIEW then BLOCK |

Optional CLI equivalent, if Postman CLI is installed:

```bash
postman collection run FinCore-Risk.postman.json --no-report-events
```

### P4-06: Inspect exact rule expectations

| Step | Action | Expected |
|---|---|---|
| 1 | Send “Small amount + new device” | ALLOW, score 15, only `new_device`; card/IP hits = 1 |
| 2 | Send “Exactly 1000000” | ALLOW, score 15; `highAmount=false` |
| 3 | Send “1000001 + new device” | REVIEW, score 55; `high_amount,new_device` |
| 4 | Register US device baseline, then send country-drift/high-amount request | Known device, BLOCK 70 from high amount 40 + country change 30 |
| 5 | Inspect returned `signals` | Counters/booleans explain the outcome; no PAN or CVV |

Use fresh requests from the collection for independent cases; manually
re-sending an old assessment changes counters and device state.

### P4-07: Context drift is compared with the retained baseline

| Step | Action | Expected |
|---|---|---|
| 1 | Copy a low-amount direct assessment request; use new payment/card/IP/device identities; context US/UTC/en-US | ALLOW 15; new device, no drift |
| 2 | Send a new payment ID with the same device; fresh card/IP; country GB, same timezone/language | REVIEW 30; `country_changed`, newDevice=false |
| 3 | New payment/card/IP, same device; return country to US | ALLOW 0; countryChanged=false; baseline was not overwritten by GB |
| 4 | New payment/card/IP, same device; US + Europe/London + fr-FR | ALLOW 15 from timezone 10 + language 5 |

These are internal risk calls. The BFF derives language from request locale;
body-supplied language is not authoritative in an integrated checkout.

### P4-08: Severe card velocity is additive, not an unconditional veto

| Step | Action | Expected |
|---|---|---|
| 1 | Run velocity folder in Runner without delay | Same synthetic card; new device/IP on each hit |
| 2 | Inspect hits 1–3 | ALLOW 15 |
| 3 | Inspect hits 4–5 | REVIEW 35: moderate card velocity 20 + new device 15 |
| 4 | Inspect hit 6 | BLOCK 65: severe card velocity 50 + new device 15 |
| 5 | For a separate scratch run, use one known device, one card, and fresh IP per request for six quick hits | Hit 6 is REVIEW 50 without new-device contribution |

A shared IP can add 30 after hit 8. Do not assume every “sixth payment” blocks
regardless of the other signals or elapsed time.

### P4-09: Internal history resolution is not payment approval

| Step | Action | Expected |
|---|---|---|
| 1 | Run collection's high-amount assessment; save its generated review ID | REVIEW row exists in risk history |
| 2 | Request `/v1/risk/review-details` for that ID | One row; score 55 and highAmount=true |
| 3 | Send history-marker approval | HTTP 200, resolved=true; no capture is invoked |
| 4 | Send same marker again | HTTP 200, resolved=false; no-op |
| 5 | Fetch details again | Empty array: no unresolved REVIEW row |
| 6 | Send invalid action and malformed details UUID cases | HTTP 400 |

The raw risk-history queue is capped at the oldest 50 rows. Absence there is
not proof a new assessment was lost; targeted review-details is the reliable
lookup for this scenario.

## Part C — Real analyst workflow through BFF

### P4-10: High amount enters REVIEW without capture

Precondition: quiet risk window. Use USD and a fresh device ID.

| Step | Action | Expected |
|---|---|---|
| 1 | Recipe S with amount `1000001` | HTTP 201; save session ID |
| 2 | Recipe P with success test card | HTTP 200; session REVIEW, payment ID available |
| 3 | Open `/result/{sessionId}` in shopper browser | “Order pending review”, not payment success |
| 4 | Query A/B/C | Payment REVIEW; 1/1/0/0/0; no journal rows |
| 5 | Open `/admin`, enter local token, open Review queue | Payment visible; score 55 for fresh device and quiet counters |
| 6 | Expand rule details | high_amount/new_device and highAmount=true visible |

The API creates a high-value demo session directly. The current BFF accepts
this demo amount; it is not a production server-priced checkout guarantee.

### P4-11: Approve review and update shopper

Use the unresolved payment from P4-10.

| Step | Action | Expected |
|---|---|---|
| 1 | Keep shopper result page open; click Approve in admin | Confirmation dialog appears |
| 2 | Cancel first | No resolution request; payment remains REVIEW |
| 3 | Approve again and confirm | Capture succeeds; item leaves queue |
| 4 | Watch shopper page without refreshing | Changes from REVIEW to “Payment succeeded” |
| 5 | Reload admin queue | Resolved payment stays absent |
| 6 | Query A/B/C after consumers catch up | CAPTURED; 1/1/1/1/2; matching debits/credits |
| 7 | Recipe R approve once more | HTTP 409; Query B unchanged |

Shopper polls after REVIEW; allow a few seconds. Admin queue polls every
15 seconds and also invalidates after resolution.

### P4-12: Reject review without capture

| Step | Action | Expected |
|---|---|---|
| 1 | After quiet window, repeat P4-10 with a new session/device | REVIEW and zero captures/postings |
| 2 | Click Reject, confirm | Payment leaves queue |
| 3 | Watch shopper result | “Payment failed”; review-rejected reason |
| 4 | Query A/B/C; repeat after consumers catch up | DECLINED / RISK_REVIEW_REJECTED; 1/1/0/0/0; no journal |
| 5 | Repeat reject or attempt approve on same payment | HTTP 409; no capture |

### P4-13: Two concurrent approvals capture only once

| Step | Action | Expected |
|---|---|---|
| 1 | After quiet window, create a fresh real REVIEW payment | Save payment ID; zero captures |
| 2 | Send Recipe R approve concurrently from two Postman tabs or two terminal requests | One success; one conflict (409) |
| 3 | Query A/B/C after catch-up | One CAPTURED payment, one capture, one balanced journal |
| 4 | Reload queue and shopper | No unresolved item; shopper succeeds |

If requests were sequential, this checks replay rather than concurrent
locking. For reliable concurrency, run the automated regression:

```bash
gradle :payment-service:test --tests '*PaymentRiskIT.concurrentApprovalsCaptureOnlyOnce'
```

### P4-14: Admin authentication and action validation

| Step | Action | Expected |
|---|---|---|
| 1 | Remove admin header; GET `/v1/admin/risk/queue` | HTTP 401 |
| 2 | Without header, POST resolution for a random UUID | HTTP 401; no mutation |
| 3 | Use a wrong token; GET queue/overview | HTTP 401 |
| 4 | Use correct token and `action=invalid` for a saved payment UUID | HTTP 400; payment state unchanged |
| 5 | Use correct token and approve a random valid UUID | HTTP 404 |

BFF authentication does not secure direct internal endpoints. Keep localhost
only; production OIDC/RBAC is future work.

## Part D — Outage, context validation, and velocity demo

### P4-15: Risk outage fallback boundaries

Before this scenario identify the terminal/process running risk-service. Stop
only that local service gracefully (Ctrl+C in its own terminal); do not stop
payment, BFF, Redis, PostgreSQL, or Kafka. If its process is managed elsewhere,
use that manager's stop action rather than killing an unidentified process.

| Step | Action | Expected |
|---|---|---|
| 1 | Stop risk-service; verify connection to port 9096 fails | Assessment unavailable |
| 2 | Recipe S amount `500000`, then Recipe P with success card | Fallback ALLOW; eventual SUCCEEDED |
| 3 | Query A/B/C | CAPTURED; one capture and balanced journal |
| 4 | New session amount `500001`, then pay | Fallback REVIEW; save IDs |
| 5 | Query B | 1/1/0/0/0 |
| 6 | Keep risk-service stopped and continue P4-16 | Outage remains active throughout queue/approval checks |

Use new sessions for each boundary; do not change an existing session's amount.
A null/failed assessment is not a score of zero.

### P4-16: Queue and approval still work while risk is down

Use the 500001 REVIEW from P4-15. Keep risk stopped until step 6 completes.

| Step | Action | Expected |
|---|---|---|
| 1 | Recipe Q | HTTP 200; payment included despite missing assessment |
| 2 | Inspect row/API | Score unavailable (`-1`); assessment_details_unavailable; unavailable signal |
| 3 | Open admin queue and shopper result | Queue usable; shopper pending review |
| 4 | Approve through admin/BFF | Capture succeeds without another risk assessment |
| 5 | Reload queue while risk remains stopped | Resolved payment absent; risk marker failure does not undo capture |
| 6 | Query B/C and watch shopper | 1/1/1/1/2; balanced; shopper succeeds |
| 7 | Restart with `gradle :risk-service:bootRun` and wait for startup | Port 9096 available again |
| 8 | Repeat a fresh small normal assessment | Engine returns scored response, not outage fallback |

Always restore risk-service even if an assertion fails. Do not expect fallback
to create a `risk_decisions` row in the unavailable service.

### P4-17: Invalid context rejected at BFF before payment

| Step | Action | Expected |
|---|---|---|
| 1 | Create a fresh session; copy Recipe P | Valid session ID |
| 2 | Use timezone `Not/AZone` | HTTP 400; Query A has no payment from this rejected request |
| 3 | Change to invalid country `ZZ` | HTTP 400 |
| 4 | Use unknown key `browserHistory` or more than three context entries | HTTP 400 |
| 5 | Restore valid US/UTC context and pay after a quiet window | Normal outcome; rejected context attempts did not charge |

These checks target BFF validation. Do not assume direct risk-service has the
same input validation contract.

### P4-18: Development velocity harness

| Step | Action | Expected |
|---|---|---|
| 1 | Restore all services; wait quiet window | No unrelated card/IP counter interference |
| 2 | Open `/dev/risk` on Vite dev server | Velocity harness with Fire 1/5/10 |
| 3 | Click Fire 10 once | Buttons disable while running; ten outcomes logged |
| 4 | Inspect log | Includes SUCCEEDED, REVIEW, and FAILED (RISK_BLOCK) |
| 5 | Inspect one blocked session using DB if needed | DECLINED/RISK_BLOCK; no capture or journal |
| 6 | Click Clear | Visible log clears; Redis counters remain |

Do not expect a precise per-hit sequence for integrated checkout if device
baselines/context differ. P4-08 isolates exact rule boundaries. Wait again
before running another independent shopper scenario.

## Part E — Metrics, resilience, and bundle boundaries

### P4-19: Real payment assessments appear in admin metrics

| Step | Action | Expected |
|---|---|---|
| 1 | Record `/v1/admin/overview` risk totals with admin token | byDecision, topRules, scoreDistribution arrays |
| 2 | Run a fresh integrated small ALLOW and high-value REVIEW, with quiet windows | Real payment outbox writes risk.assessed events |
| 3 | Allow outbox/consumer processing and reload overview | Appropriate decision/bucket/rule aggregates increase |
| 4 | Open `/admin` | “Risk · last 24 hours”; score distribution and most-fired rules |
| 5 | After P4-15, inspect fallback metrics | UNKNOWN bucket and risk_unavailable rule represented |
| 6 | Compare rule totals with assessment totals | Multiple rules per assessment may produce a larger rule total; not a counting bug |

Do not demand exact global increments while another tester is active. Direct
risk Postman collection calls alone do not update this dashboard. Analyst
approval does not retroactively change the original REVIEW assessment to ALLOW.

### P4-20: Metrics redelivery is deduplicated

| Step | Action | Expected |
|---|---|---|
| 1 | Do not rewind/truncate the live local projection | Preserve history and other testers' data |
| 2 | Run regression below against its isolated test environment | Build/test succeeds |
| 3 | Inspect test report for risk decision/rule/score assertions | Same event redelivery does not inflate counts |

```bash
gradle :metrics-projection:test --tests '*MetricsRollupIT'
```

This is an automated assurance step in the manual runbook. Mark it NOT RUN if
not executed; a screenshot of existing chart values is not proof of deduplication.

### P4-21: Request metrics use normalized routes

| Step | Action | Expected |
|---|---|---|
| 1 | Create/read two different shopper sessions | Distinct session IDs |
| 2 | Wait for request metrics consumer, then run query below | New traffic aggregates under route templates |
| 3 | Inspect labels | `/v1/checkout/sessions/{sessionId}`, not a new label per UUID |
| 4 | If old concrete URLs still appear | Historical rows may remain; distinguish them from new traffic |

```sql
SELECT window_start, route, hit_count
FROM request_metrics_hourly
WHERE route LIKE '%{sessionId}%'
ORDER BY window_start DESC, route;
```

### P4-22: Ledger integrity stays healthy

| Step | Action | Expected |
|---|---|---|
| 1 | After successful captures have projected, GET `/v1/admin/integrity/balances` with admin token | HTTP 200 |
| 2 | Inspect response | healthy=true, driftedAccounts empty |
| 3 | Inspect admin ledger/health tiles and consumer lag | Debits match credits; lag settles after traffic |
| 4 | If health reports stale after inactivity | Compare lastProcessedAt and lag; idle periods can look stale |

Do not introduce manual balance drift or run rebuilds as part of this
non-destructive acceptance pass.

### P4-23: Kafka interruption never creates false financial assumptions

Optional disruptive local-only scenario. Do not run during other tests. Save
all session/payment IDs, and restore Kafka even if the test fails.

| Step | Action | Expected |
|---|---|---|
| 1 | Create a fresh small session after quiet window | OPEN |
| 2 | `docker pause fincore-kafka-1` | Broker temporarily paused |
| 3 | Pay; read shopper session and result page | UI agrees with session; may succeed from synchronous capture or remain pending |
| 4 | Inspect SQL before recovery if capture succeeded | Payment may be CAPTURED while ledger projection is delayed; this is not settlement |
| 5 | `docker unpause fincore-kafka-1` | Broker restored |
| 6 | Poll session, Query B/C, lag | Eventual terminal outcome; captured payment gets exactly one balanced journal; lag drains |

Do not require PROCESSING during the pause: synchronous capture can already
have completed. A success screen is not proof the asynchronous ledger is
already updated. Never leave the broker paused after this scenario.

### P4-24: Admin deep links and production bundle isolation

| Step | Action | Expected |
|---|---|---|
| 1 | Directly open `/admin/risk`, then refresh | Admin entry loads, not shopper page |
| 2 | Open legacy `/admin.html` | Redirects to `/admin` |
| 3 | Run `npm run build` inside storefront-web | Build passes emitted chunk-graph boundary checks |
| 4 | Inspect build result | Separate shopper/admin HTML entries; dev harness not reachable from shopper production chunks |

Do not use Vite preview to test BFF API routing without separately configuring
a suitable API proxy; the dev `/v1` proxy is not a production deployment.

## 4. Results and sign-off

Copy this row for every case; preserve NOT RUN for omitted cases:

| Case | Date/tester | Session/payment IDs | Expected vs actual | PASS / FAIL / NOT RUN |
|---|---|---|---|---|
| P4-01 … P4-24 | | | | |

Minimum gate before Phase 5:

- Successful checkout has one balanced journal.
- Processor decline, risk BLOCK, and analyst rejection do not capture/post.
- Concurrent submissions do not create duplicate capture or false failure.
- REVIEW never displays payment success before resolution.
- Approval/rejection updates shopper and removes the payment from the queue.
- Concurrent/repeated analyst approvals cannot capture twice.
- Outage boundary 500000/500001 and resolution while risk is down pass.
- Metrics show real scored/fallback assessments without PII labels.
- Current automated regressions and bundle boundary checks pass.
- All stopped/paused services restored; no destructive cleanup performed.

This is local-demo acceptance, not production security or processor readiness.

References:

- [Risk/Phase 4 architecture and decisions](../ARCHITECTURE-GUIDE-risk-service.md)
- [Risk Postman collection](../../FinCore-Risk.postman.json)
- [Earlier visual/manual regression cases](manual-test-cases.md)
