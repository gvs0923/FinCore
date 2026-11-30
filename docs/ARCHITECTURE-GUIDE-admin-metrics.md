# Architecture Guide — Admin Dashboard & Metrics

Session date: 2026-10-21

Phase 3.5: the internal console, metrics pipeline, ledger integrity check,
and the frontend that renders it all. Sits after Phase 3 because the rollup
tables are fed by Kafka events that didn't exist before the event backbone.

---

## THE BIG PICTURE

```
Browser (/admin.html)
    │  X-Admin-Token on every fetch
    ▼
checkout-bff :8089
├── AdminAuthInterceptor  ← constant-time token comparison
├── AdminController       ← /v1/admin/overview, /metrics/timeseries, /integrity/balances
├── MetricsClient         ← BFF → metrics-projection (with 15s cache)
├── LedgerAdminClient     ← BFF → ledger-service integrity endpoint
└── RequestMetricsInterceptor ── writes to Kafka: request.metrics
                                    │
                                    ▼
                                  KAFKA
          ┌──────────────────────┬───────────────────┐
          │                      │                   │
   payment.captured    ledger.transaction.posted   request.metrics
          │                      │                   │
          ▼                      ▼                   ▼
  PaymentMetrics-      LedgerMetrics-         RequestMetrics-
  Consumer             Consumer               Consumer
          │                      │                   │
          ▼                      ▼                   ▼
  payment_metrics_hourly   ledger_metrics_hourly   request_metrics_hourly
          │                      │                   │
          └──────────┬───────────┘                   │
                     │                               │
                     ▼                               │
            MetricsQueryService                      │
                     │                          (future: latency tiles)
                     ▼
            MetricsController :9095
                     │
                     ▼
             MetricsClient (in BFF, cached)
                     │
                     ▼
              AdminController
                     │
                     ▼
              DashboardPage (React + Recharts)
```

Three distinct flows feed the dashboard:
1. **Payment metrics** — Kafka consumers aggregate payment events into hourly
   rollups (count, volume, decline reasons)
2. **Ledger metrics** — Kafka consumers aggregate ledger posting events
   (transaction count, entry count, total debits/credits)
3. **Request metrics** — a Spring interceptor on the BFF measures per-request
   latency and publishes to Kafka; a consumer aggregates into histogram
   buckets per route per hour
4. **Ledger integrity** — a separate, synchronous, read-only path: BFF asks
   ledger-service to recompute all balances from entries and report drift

---

## 1. THE METRICS SCHEMA

`metrics-projection/src/main/resources/db/migration/V1__create_metrics_schema.sql`

### payment_metrics_hourly

```sql
CREATE TABLE payment_metrics_hourly (
    id                  BIGSERIAL PRIMARY KEY,
    window_start        TIMESTAMPTZ NOT NULL,
    status              VARCHAR(32) NOT NULL,       -- CAPTURED, DECLINED, etc.
    currency            CHAR(3)     NOT NULL,
    decline_reason      VARCHAR(64) NOT NULL DEFAULT '',
    payment_count       BIGINT      NOT NULL DEFAULT 0,
    volume_minor_units  BIGINT      NOT NULL DEFAULT 0,
    UNIQUE (window_start, status, currency, decline_reason)
);
```

**Why this composite unique key?** Each hour can have many rows — one for each
combination of status, currency, and decline reason. This means:
- Successful USD payments in 2pm-3pm → one row
- Declined USD payments (reason: "insufficient_funds") in 2pm-3pm → another row
- No aggregation is lost, and no query needs to parse a denormalized blob

**Why `volume_minor_units` is `BIGINT` not `NUMERIC(19,4)`?** The API wire
format is integer minor units (cents). Rollup counters stay in the same domain
as the API. The ledger uses `NUMERIC(19,4)` because it needs sub-cent precision
for multi-currency rounding; rollup tables don't.

### ledger_metrics_hourly

