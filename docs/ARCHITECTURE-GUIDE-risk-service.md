# FinCore Risk Service — Phase 4 Architecture Guide

What we built, how it works, why the important decisions were made, and what
is deliberately not production-ready. This describes the implementation as of
2026-11-12, including the hardening completed before Phase 5.

## 1. What Phase 4 added

Before Phase 4, an authorized payment proceeded directly to capture. Phase 4
inserted a deterministic risk assessment between authorization and capture:

- Amount, card/IP velocity, new-device, and device-context-drift rules.
- Explainable `ALLOW`, `REVIEW`, and `BLOCK` decisions.
- Redis-backed counters and device baselines shared across service instances.
- PostgreSQL assessment history with scores, rule names, and structured signals.
- A conservative payment-service fallback when risk assessment is unavailable.
- A shopper-visible pending-review state that later becomes success or failure.
- An analyst queue with approval/rejection and concurrency-safe capture.
- Kafka-fed risk decision, score-distribution, and rule-frequency metrics.
- A development-only velocity demonstration page.

This is a rules engine, not an ML model. AI explanations, model inference,
OIDC/RBAC, and production observability remain later-phase work.

## 2. The big picture

```text
Shopper browser (:5173)
  | device ID + timezone + selected country + request language
  v
checkout-bff (:8089)                 Admin browser (/admin/risk)
  | normalized context + peer IP       |
  v                                    | authenticated /v1/admin/**
payment-service (:9091) <---------------+
  | authorize with stub processor
  | POST /v1/risk/assess
  v
risk-service (:9096)
  |-- Redis (:6379): counters, known devices, context baselines
  |-- PostgreSQL (:5432): risk_decisions
  |
  +-- ALLOW  -> payment-service captures
  +-- REVIEW -> payment-service parks payment, no capture
  +-- BLOCK  -> payment-service declines, no capture

payment-service DB transaction
  | payment state + attempts + outbox events
  v
Kafka (:9092)
  |-- payment.captured -> ledger-service (:9090) -> balanced journal
  |-- payment outcomes -> BFF -> shopper SSE/polling
  +-- risk.assessed -> metrics-projection (:9095) -> admin overview
```

The browser never calls risk-service, payment-service, or ledger-service
itself. Public shopper and admin contracts belong to the BFF.

Ownership is intentionally split:

| Owner | Responsibility |
|---|---|
| Risk service | Assess risk and store assessment details |
| Payment service | Decide payment state, authorize/capture, own pending-review membership |
| Ledger service | Post financial journal entries after capture |
| Metrics projection | Build aggregate risk reporting from events |
| BFF | Compose public responses, validate context, enforce admin authentication |
| Storefront/admin UI | Display outcomes and collect explicit analyst actions |

## 3. Assessment contract and execution

Internal endpoint: `POST :9096/v1/risk/assess`.

Example request, containing no PAN or CVV:

```json
{
  "paymentId": "11111111-1111-4111-8111-111111111111",
  "amount": 1000001,
  "currency": "USD",
  "cardFingerprint": "demo-card-fingerprint",
  "deviceId": "demo-browser-id",
  "ipAddress": "127.0.0.1",
  "context": {
    "country": "US",
    "timezone": "UTC",
    "language": "en-US"
  }
}
```

With fresh counters and a first-seen device, the corresponding response is:

```json
{
  "decision": "REVIEW",
  "score": 55,
  "firedRules": ["high_amount", "new_device"],
  "signals": {
    "cardHits": 1,
    "ipHits": 1,
    "newDevice": true,
    "highAmount": true,
    "countryChanged": false,
    "timezoneChanged": false,
    "languageChanged": false
  }
}
```

`RiskEngine.assess` increments counters, checks device state, sums rule
contributions, stores a `risk_decisions` row, and returns a `RiskResult`.
A null context becomes an empty map in `RiskRequest`.

The policy is deterministic for the same inputs **and the same stored state**.
It is not a pure function: assessment changes Redis state and writes history.
Repeated direct assessment calls count as additional hits and can create
additional history rows; the endpoint is not an idempotent payment API.