```sql
CREATE TABLE ledger_metrics_hourly (
    id                  BIGSERIAL PRIMARY KEY,
    window_start        TIMESTAMPTZ   NOT NULL UNIQUE,
    transaction_count   BIGINT        NOT NULL DEFAULT 0,
    entry_count         BIGINT        NOT NULL DEFAULT 0,
    total_debits        NUMERIC(19,4) NOT NULL DEFAULT 0,
    total_credits       NUMERIC(19,4) NOT NULL DEFAULT 0
);
```

**Why `UNIQUE` on `window_start` alone?** Unlike payments (which break down by
status/currency), ledger metrics are platform-wide aggregates. One row per
hour is enough — you don't drill down by account type at the dashboard level.

**Why `total_debits` and `total_credits` separately?** They should always be
equal (balanced transactions). If they ever diverge, you've found a ledger
bug. Having both columns makes this a free integrity signal.

### request_metrics_hourly (histogram buckets)

```sql
CREATE TABLE request_metrics_hourly (
    id                  BIGSERIAL PRIMARY KEY,
    window_start        TIMESTAMPTZ  NOT NULL,
    route               VARCHAR(128) NOT NULL,
    status_class        VARCHAR(8)   NOT NULL,     -- '2xx', '4xx', '5xx'
    hit_count           BIGINT NOT NULL DEFAULT 0,
    le_50               BIGINT NOT NULL DEFAULT 0, -- requests <= 50ms
    le_100              BIGINT NOT NULL DEFAULT 0,
    le_250              BIGINT NOT NULL DEFAULT 0,
    le_500              BIGINT NOT NULL DEFAULT 0,
    le_1000             BIGINT NOT NULL DEFAULT 0,
    le_2500             BIGINT NOT NULL DEFAULT 0,
    le_inf              BIGINT NOT NULL DEFAULT 0, -- all requests (= hit_count)
    UNIQUE (window_start, route, status_class)
);
```

**Why histogram buckets instead of averages?**

AGENTS.md says: "Latency percentiles come from histogram buckets, not stored
averages. Averaging an average is meaningless."

If you store `avg_latency` per hour, and try to get p99 over 24 hours, you'd
average 24 averages. That's not p99 — it's a meaningless number that hides
outliers.

Histogram buckets are **cumulative counters**: `le_100` means "how many requests
completed in 100ms or less." To approximate p99 over any time range, sum the
bucket columns across all the hours, find the bucket where the cumulative count
first exceeds 99% of total, and interpolate. This is exactly how Prometheus
histograms work.

**The `le_*` naming convention** matches Prometheus histogram bucket labels
(`le` = "less than or equal"). The column `le_inf` equals `hit_count` — every
request completes in <= infinity milliseconds.

**Buckets are cumulative, not exclusive.** A 75ms request increments `le_100`,
`le_250`, `le_500`, `le_1000`, `le_2500`, AND `le_inf` — NOT just `le_100`.
This is what makes range aggregation work: you can sum `le_250` across 24 hours
to get "total requests under 250ms in the last day" without knowing anything
about how the sub-buckets were distributed within each hour.

### processed_events (idempotency table)

```sql
CREATE TABLE processed_events (
    event_id     UUID PRIMARY KEY,
    processed_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
```

**Why?** Kafka guarantees at-least-once delivery. A consumer might see the same
event twice (broker crash, rebalance, retry). Before processing an event, the
consumer inserts the event ID here. If the insert fails with
`DuplicateKeyException`, the event was already processed — skip it.

---

## 2. METRICS CONSUMERS

### PaymentMetricsConsumer (already existed from Phase 3)

`metrics-projection/.../consumer/PaymentMetricsConsumer.java`

**Listens to:** `payment.*` (topic pattern — catches `payment.created`,
`payment.captured`, `payment.declined`, `payment.capture_failed`, etc.)

**Does:**
1. Parse the JSON event to extract `status`, `currency`, `amount`,
   `declineReason`
2. Insert into `processed_events` for idempotency — skip on duplicate
3. Truncate the Kafka timestamp to the hour → that's the `window_start`
4. Upsert into `payment_metrics_hourly`: increment `payment_count` by 1 and
   `volume_minor_units` by the payment amount

**The upsert pattern:**
```sql
INSERT INTO payment_metrics_hourly (window_start, status, currency,
                                    decline_reason, payment_count, volume_minor_units)
VALUES (?, ?, ?, ?, 1, ?)
ON CONFLICT (window_start, status, currency, decline_reason)
DO UPDATE SET
    payment_count = payment_metrics_hourly.payment_count + 1,
    volume_minor_units = payment_metrics_hourly.volume_minor_units + ?
```

**Why `ON CONFLICT DO UPDATE` instead of `SELECT` then `INSERT` or `UPDATE`?**
Without upsert, two concurrent consumers processing events for the same hour
would race: both `SELECT` → row doesn't exist → both `INSERT` → one fails.
`ON CONFLICT` handles this atomically at the DB level.

### LedgerMetricsConsumer (new in Phase 3.5)

`metrics-projection/.../consumer/LedgerMetricsConsumer.java`

**Listens to:** `ledger.transaction.posted`

**Requires:** The ledger outbox (new in 3.5 — see section 3 below). Before
this phase, ledger-service had no outbound events.

**Does:** Same pattern as PaymentMetricsConsumer — deduplicate, truncate
timestamp to hour, upsert into `ledger_metrics_hourly`:

```sql
INSERT INTO ledger_metrics_hourly
    (window_start, transaction_count, entry_count, total_debits, total_credits)
VALUES (?, 1, ?, ?, ?)
ON CONFLICT (window_start)
DO UPDATE SET
    transaction_count = ledger_metrics_hourly.transaction_count + 1,
    entry_count = ledger_metrics_hourly.entry_count + ?,
    total_debits = ledger_metrics_hourly.total_debits + ?,
    total_credits = ledger_metrics_hourly.total_credits + ?
```

**Key difference from PaymentMetricsConsumer:** The unique constraint is on
`window_start` alone (not a composite key), because ledger metrics don't break
down by status or currency — they're system-wide aggregates.

### RequestMetricsConsumer (new in Phase 3.5)

`metrics-projection/.../consumer/RequestMetricsConsumer.java`

**Listens to:** `request.metrics` (published by `RequestMetricsInterceptor` in
the BFF — see section 5)

**Does:**
1. Parse event: route, statusClass (`2xx`/`4xx`/`5xx`), latencyMs, timestamp
2. Compute which histogram buckets the latency falls into (cumulative):
   ```java
   int le50  = latencyMs <= 50   ? 1 : 0;
   int le100 = latencyMs <= 100  ? 1 : 0;
   // ... etc
   ```
3. Upsert into `request_metrics_hourly`

**Why no idempotency check on request metrics?** Unlike payments (which are
precious and must never be double-counted), request metrics are best-effort
observability. A duplicate metric event slightly inflates a counter — it
doesn't miscount money. Skipping the `processed_events` check avoids an
extra write per request and keeps the hot path fast.

---

## 3. THE LEDGER OUTBOX (new in Phase 3.5)

### Why ledger-service needed its own outbox

Before 3.5, only `payment-service` published Kafka events (via its outbox).
Ledger-service was a pure consumer — it listened to `payment.captured` and
posted journal entries, but never emitted events of its own.

The metrics pipeline needs to know when a ledger transaction is posted, so
`ledger-service` now has its own transactional outbox.

### Schema

`ledger-service/src/main/resources/db/migration/V5__create_ledger_outbox.sql`

```sql
CREATE TABLE ledger_outbox_events (
    id              BIGSERIAL PRIMARY KEY,
    aggregate_type  VARCHAR(64)  NOT NULL,
    aggregate_id    VARCHAR(128) NOT NULL,
    event_type      VARCHAR(128) NOT NULL,    -- doubles as Kafka topic
    payload         JSONB        NOT NULL,
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT now(),
    published_at    TIMESTAMPTZ               -- NULL = not yet sent
);

CREATE INDEX idx_ledger_outbox_unpublished
    ON ledger_outbox_events (created_at)
    WHERE published_at IS NULL;
```