## 4. Rules, exact boundaries, and examples

All contributions are additive:

| Rule name | Fires when | Score added |
|---|---|---:|
| `high_amount` | Amount strictly greater than 1,000,000 minor units | 40 |
| `card_velocity` | Card hits 4–5 within the counter window | 20 |
| `card_velocity_block` | Card hits at least 6 within the counter window | 50 |
| `ip_velocity` | IP hits at least 9 within the counter window | 30 |
| `new_device` | Device recognition key is created for the first time | 15 |
| `country_changed` | Country differs from the stored device baseline | 30 |
| `timezone_changed` | Timezone differs from the stored device baseline | 10 |
| `language_changed` | Language differs from the stored device baseline | 5 |

Final decision:

```text
score < 30       -> ALLOW
30 <= score < 60 -> REVIEW
score >= 60      -> BLOCK
```

Important consequences:

- Exactly 1,000,000 does not fire `high_amount`; 1,000,001 does.
- A new device alone scores 15 and is allowed.
- Moderate card velocity plus a new device scores 35 and requires review.
- Severe card velocity alone scores 50: **REVIEW, not BLOCK**. Despite its
  name, `card_velocity_block` is a contribution, not an unconditional veto.
- Severe card velocity plus a new device scores 65 and blocks.
- High amount plus country drift scores 70 and blocks.
- Scores are not probabilities and are not capped at 100.

Money remains integer minor units plus currency on the wire. The numeric
thresholds currently apply to all currencies without FX normalization; the
1,000,000 threshold is USD 10,000.00 only when the currency is USD.

## 5. Redis: velocity and device recognition

### Velocity counters

`VelocityCounter` uses these keys:

```text
risk:card:<cardFingerprint>
risk:ip:<ipAddress>
```

A Lua script atomically increments a counter and gives it a 60-second TTL
when first created. It also repairs a counter that has no expiry. Ordinary
subsequent hits do not extend the TTL.

This is a window anchored to the first hit, **not a sliding-window algorithm**.
The current request is included in the returned count. IP thresholds are
looser than card thresholds because multiple shoppers can share an IP.

### Devices and context

The browser mints a random UUID once and stores it under
`fincore-device-id` in localStorage. It is a reusable browser identifier, not
hardware fingerprinting, verified identity, or an anti-tampering mechanism.

```text
risk:device:known:<deviceId>
risk:device:context:<deviceId>:country
risk:device:context:<deviceId>:timezone
risk:device:context:<deviceId>:language
```

Device recognition and context baselines have a 30-day TTL. They use
`SET ... NX` semantics: existing baselines are not overwritten or refreshed
on every assessment. Drift is compared with the first recorded value during
that retention period, not the immediately previous checkout.

Missing/blank context values are ignored. Context drift is also skipped for
missing device IDs or IDs beginning with `unknown`. A missing Redis result
is treated as an error rather than silently assuming a known device.

## 6. How context reaches the engine

1. `CheckoutPage` sends the stable device ID, browser timezone, and selected
   country. Country defaults to `US`; it is user-supplied, not IP geolocation.
2. `CheckoutController` supplies the request's peer IP using `getRemoteAddr()`.
3. `RiskContext` allows only timezone/country/language keys, at most three
   supplied entries, nonblank values, and a 128-character value limit.
4. Country is normalized to an ISO country code; timezone is validated using
   Java's timezone database.
5. Language comes from the HTTP request locale, normally resolved from
   `Accept-Language`, rather than trusting a body-supplied language value.
6. Payment service hashes the test PAN with SHA-256 and passes the first
   16 hexadecimal characters as the card fingerprint.

The checkout page discloses the collection. Signals are weak, user-influenced
risk hints, not proof of identity or location. Reverse-proxy client-IP trust
must be designed explicitly before deployment; the current code uses the peer
address and does not blindly trust a browser-provided IP.

Only test cards are supported by the project. Risk-service receives the
fingerprint, not the PAN. The hash is a correlation identifier, not encryption
or a mechanism that makes real card handling safe. Never use real PAN/CVV,
persist them, log them, or add them to events/metrics.