**Why a partial index (`WHERE published_at IS NULL`)?** The publisher only
queries unpublished rows. Once a row has `published_at` set, it's never read
again (until you need to debug). A partial index excludes published rows, so
the index stays small no matter how many historical events accumulate.

### Publisher

`ledger-service/.../outbox/LedgerOutboxPublisher.java`

```java
@Scheduled(fixedDelay = 1000)   // poll every second
@Transactional
public void publishPending() {
    List<Map<String, Object>> rows = jdbc.queryForList(
        "SELECT ... FROM ledger_outbox_events WHERE published_at IS NULL ...");

    for (Map<String, Object> row : rows) {
        kafka.send(topic, key, payload);
        jdbc.update("UPDATE ... SET published_at = ? WHERE id = ?", ...);
    }
}
```

**Why `@Scheduled(fixedDelay = 1000)` and not `fixedRate`?**
- `fixedRate = 1000`: "start every 1000ms, even if the previous run is still
  going." If the publisher takes 1200ms, runs overlap.
- `fixedDelay = 1000`: "wait 1000ms after the previous run finishes." Runs
  never overlap. For a background poller, this is safer.

**Why poll instead of a DB trigger?** Simpler, portable (no pg_notify),
and the 1-second delay is acceptable for dashboard metrics. The payment
outbox uses the same pattern with a 500ms poll.

---

## 4. REQUEST METRICS INTERCEPTOR (new in Phase 3.5)

`checkout-bff/.../metrics/RequestMetricsInterceptor.java`

The BFF is the only public-facing service — it's the only place where
"end-user request latency" is meaningful. Core services (ledger, payment)
have their own latency, but the user experiences the BFF's total time.

### How it works

```
preHandle()  → stash System.nanoTime() as a request attribute
     ↓
  (controller runs)
     ↓
afterCompletion() → compute latency, publish to Kafka topic "request.metrics"
```

**Why `System.nanoTime()` instead of `System.currentTimeMillis()`?**
`currentTimeMillis()` measures wall-clock time and can jump backwards on NTP
sync. `nanoTime()` is a monotonic clock — it only goes forward, which is
what you want for elapsed-time measurement. The difference matters in
sub-millisecond precision, but more importantly it's the correct tool for
the job.

**Why `afterCompletion` instead of a response filter?** `afterCompletion`
runs even if the controller throws an exception. A servlet filter would
need explicit try/catch to capture error latency.

**The payload format:**
```json
{
  "route": "POST /v1/checkout/sessions",
  "statusClass": "2xx",
  "latencyMs": 42,
  "timestamp": 1729540800000
}
```

`statusClass` is `(status / 100)xx` — we don't break down by exact HTTP code
(201 vs 200 vs 204 are all "success"). This keeps the rollup table's
cardinality manageable.

---

## 5. THE BFF ADMIN LAYER

### AdminAuthInterceptor — how admin auth works

`checkout-bff/.../api/admin/AdminAuthInterceptor.java`

```java
String presented = request.getHeader("X-Admin-Token");
if (presented == null || !MessageDigest.isEqual(
        presented.getBytes(UTF_8),
        adminToken.getBytes(UTF_8))) {
    response.setStatus(401);
    return false;
}
```

**Why `MessageDigest.isEqual()` instead of `.equals()`?**
`String.equals()` short-circuits on the first differing character — it returns
faster for "wrong first character" than "wrong last character." An attacker
can measure this timing difference to guess the token one character at a time
(timing side-channel attack). `MessageDigest.isEqual()` always compares every
byte, taking the same time regardless of where the mismatch is.

**Why a single `X-Admin-Token` header, not OAuth/JWT?** This is a personal
project with no user database. A shared secret (configured via env var
`ADMIN_TOKEN`, defaults to `dev-admin-token` in dev) is proportionate to the
threat model. The AGENTS.md principle: "Authorization is enforced at the BFF
on every admin request."

### AdminWebConfig — the single-matcher pattern

```java
registry.addInterceptor(adminAuth).addPathPatterns("/v1/admin/**");
```

AGENTS.md: "Admin endpoints live under a distinct `/v1/admin/**` prefix so the
authz rule is one matcher, not a per-controller decision." Any new endpoint
under `/v1/admin/` is automatically protected. A public route that reaches
the ledger directly is a bug, not a shortcut — and reviewers can grep for it.

### AdminController — the composition layer

```java
@GetMapping("/overview")
public Map<String, Object> overview() {
    return Map.of("window", ..., "payments", metricsClient.paymentSummary(...));
}

@GetMapping("/metrics/timeseries")
public List<Map<String, Object>> timeseries(metric, from, to, bucket) {
    if (!ALLOWED_METRICS.contains(metric)) throw 400;
    // ...only "payment_count" and "payment_volume" are allowed
    return metricsClient.paymentTimeseries(from, to);
}

@GetMapping("/integrity/balances")
public Map<String, Object> ledgerIntegrity() {
    return ledgerClient.checkIntegrity();
}
```

**Key decisions:**

1. **Metric allowlist** — `Set.of("payment_count", "payment_volume")`. User
   input never reaches SQL or a table name. Even though `MetricsQueryService`
   doesn't use the metric name in queries today, the allowlist prevents a
   future refactor from accidentally introducing injection.

2. **Max range of 31 days** — dashboards that allow unbounded queries are how
   internal tools take down their own backend. 31 days of hourly buckets is
   744 rows maximum — fast to query, fast to render.

3. **15-second cache in MetricsClient** — dashboards poll every 30 seconds.
   Without caching, every tile on the page fires a fresh query to
   metrics-projection. The cache deduplicates: the first tile's fetch warms the
   cache, and subsequent tiles within 15 seconds get the cached response.

### MetricsClient — BFF → metrics-projection proxy

```java
private Object cached(String key, Supplier<Object> fetch) {
    CacheEntry hit = cache.get(key);
    if (hit != null && hit.fresh()) return hit.body;
    Object body = fetch.get();
    cache.put(key, new CacheEntry(body, System.currentTimeMillis()));
    return body;
}
```

**Why in-memory cache, not Redis?** The BFF is a single instance. The cache
just prevents 3 tiles from making 3 identical queries in the same 15-second
window. Redis adds a network hop for a problem that `ConcurrentHashMap`
solves in nanoseconds.

**Stale-on-error not implemented.** If metrics-projection is down, the client
throws and the dashboard shows an error. For a production system you'd want
stale-while-revalidate (return the last good response + refresh in the
background). Noted as future work.

### LedgerAdminClient — BFF → ledger-service integrity proxy

```java
public Map<String, Object> checkIntegrity() {
    return restClient.get()
            .uri("/v1/integrity/balances")
            .retrieve()
            .body(new ParameterizedTypeReference<>() {});
}
```

Simple pass-through. The BFF adds auth; the ledger does the computation.

---

## 6. LEDGER INTEGRITY CHECK (Phase 1 debt, resolved in 3.5)

### The problem

`account_balances` is a projection — derived from `ledger_entries`. It's
updated in the same transaction as the entries (LedgerService.postTransaction),
so it should always be correct. But "should" and "is" diverge in production:
- A bug in balance update logic
- A manual SQL fix that forgot to update the balance
- A DB restore from a backup where entries and balances came from different
  points in time

You need a way to detect drift.

### The read-only integrity check

`ledger-service/.../service/BalanceProjectionService.java`

```java
@Transactional(readOnly = true)
public List<IntegrityResult> checkIntegrity() {
    for (Account account : accountRepository.findAll()) {
        // Replay all entries from zero
        BigDecimal recomputed = BigDecimal.ZERO;
        for (LedgerEntry entry : entries) { /* same math as rebuildForAccount */ }

        boolean drifted = balance.getBalance().compareTo(recomputed) != 0;
        results.add(new IntegrityResult(..., drifted));
    }
}
```

**Why a separate method instead of reusing `rebuildAll()`?**
`rebuildAll()` WRITES — it overwrites balances with recomputed values.
`checkIntegrity()` only READS — it computes what the balance should be and
reports whether it matches, without changing anything. The dashboard calls
this every 60 seconds; you don't want it mutating data on every poll.