## 7. Payment orchestration and outage policy

The payment path is:

```text
CREATED -> authorize
  authorization declined -> DECLINED (risk is not called)
  authorization accepted -> AUTHORIZED -> risk assessment
    ALLOW  -> capture -> CAPTURED or CAPTURE_FAILED
    REVIEW -> REVIEW (authorization retained; no capture yet)
    BLOCK  -> DECLINED, reason RISK_BLOCK (no capture)
```

Risk checks intentionally precede **capture**, not authorization. Approval of
a reviewed payment reuses its stored authorization reference.

`RiskClient` has a 1-second connection timeout and a 2-second read timeout.
Request errors return null to payment-service; the client does not manufacture
an `ALLOW` response. The caller applies this local fallback:

| Assessment unavailable | Decision |
|---|---|
| Amount <= 500,000 minor units | ALLOW |
| Amount > 500,000 minor units | REVIEW |

Exactly 500,000 is allowed by fallback; 500,001 requires review. This differs
from the normal engine's high-amount threshold intentionally: an outage adds
scrutiny without stopping all small demo sales. A fallback review is a hold,
not a decline and not an automatically approved payment.

Fallback emits `risk.assessed` with score `-1` and rule `risk_unavailable`.
Metrics render this as `UNKNOWN`, not a fabricated low-risk score. There may
be no risk-service assessment row for such a payment.

Redis errors or a failed assessment-history insert can also make assessment
unavailable. Payment-service uses the same fallback when the HTTP assessment
fails; a running process does not guarantee a usable assessment.

## 8. Analyst review: payment state is authoritative

Public admin endpoints on the BFF:

| Method | Route | Purpose |
|---|---|---|
| GET | `/v1/admin/risk/queue` | Pending payments enriched with assessment details |
| POST | `/v1/admin/risk/{paymentId}/resolve?action=approve` | Capture an authorized REVIEW payment |
| POST | `/v1/admin/risk/{paymentId}/resolve?action=reject` | Decline without capture |
| GET | `/v1/admin/overview` | Includes aggregate risk reporting |

Queue construction:

1. BFF reads internal `GET :9091/v1/payments/pending-reviews`.
2. Payment service selects up to 50 payments whose current state is `REVIEW`,
   ordered by creation time and ID, without write-path row locks.
3. BFF requests assessment details in one batch from
   `POST :9096/v1/risk/review-details` (up to 50 validated UUIDs).
4. Missing/unavailable details produce score `-1`, rule
   `assessment_details_unavailable`, and an explicit unavailable signal.

This order matters: the queue must include fallback reviews even when no risk
history exists. Reading only risk-service's unresolved REVIEW rows would hide
payments and make an outage prevent their resolution.

Resolution order:

1. Validate `approve` or `reject`; no implicit default action.
2. Payment service locks the payment with `PESSIMISTIC_WRITE`.
3. Require current state `REVIEW`; another resolution receives conflict (409).
4. Approval captures with the recorded authorization reference, records the
   attempt, and writes `payment.captured` or `payment.capture_failed` to outbox.
5. Rejection writes `DECLINED` with reason `RISK_REVIEW_REJECTED`, and a
   `payment.declined` outbox event; it does not capture.
6. Only after payment resolution, BFF best-effort marks the risk review
   `APPROVE` or `REJECT` using the internal resolution endpoint.

A risk marker failure does not roll back a completed capture. The payment
leaves the public queue because its payment state is no longer REVIEW. A
repeated resolution returns 409 rather than capturing again. Concurrent
analysts serialize on the payment row, so only one can resolve it.

Internal risk-service routes also include `GET /v1/risk/review-queue` and
`POST /v1/risk/review-queue/{paymentId}/resolution`. The first is a view of risk
history, **not the authoritative public queue**. Updating a risk marker does
not itself capture or decline a payment.

The admin UI asks for confirmation, refreshes the queue every 15 seconds, and
invalidates it after success or failure (including conflicts). Shopper results
use SSE first; after receiving REVIEW, polling continues every 1.5 seconds
until success/failure, so analyst resolution updates the shopper's screen.
BFF event handling accepts transitions out of REVIEW, not only PROCESSING.

## 9. Persistence and transaction boundaries

Risk service shares the local `fincore` PostgreSQL database but owns its own
Flyway history table, `risk_schema_history`, with baseline version 0.

| Migration | What it introduces |
|---|---|
| `risk-service/.../V1__create_risk_schema.sql` | `risk_decisions`, assessment identity and decision/score/rules |
| `risk-service/.../V2__add_review_details.sql` | JSONB signals, resolution, resolved time, unresolved-review index |

`risk_decisions` contains `id`, `payment_id`, `decision`, `score`, `fired_rules`,
`created_at`, `signals`, `resolution`, and `resolved_at`. The resolution
constraint requires a resolution timestamp and an APPROVE/REJECT value only
for REVIEW rows. Assessment history can contain more than one row per payment;
review detail lookup selects the latest unresolved REVIEW row per payment.

Redis changes, risk-history insertion, and the payment transaction are **not
one distributed atomic transaction**. For example, Redis counters can advance
even if storing an assessment or committing payment processing later fails.
The payment transaction does atomically persist payment state, attempts, and
its outbox records. Kafka publishing and ledger projection happen afterwards.
Do not interpret a risk-history row as proof that capture or ledger posting
committed.

Financial history stays append-only. Risk resolution metadata is mutable
workflow state; it is not a financial journal correction.

## 10. Risk metrics and the admin overview

Payment service writes a separate `risk.assessed` outbox event:

```text
eventId, occurredAt, paymentId, decision, score, firedRules
```

The event contains no raw device ID, IP, PAN, or CVV. It uses `risk.assessed`,
not `payment.*`, because payment-status consumers expect a different payload.

`RiskMetricsConsumer` uses the event ID (with a legacy fallback identity) to
insert a deduplication marker in `processed_events`. Within the same database
transaction, it increments:

- `risk_decision_metrics_hourly`: one count per assessment, grouped by hour,
  decision, and score bucket.
- `risk_metrics_hourly`: one count per distinct fired rule for that assessment.

Score buckets are `00-29`, `30-59`, `60-89`, `90+`, and `UNKNOWN` for negative
or missing scores. `occurredAt` selects the hour, with Kafka timestamp fallback
for older payloads. Redelivery does not increment counts again.

**Do not sum rule rows to count decisions.** One assessment can fire multiple
rules. Decision counts and score distribution come from the decision table;
rule frequency comes from the rule table. These count assessments, not unique
customers or the final states after analyst resolution.

Internal `GET :9095/metrics/risk/summary?from=...&to=...` provides
`byDecision`, `topRules`, and `scoreDistribution`. The BFF includes them in
`overview.risk` for the last 24 hours. No per-chart public risk endpoints were
added. Dashboard reads use rollups rather than aggregating the payment hot path.
The rebuild service includes both risk rollup tables.

## 11. Important decisions and trade-offs

| Decision | Why | Trade-off / boundary |
|---|---|---|
| Explicit additive rules first | Reproducible, explainable demo behavior and testable boundaries | Hand-tuned policy, not calibrated fraud probability |
| Synchronous pre-capture assessment | No capture before the risk decision | Adds an HTTP/Redis/DB dependency to payment latency |
| Redis for counters and baselines | Shared, expiring state without local-instance inconsistency | Eviction, expiry, or outages affect signals |
| Bounded local outage fallback | Small sales continue; larger payments need an analyst | Small payments can proceed without a complete assessment |
| Payment-owned review queue | Actual financial workflow is the source of truth | Assessment enrichment can be unavailable |
| Resolve payment before risk marker | A risk outage must not block or conceal a committed resolution | Historical marker can lag payment state |
| Payment-row locking for resolution | Concurrent analysts cannot capture twice | Same-payment resolutions serialize |
| Separate decision and rule rollups | Multi-rule assessments must not inflate decision totals | Two projections to maintain |
| Stable event identity and outbox | Reliable delivery with redelivery-safe metrics | Eventually consistent dashboard and ledger |
| Separate admin build entry | Keep admin code and routes out of shopper's chunk graph | Deployment needs a distinct admin HTML fallback |