**Why `@Transactional(readOnly = true)`?**
1. Tells the DB to optimize (no WAL writes, no row locks)
2. Tells Hibernate not to flush dirty entities
3. Crucially: uses `findById` (no lock) NOT `findByAccountId` (which has
   `@Lock(PESSIMISTIC_WRITE)`). AGENTS.md: "Dashboard reads never touch the
   write path's locks."

**Why `BigDecimal.compareTo()` instead of `.equals()`?**
`new BigDecimal("0.00").equals(new BigDecimal("0.0000"))` returns **false** —
they have different scales. `compareTo()` returns 0 for mathematically equal
values regardless of scale. Always use `compareTo` for financial equality.

### The API endpoint

`ledger-service/.../api/IntegrityController.java`

```java
@GetMapping("/v1/integrity/balances")
public Map<String, Object> checkBalances() {
    List<IntegrityResult> results = projectionService.checkIntegrity();
    boolean healthy = results.stream().noneMatch(IntegrityResult::drifted);
    List<IntegrityResult> drifted = results.stream()
            .filter(IntegrityResult::drifted).toList();
    return Map.of("healthy", healthy,
                  "accountsChecked", results.size(),
                  "driftedAccounts", drifted);
}
```

Response shape:
```json
{
  "healthy": true,
  "accountsChecked": 4,
  "driftedAccounts": []
}
```

Or when drift is detected:
```json
{
  "healthy": false,
  "accountsChecked": 4,
  "driftedAccounts": [
    {
      "accountId": "...",
      "accountRef": "merchant-receivable",
      "recomputed": 15000.0000,
      "stored": 14500.0000,
      "drifted": true
    }
  ]
}
```

---

## 7. THE ADMIN FRONTEND

### Separate Vite build entry (the non-negotiable)

AGENTS.md: "/admin lives in storefront-web but is a separate Vite build entry,
not a lazily-loaded route of the shopper bundle."

**Why this is a security boundary, not just an optimization:**
If admin pages were lazy-loaded React routes in the same bundle:
- Admin code, admin dependencies, and admin route names ship to every shopper
- An XSS in the storefront can reach admin functionality
- An attacker can inspect the admin bundle to discover admin API endpoints

With separate entrypoints, Vite produces two independent bundles. The shopper
bundle literally doesn't contain admin code — it's not deferred, it's absent.

**Implementation — two HTML files, two React apps:**

```
storefront-web/
├── index.html          → src/main.tsx         (shopper app)
├── admin.html          → src/admin/main.tsx   (admin app)
```

`vite.config.ts`:
```ts
build: {
  rollupOptions: {
    input: {
      main: resolve(__dirname, 'index.html'),
      admin: resolve(__dirname, 'admin.html'),
    },
  },
},
```

Rollup traces the import graph from each entry independently. Shared modules
(Tailwind CSS, ThemeProvider) get code-split into shared chunks. Admin-only
modules (Recharts) only appear in the admin bundle.

### AdminGate — token prompt

The admin app wraps everything in `<AdminGate>`, which checks
`localStorage("fincore-admin-token")`. If empty, it renders a password prompt.
Once entered, the token is persisted and every fetch includes it as
`X-Admin-Token`.

**This is UX, not security.** The real security is the BFF's interceptor. If
someone bypasses the gate (inspect element, direct API call), every fetch
returns 401 without the correct token. The gate just prevents the dashboard
from rendering error states on first load.

### DashboardPage — data flow

```
useQuery("overview")  →  fetchOverview()  →  GET /v1/admin/overview
                                                  ↓
                                          AdminAuthInterceptor validates token
                                                  ↓
                                          AdminController.overview()
                                                  ↓
                                          MetricsClient.paymentSummary() [cached 15s]
                                                  ↓
                                          metrics-projection MetricsController
                                                  ↓
                                          MetricsQueryService (JdbcTemplate → SQL)
                                                  ↓
                                          payment_metrics_hourly table
```