## 12. Frontend boundaries and local operations

Current local ports:

| Service | Port |
|---|---:|
| Storefront/admin Vite server | 5173 |
| Checkout BFF | 8089 |
| Ledger | 9090 |
| Payment | 9091 |
| Metrics projection | 9095 |
| Risk | 9096 |

Start infrastructure from the repository root:

```bash
docker-compose up -d
```

Use separate terminals for services (start only those not already running):

```bash
gradle :ledger-service:bootRun
gradle :risk-service:bootRun
gradle :payment-service:bootRun
gradle :metrics-projection:bootRun
gradle :notification-service:bootRun
gradle :checkout-bff:bootRun
```

Then, from `storefront-web`:

```bash
npm ci
npm run dev
```

`/admin` and `/admin/risk` use the separate `admin.html` build entry. Vite dev
and preview rewrite HTML document requests; legacy `/admin.html` links redirect
to `/admin`. A deployed static server needs the equivalent separate admin
fallback, not the shopper fallback for both applications.

`/dev/risk` is development-only. It fires up to 10 low-value checkouts on the
same test card, showing ALLOW/REVIEW/BLOCK consequences. “Clear” clears the
visible log, not Redis state. Production build checks traverse the shopper's
static and dynamic chunk dependencies and fail if admin or dev-harness modules
are reachable.

The admin API currently uses `X-Admin-Token`, with a localhost demo default and
an `ADMIN_TOKEN` override. This is not production authentication. Do not expose
the stack publicly. Internal risk/payment routes are not protected by the BFF's
admin matcher when accessed directly; network isolation and service-level
authorization must be addressed before deployment.

## 13. Verification and what we proved

From the repository root:

```bash
gradle :risk-service:test :payment-service:test :checkout-bff:test :metrics-projection:test
gradle build
```

From `storefront-web`:

```bash
npm run generate:api
git diff --exit-code -- src/api/schema.d.ts
npm run typecheck
npm run lint -- --max-warnings=0
npm test
npm run build
npm run test:e2e
```

API generation needs BFF running. Playwright needs current backend services,
Docker/Colima, PostgreSQL, Redis, and Kafka. It runs one worker and waits for
test-card/IP velocity TTLs between independent scenario groups. Do not run
manual checkouts concurrently or delete Redis counters to make tests pass.
E2E creates local test payment history; the broker recovery test temporarily
pauses Kafka and restores it in a `finally` block.

Coverage map:

| Test | Guarantee exercised |
|---|---|
| `RiskEngineTest` | Exact amount boundary, additive card/IP/device/context rules, decision boundaries |
| `DeviceRegistryTest` | First/subsequent recognition and missing Redis result handling |
| `PaymentRiskIT` | ALLOW/BLOCK/REVIEW, fallback amount boundaries, approve/reject, conflict and concurrent approvals, approval during outage |
| `AdminRiskIT` | Admin authentication and degraded queue/resolution behavior |
| `CheckoutReviewTest` | Shopper session can leave REVIEW after capture event |
| `MetricsRollupIT` | Risk decisions, rule counts, score buckets, empty results, redelivery deduplication |
| Frontend component tests | REVIEW/result behavior and risk summary rendering |
| Playwright checkout suite | Shopper checkout, analyst resolution/removal, score distribution, dev velocity harness, Kafka recovery |

Phase 4 local-demo verification passed backend/Testcontainers checks,
frontend typecheck/lint, 41 Vitest tests, production build, schema generation,
and six Playwright tests. A separate live outage acceptance run used 500,001
minor units with risk-service unavailable throughout checkout, queue read,
approval, and queue reload. Details degraded honestly and approval still
captured. This is a recorded local acceptance result, not a production SLA.

### Pre-Phase 5 hardening