TanStack Query handles the lifecycle:
- `refetchInterval: 30_000` — auto-polls every 30 seconds
- `staleTime: 15_000` — data is fresh for 15 seconds (navigate away and back
  quickly → cached response, no refetch)
- `isLoading` state drives skeleton/pulse animations
- `error` state catches `AdminAuthError` and shows a re-auth prompt

### KPI cards

Four headline numbers from `GET /v1/admin/overview`:
- **Total Payments** — sum of all `count` values across statuses
- **Volume** — sum of all `volume_minor_units`, formatted at the render edge
  via `Intl.NumberFormat` (minor units → display string)
- **Success Rate** — `captured.count / total * 100`
- **Declined** — count of payments with status `DECLINED`

### Timeseries chart (Recharts)

- **Library choice:** Recharts — declarative React components (`<BarChart>`,
  `<Bar>`, `<Tooltip>`) instead of imperative canvas calls (Chart.js).
  Fits naturally into JSX.
- **Range selector:** 24h / 7d / 30d buttons change `rangeHours` state,
  which changes the `queryKey`, which triggers a fresh fetch
- **Data shaping:** The API returns one row per (hour, status, currency).
  The chart groups by hour (summing across statuses) to show total volume
  per hour as a bar

### Top decline reasons widget

Rendered from `overview.payments.topDeclines` — the backend already returns
the top 5 decline reasons sorted by count. Simple list with a red badge.

### Ledger integrity tile

- Polls `GET /v1/admin/integrity/balances` every 60 seconds (less frequent
  than overview because the integrity check replays all entries)
- Green checkmark + "All balances consistent" when `healthy: true`
- Red warning + list of drifted accounts when `healthy: false`, showing
  the stored vs. recomputed values

---

## 8. DECISIONS REGISTER

| # | Decision | Why | Alternative considered |
|---|----------|-----|----------------------|
| 1 | Separate Vite build entry for admin (not lazy route) | XSS in storefront can't reach admin code; admin deps don't ship to shoppers | Single SPA with role-based route guards — rejected because the bundle boundary is the security boundary |
| 2 | Histogram buckets for latency (not averages) | Correct percentile math across time windows; matches Prometheus convention | Store min/max/avg/p50/p99 per window — rejected because averaging averages is mathematically wrong |
| 3 | `ON CONFLICT DO UPDATE` upserts in all consumers | Atomic insert-or-update; no race condition between concurrent consumers | SELECT → conditional INSERT/UPDATE — rejected because it races under concurrency |
| 4 | Transactional outbox for ledger events | Consistent: event is written in the same DB transaction as the journal entries | Direct Kafka publish after commit — rejected because of dual-write problem (commit succeeds, Kafka fails = lost event) |
| 5 | `@Scheduled(fixedDelay)` for outbox publisher | Runs never overlap; simpler than CDC (Change Data Capture) | Debezium CDC — correct but heavy infrastructure for a dev project |
| 6 | 15-second in-memory cache in MetricsClient | Deduplicates dashboard tile fetches; single-instance BFF doesn't need Redis | Redis cache — rejected because adding a network hop for a ConcurrentHashMap problem is unnecessary |
| 7 | Read-only integrity check (not rebuildAll) | Dashboard polls every 60s; must not mutate production balances on every poll | Reuse rebuildAll and just check the diff — rejected because it writes even when healthy |
| 8 | `BigDecimal.compareTo()` for financial equality | Scale-independent comparison (`0.00` == `0.0000`); `.equals()` says they differ | `BigDecimal.equals()` — rejected because it's scale-sensitive and financial systems have mixed scales |
| 9 | `MessageDigest.isEqual()` for token comparison | Constant-time comparison defeats timing side-channel attacks | `String.equals()` — rejected because it short-circuits and leaks token info via response timing |
| 10 | No idempotency check on request metrics | Request metrics are best-effort observability; a rare duplicate doesn't miscount money | Use `processed_events` like payment/ledger consumers — rejected because the extra DB write per request isn't justified |
| 11 | `System.nanoTime()` for latency measurement | Monotonic clock; never jumps backwards on NTP sync | `System.currentTimeMillis()` — rejected because wall-clock time can go backwards |
| 12 | Max 31-day query range on timeseries endpoint | Prevents unbounded scans; 744 hourly rows max is fast to query and render | No limit — rejected because unbounded queries are how internal tools take down their own DB |
| 13 | Recharts for charting (not Chart.js) | Declarative React components (`<BarChart>`, `<Bar>`) fit JSX naturally | Chart.js — works but imperative API requires refs and manual lifecycle management in React |
| 14 | Partial index on outbox `WHERE published_at IS NULL` | Publisher only reads unpublished rows; index stays small as history grows | Full index on `created_at` — works but grows linearly with all events, including published ones |