The double-submit browser test originally checked only UI success. It now
forces concurrent HTTP submissions and reads payment-scoped database state to
assert one payment, one distinct idempotency key, one capture, one ledger
transaction, and two entries. The decline test checks DECLINED and zero
captures/ledger transactions/entries, not only the failure screen.

That stronger test exposed a real idempotency-key insertion race: one request
captured while a competing request could make the shopper see failure.
Payment-service now provisions the key with `INSERT ... ON CONFLICT DO NOTHING`
and locks its row before processing, inside the payment transaction. A
concurrent `PaymentServiceIT` regression and the browser test passed after the
fix. This is database-backed coordination, not an in-memory single-instance
lock.

Request metric labels were also changed to Spring matched route templates
rather than session-specific URLs, with `UNMATCHED` fallback. Regression tests
cover label normalization and fallback; live rollups confirmed template labels.
Historical per-session metric rows were intentionally not rewritten.

## 14. Known limits and what comes next

- Only test cards and a stub processor: no real authorization expiry, void,
  processor reconciliation, or real-world exactly-once charge guarantee.
- Internal assessment requests lack comprehensive validation/authentication;
  trust currently depends on local-only use and the BFF boundary.
- Device IDs, country, timezone, and request language can be manipulated. They
  must not become authorization or identity checks.
- Redis effects and risk history are not atomically committed with payment
  state. Direct assessment retries are not deduplicated.
- Queue reads cap at 50 without pagination; historical risk markers can remain
  stale after an unavailable best-effort update.
- Fallback represents unavailable assessment, not equivalent fraud coverage.
- The BFF stores sessions in memory; restart loses shopper session lookup even
  though durable payment history remains.
- Risk summary queries currently use hourly rollups; there is no risk-specific
  daily retention job in this implementation.
- Scores/thresholds are fixed policy constants, not runtime-configured or
  currency-normalized. Invalid/malformed successful risk responses are not a
  fully hardened external contract.
- Stub admin tokens and client-side token storage are local-demo compromises;
  OIDC/RBAC, audit controls, and deployment hardening belong to Phase 7.

Phase 5 adds settlement and reconciliation, not another risk engine. Its
starting point is the payment service's authoritative state and the ledger's
financial history. Risk decisions explain why a payment proceeded or waited;
they do not replace either source of truth.

## 15. Code reading map

Paths are relative to the repository root:

| Area | Start here |
|---|---|
| Rules and boundaries | `risk-service/src/main/java/com/fincore/risk/engine/RiskEngine.java` |
| Redis counter script | `risk-service/src/main/java/com/fincore/risk/engine/VelocityCounter.java` |
| Device baselines | `risk-service/src/main/java/com/fincore/risk/engine/DeviceRegistry.java` |
| Internal risk API | `risk-service/src/main/java/com/fincore/risk/api/RiskController.java` |
| HTTP timeouts | `payment-service/src/main/java/com/fincore/payment/client/RiskClient.java` |
| Fallback, events, resolution | `payment-service/src/main/java/com/fincore/payment/service/PaymentService.java` |
| Authoritative queue | `payment-service/src/main/java/com/fincore/payment/api/PendingReviewController.java` |
| Public admin composition | `checkout-bff/src/main/java/com/fincore/checkout/api/admin/AdminController.java` |
| Context normalization | `checkout-bff/src/main/java/com/fincore/checkout/api/RiskContext.java` |
| Metrics deduplication | `metrics-projection/src/main/java/com/fincore/metrics/consumer/RiskMetricsConsumer.java` |
| Analyst UI | `storefront-web/src/admin/pages/ReviewQueuePage.tsx` |
| Shopper review updates | `storefront-web/src/pages/ResultPage.tsx` |
| Bundle boundary | `storefront-web/vite.config.ts` |

Related guides:

- [Event backbone](ARCHITECTURE-GUIDE-event%20backbone.md)
- [Admin metrics](ARCHITECTURE-GUIDE-admin-metrics.md)
- [Admin dashboard](ARCHITECTURE-GUIDE-admin-metrics-dashboard.md)
- [Manual test cases](testing/manual-test-cases.md)