---

## 9. FILE INVENTORY

### New files added in Phase 3.5

**Frontend (storefront-web):**
```
admin.html                                    ← second HTML entrypoint
src/admin/main.tsx                           ← admin React app entry
src/admin/api/adminClient.ts                 ← typed fetch with X-Admin-Token
src/admin/components/AdminLayout.tsx         ← admin header/footer layout
src/admin/components/AdminGate.tsx           ← token login gate
src/admin/pages/DashboardPage.tsx            ← overview + chart + integrity
e2e/checkout.spec.ts                         ← Playwright E2E tests
playwright.config.ts                         ← Playwright configuration
```

**BFF (checkout-bff):**
```
.../api/admin/AdminController.java           ← /v1/admin/* endpoints
.../api/admin/AdminAuthInterceptor.java      ← X-Admin-Token validation
.../api/admin/AdminWebConfig.java            ← interceptor registration
.../client/MetricsClient.java               ← BFF → metrics-projection (cached)
.../client/LedgerAdminClient.java           ← BFF → ledger integrity proxy
.../metrics/RequestMetricsInterceptor.java  ← per-request latency → Kafka
```

**Ledger service:**
```
.../api/IntegrityController.java            ← GET /v1/integrity/balances
.../outbox/LedgerOutboxPublisher.java       ← outbox → Kafka publisher
db/migration/V5__create_ledger_outbox.sql   ← outbox table + partial index
```

**Metrics projection:**
```
.../consumer/PaymentMetricsConsumer.java    ← (already existed, Phase 3)
.../consumer/LedgerMetricsConsumer.java     ← ledger.transaction.posted → rollup
.../consumer/RequestMetricsConsumer.java    ← request.metrics → histogram buckets
.../api/MetricsController.java             ← (already existed, Phase 3)
.../api/MetricsQueryService.java           ← (already existed, Phase 3)
db/migration/V1__create_metrics_schema.sql  ← all three rollup tables
```

---

## 10. HOW TO RUN THE ADMIN DASHBOARD

```bash
# Start infrastructure
docker compose up -d

# Start backend services (from repo root)
gradle :ledger-service:bootRun &
gradle :payment-service:bootRun &
gradle :metrics-projection:bootRun &
gradle :checkout-bff:bootRun &

# Start frontend
cd storefront-web && npm run dev

# Open admin dashboard
open http://127.0.0.1:5173/admin.html

# Default admin token (from application.properties):
# dev-admin-token
```

---

## 11. WHAT'S STILL TODO

- [ ] Ledger integrity tile on the admin dashboard (frontend wired, backend
      `IntegrityController` + `LedgerAdminClient` need to be added to
      `AdminController`)
- [ ] `@EnableScheduling` on ledger-service application class (required for
      `LedgerOutboxPublisher`'s `@Scheduled` to run)
- [ ] Ledger transaction posting needs to write to the outbox table (currently
      `LedgerService.postTransaction()` doesn't insert into
      `ledger_outbox_events` yet)
- [ ] Wire `RequestMetricsInterceptor` into `AdminWebConfig` or a separate
      config class (`registry.addInterceptor(requestMetrics).addPathPatterns("/v1/**")`)
- [ ] Request latency dashboard tile (schema and consumer exist, but no
      query endpoint or UI tile for it yet)
- [ ] Admin dashboard Vitest unit tests (MSW mocks for admin API)
- [ ] Playwright E2E for admin flow (load dashboard, verify tiles render)
