# Architecture Guide — Admin Metrics Dashboard (Phase 3.5, part 2)

Session date: 2026-10-30

Follow-up to `ARCHITECTURE-GUIDE-admin-metrics.md`. That guide covers the
foundations: rollup schema, consumers, ledger outbox, request interceptor,
admin auth and the first dashboard. This one covers the work that finishes
the dashboard: **traffic and ledger tiles, quantiles from histogram buckets,
consumer lag, the staleness signal, rollup rebuild, retention, drill-down
stubs, and the verification that backs it all up.**

---

## TL;DR — the concepts worth remembering

| Concept | One-line summary | Where |
|---|---|---|
| Quantiles from buckets | p50/p95/p99 are interpolated from summed cumulative `le_*` counters, like Prometheus `histogram_quantile()` | `HistogramQuantiles.java` |
| Consumer lag | `log-end offset − committed offset`, summed over partitions. Reports `-1` when unknown, never a fake `0` | `LagService.java` |
| Staleness | `MAX(processed_at)` older than 5 min means the dashboard shows a "metrics stale" banner | `MetricsController.status()` |
| Rebuild | Stop listeners, truncate rollups, rewind the consumer group to earliest, restart. Kafka replays everything. Internal only, not exposed via the BFF | `RebuildService.java` |
| Retention | Hourly rows older than 7 days are merged into `*_daily` tables, then deleted | `RetentionJob.java`, `V2__add_daily_rollups.sql` |
| Ledger drift repair | `BalanceProjectionService.rebuildAll()` overwrites `account_balances` from `ledger_entries` (Java method, no HTTP endpoint) | `BalanceProjectionService.java` |
| One authz matcher | Every new route sits under `/v1/admin/**` and is covered by a parameterized 401 test | `AdminControllerIT.java` |
| Bundle boundary | CI fails if any shopper source file imports from `admin/` | `.github/workflows/ci.yml` |
| Load check | k6 compares checkout p95 with and without heavy dashboard polling | `loadtest/dashboard-vs-checkout.js` |

---

## 1. WHAT CHANGED — THE FLOW

```
DashboardPage (React)
   │  GET /v1/admin/overview            (all tiles + stale flag + lag)
   │  GET /v1/admin/metrics/timeseries  (ONE generic chart endpoint:
   │                                     ?metric=payment_count | payment_volume |
   │                                      request_count | ledger_transactions)
   │  GET /v1/admin/integrity/balances
   ▼
checkout-bff  AdminController ── MetricsClient (15s cache) ── LedgerAdminClient
   ▼
metrics-projection :9095  MetricsController
   ├── /metrics/payments/{summary,timeseries}
   ├── /metrics/requests/{summary,timeseries}   ← NEW
   ├── /metrics/ledger/{summary,timeseries}     ← NEW
   ├── /metrics/status                          ← NEW (staleness, used by /overview)
   ├── /metrics/lag                             ← NEW (Kafka AdminClient, used by /overview)
   └── POST /metrics/rebuild                    ← NEW (replay; internal port only)
```

The browser-facing admin API is just **three routes**. Everything else is
internal to metrics-projection and composed by the BFF.

### `/v1/admin/overview`: one round trip

```json
{
  "window":   { "from": "...", "to": "..." },
  "payments": { "byStatus": [...], "topDeclines": [...] },
  "traffic":  { "byRoute": [...], "errorRate": 0.004,
                "p50ms": 38.2, "p95ms": 210.0, "p99ms": 640.5 },
  "ledger":   { "transaction_count": 120, "entry_count": 240,
                "total_debits": 5400.0000, "total_credits": 5400.0000 },
  "health":   { "status": { "lastProcessedAt": "...", "stale": false },
                "lag":    { "totalLag": 0 } }
}
```

**Why one endpoint for every tile?** The page needs about ten numbers. Ten
requests every 30 seconds means ten auth checks and ten cache lookups, and the
tiles can each come from a different moment. One composed response gives a
consistent snapshot. The generic timeseries endpoint is still separate,
because charts change range on their own.

---

## 2. QUANTILES FROM HISTOGRAM BUCKETS

`metrics-projection/.../api/HistogramQuantiles.java`

### The problem
We store how many requests finished at or under 50/100/250/500/1000/2500 ms
(plus `+Inf`), per hour per route. We never store individual latencies, so
how do we get a p99?

### The algorithm (same as Prometheus `histogram_quantile`)
1. **Sum** each `le_*` column across every hour in the range. Cumulative
   counters can be added. Averages can't.
2. `rank = q × total`, where `total = le_inf`.
3. Walk the buckets and stop at the first one whose cumulative count is at
   least `rank`.
4. **Interpolate linearly** inside that bucket:
   ```
   value = bucketStart + (rank − prevCumulative) / bucketCount × (bucketEnd − bucketStart)
   ```

### Worked example
Buckets for 1,000 requests: `le_50=600, le_100=900, le_250=980, le_500=995,
le_1000=1000, le_2500=1000, le_inf=1000`.

- **p50**: rank 500 falls in bucket 0–50 ms (600 requests).
  `0 + 500/600 × 50 ≈ 41.7 ms`
- **p95**: rank 950 falls in bucket 100–250 ms (80 requests, 900 before it).
  `100 + 50/80 × 150 ≈ 193.8 ms`
- **p99**: rank 990 falls in bucket 250–500 ms (15 requests, 980 before it).
  `250 + 10/15 × 250 ≈ 416.7 ms`

### Edge cases (each has a test)
| Case | Behaviour | Why |
|---|---|---|
| No traffic | `NaN`, which the UI renders as "—" | "0 ms" would claim requests were instant |
| Rank lands in `+Inf` tail | Returns 2500 (highest finite bound) | We can't know how slow the tail is, only that it is over 2.5 s |
| Wrong array length | `IllegalArgumentException` | Guards against a schema/bucket mismatch |

**Accuracy trade-off:** the answer is only as precise as the bucket edges. A
p99 inside 1000–2500 ms could be anywhere in that range. To make it sharper,
add more bucket edges. Don't switch to storing averages.

The test `quantilesMatchBruteForce_withinBucketResolution` produces raw
samples, sorts them to get the exact percentile, and asserts the bucket
estimate falls in the same bucket.

---

## 3. TRAFFIC QUERIES

`MetricsQueryService` (all read-only `JdbcTemplate` against rollups):

- `requestTimeseries`: hits per hour per `status_class`. Feeds the stacked
  traffic chart.
- `requestsByRoute`: total hits per route, highest first.
- `requestLatencyBuckets`: a `long[7]` of summed `le_*` columns, passed to
  `HistogramQuantiles`.
- `errorRate`: `5xx / total`. It uses Postgres `SUM(...) FILTER (WHERE ...)`
  so one table scan gives both numbers, and returns `0.0` when there is no
  traffic instead of dividing by zero.

**Why only 5xx counts as an error:** 4xx is the client's mistake, such as a
validation failure or a bad token. Counting it would let a misbehaving client
set off the platform's error tile.

---

## 4. LEDGER TILES

- `ledgerSummary` / `ledgerTimeseries` read `ledger_metrics_hourly`.
- The dashboard compares `total_debits` and `total_credits` and shows a
  **pass/fail balance badge**. These sums come from events, so a mismatch
  points to a ledger bug or a lost/duplicated event.
- That check is separate from the **integrity tile**
  (`/v1/admin/integrity/balances`), which replays `ledger_entries` against the
  `account_balances` projection. They answer different questions:

| Signal | Question | Source |
|---|---|---|
| Debits vs credits badge | "Did every posted transaction balance?" | Event rollups |
| Integrity / drift tile | "Does the balance projection match the journal?" | Live replay inside ledger-service (read-only) |

### Drift repair
`BalanceProjectionService.rebuildAll()` replays the journal and overwrites
`account_balances`. It is a Java method only; there is deliberately no HTTP
endpoint for it. `BalanceProjectionIT.injectedDrift_isDetected_thenClearedByRebuild`
writes a bad `account_balances` value, checks that integrity reports it, runs
the rebuild, and checks that integrity is green again.

---

## 5. HONEST HEALTH SIGNALS: STALENESS AND LAG

A chart that quietly shows zeros while its consumer is down is worse than an
error. Two signals stop that from happening.

### Staleness (`health.status` in `/v1/admin/overview`)
```java
Instant last = SELECT MAX(processed_at) FROM processed_events;
stale = last == null || now − last > 5 minutes;
```
The BFF puts this into `/v1/admin/overview` as `health.status`, and the
dashboard shows an amber "Metrics stale — last event processed HH:MM" banner.
There is no separate status route; the overview already carries it.

> **Gotcha:** only the payment and ledger consumers write to
> `processed_events`. Request metrics skip idempotency (see part 1). So
> staleness reflects payment/ledger events only. On a quiet system with no
> payments for 5 minutes it reads "stale" even when nothing is wrong. Read it
> as "no money events lately," not "consumer is dead." The lag tile tells
> those two apart.

### Consumer lag (`health.lag` in `/v1/admin/overview`)
```
for each partition the "metrics-projection" group has committed:
    lag = latest offset − committed offset
totalLag = Σ lag          → returned as { "totalLag": n }
```
- Built on a Kafka `AdminClient` bean (`KafkaConsumerConfig`).
- **If lag can't be computed, it returns `totalLag: -1` plus `error`.** The UI
  shows "—" instead of "0". "Unknown" and "healthy" have to look different.
- The two signals together:

| stale | lag | Meaning |
|---|---|---|
| no | ~0 | Healthy |
| yes | ~0 | Quiet: no new events to process |
| yes | growing | Consumers down or stuck. Dashboard numbers are wrong |
| — | -1 | Broker unreachable from metrics-projection |

---

## 6. REBUILD: PROVING ROLLUPS ARE A PROJECTION

`metrics-projection/.../rollup/RebuildService.java`

The AGENTS.md rule says rollups must be rebuildable from the event log. The
rebuild job is how we show that:

```
1. stop every @KafkaListener container   (no writes mid-truncate)
2. TRUNCATE *_hourly, *_daily, processed_events
3. for each partition of group "metrics-projection":
       alterConsumerGroupOffsets → earliest offset
4. restart listener containers           (finally-block: always restarts)
5. Kafka replays → consumers re-upsert → rollups rebuilt
```

**Why stop the listeners first?** A consumer group's offsets can only be
changed while the group has no active members. A consumer that is still
running would also keep writing rows between the truncate and the reset.

**Why truncate `processed_events` too?** Otherwise every replayed event would
be treated as a duplicate and skipped, and the rollups would stay empty.

**How to trigger it:** `POST http://localhost:9095/metrics/rebuild` on
metrics-projection's internal port. It is **not** exposed through the BFF:
it's destructive (wipes every rollup table) and the plan only asks for the job
to exist, not for an admin button. It returns `{"rebuild": "started"}`;
replay runs asynchronously, so numbers fill back in over a few seconds (the
BFF cache may serve the old numbers for up to 15 s).

**Limits worth knowing:**
- A rebuild can only recover what Kafka still holds. If topic retention is
  shorter than the history, older data is gone for good, and that includes
  the daily rollups the rebuild just truncated. For a real system, set the
  `payment.*` / `ledger.*` topics to compacted or infinite retention, or
  archive events.
- It is destructive and has no confirmation or audit record, which is why it
  stays on the internal port.

`MetricsRollupIT.eventsRollUp_andReplayDoesNotDoubleCount` publishes a known
set of events, asserts the exact rollup rows, publishes the **same** events
again, and asserts the rows haven't changed. That is the idempotency
guarantee.

---

## 7. RETENTION: HOURLY TO DAILY

`V2__add_daily_rollups.sql` adds `payment_metrics_daily`,
`ledger_metrics_daily` and `request_metrics_daily`. They mirror the hourly
tables, with `day DATE` instead of `window_start` and the same unique keys.

`RetentionJob` runs `@Scheduled(cron = "0 30 * * * *")`. That needs
`@EnableScheduling`, which is now on `MetricsProjectionApplication`. Each run
does this inside **one transaction**:

```sql
INSERT INTO *_daily SELECT window_start::date, ..., SUM(...)
FROM *_hourly WHERE window_start::date < cutoff GROUP BY ...
ON CONFLICT (...) DO UPDATE SET col = daily.col + EXCLUDED.col;
DELETE FROM *_hourly WHERE window_start::date < cutoff;
```

**Key ideas**
- **Histogram buckets roll up cleanly.** Summing `le_*` across 24 hours still
  gives a valid histogram for the day, so quantiles stay correct after
  downsampling. Stored averages couldn't be rolled up like this.
- **Merge, then delete, in one transaction.** If the job crashes it rolls
  back. Nothing is counted twice and nothing is lost.
- `ON CONFLICT ... + EXCLUDED` makes the merge additive, so a day that is
  merged across several runs adds up correctly.
- Cutoff is `today(UTC) − 7 days`. `HOURLY_RETENTION_DAYS = 7`.

> **Known gap:** `MetricsQueryService` only reads the `*_hourly` tables. The
> dashboard's 30-day range shows only the last ~7 days, because older data has
> moved to `*_daily`. Fix: route ranges older than the cutoff to the daily
> tables, or `UNION ALL` hourly and daily with `bucket=day`.

---

## 8. FRONTEND CHANGES

- **Overview page sections:** Traffic (hits over time, top routes, error rate,
  p50/p95/p99), Payments (volume/count, funnel by status, approval vs. decline,
  top declines), Ledger & health (transactions posted, debits vs. credits
  badge, drift, consumer lag).
- **Polling:** overview every 30 s and integrity every 60 s. Integrity replays
  the whole journal, so it is polled less often.
- **Honest states:** a "No data for this range" empty state, the stale banner,
  and "—" for `NaN` quantiles and unknown lag.
- **Navigation:** `AdminLayout` adds a tab bar (Overview / Traffic / Payments /
  Ledger). The drill-down routes render `StubPage` ("ships in Phase 5"). The
  routes are in place now so Phase 5 can fill them in without touching the
  layout.
- `adminClient.ts` gets typed `TrafficSummary`, `LedgerSummary`, `LagInfo`,
  `MetricsStatus`. All three charts go through one `fetchMetric(metric, …)`
  helper that calls the generic timeseries endpoint.

> **Gap:** chart axes use `toLocaleTimeString()` (the viewer's local
> timezone), while rollup windows are UTC. The "every chart labels its
> timezone and window" requirement is not met yet.

---

## 9. SECURITY AND BOUNDARY CHECKS

### Authz on every route
`AdminControllerIT.everyGetRoute_withoutToken_returns401` is a
`@ParameterizedTest` over every route under `/v1/admin/**` (overview,
timeseries, integrity). **When you add a new admin route, add it to that
list.**

### Bundle boundary in CI
```bash
grep -rnE "from ['\"][^'\"]*admin/" src --include='*.ts' --include='*.tsx' \
  | grep -v '^src/admin/'
```
Admin code can import shared shopper modules (theme, money). **Nothing outside
`src/admin/` may import admin code.** This is a source-level guard, so the
mistake fails CI before it can reach a bundle. It doesn't inspect the built
chunks, and a dynamic `import()` of admin code would still need review.

---

## 10. LOAD CHECK: DOES THE DASHBOARD SLOW CHECKOUT?

`loadtest/dashboard-vs-checkout.js` (k6)

| Scenario | Time | Load |
|---|---|---|
| `checkout_baseline` | 0–1 min | 5 checkouts/s (create → pay `4242…` → poll) |
| `checkout_contended` | 1–2 min | same 5 checkouts/s |
| `admin_polling` | 1–2 min | 50 VUs polling **every** tile once per second (30–60× the real rate) |

Thresholds: checkout p95 < 1 s in both phases, and over 99% of checkout
checks pass. **Compare `phase:baseline` with `phase:contended` p95.** Rollup
tables, non-locking reads and the BFF cache together should keep the
difference close to zero.

```bash
k6 run loadtest/dashboard-vs-checkout.js
BFF=http://localhost:8089 ADMIN_TOKEN=dev-admin-token k6 run loadtest/dashboard-vs-checkout.js
```

The integrity tile is the one to watch. It replays every ledger entry on each
cache miss, so it is the most likely of these reads to show up in the
contended numbers.

---

## 10b. BUG FIXED: DEAD-LETTER LOOP IN `PaymentMetricsConsumer`

**Symptom:** Kafka had 23 topics like `payment.captured-dlt-dlt-dlt-dlt-dlt`.

**Cause:** the consumer subscribed with `topicPattern = "payment\\..*"`. That
regex also matches its **own** dead-letter topics (`payment.captured-dlt`). So
a message that failed went to the DLT, was consumed again from the DLT, failed
again, went to `…-dlt-dlt`, and so on, one new topic per round.

**Fix:** `topicPattern = "payment\\.[a-z_]+"`. Real topic names only use
letters and `_` (`payment.capture_failed`); DLT names contain `-`, so they no
longer match. Verified after restart: the group is assigned only
`payment.{authorized,capture_failed,captured,created,declined,failed}`.

**Lesson:** a pattern subscription must never match the topics your own error
handler writes to. Prefer explicit topic lists where possible.

The leftover `-dlt` topics are harmless now (nothing reads them) and can be
deleted from Kafka UI (http://localhost:8088).

---

## 11. DECISIONS REGISTER (continued from part 1)

| # | Decision | Why | Alternative considered |
|---|---|---|---|
| 15 | Linear interpolation inside a bucket | Same as Prometheus, so the two numbers can be checked against each other in Phase 7 | Return the bucket upper bound: simpler, but always overstates |
| 16 | `NaN` for no observations | "No data" must not look like "0 ms" | Return 0: rejected as a dishonest metric |
| 17 | Lag `-1` when unknown | "Unknown" must not look like "healthy" | Return 0 on error: rejected |
| 18 | Rebuild by rewinding consumer offsets | Reuses the real consumer code path, so the replay is a true end-to-end test | A separate batch reader: a second code path that could drift from the consumers |
| 19 | Hourly → daily after 7 days | Bounded table growth, and buckets stay summable | Keep hourly forever: grows without limit |
| 20 | Merge and delete in one transaction | A crash can't double-count or drop data | Separate steps: risks double-merge on retry |
| 21 | Single composed `/overview` | Consistent snapshot, fewer round trips | One endpoint per tile |
| 22 | Source-level bundle check in CI | Cheap, catches the mistake at import time | Inspect built chunks: stronger, worth adding later |
| 23 | Keep the admin API to 3 routes | One generic timeseries endpoint, stale flag and lag folded into `/overview`, no rebuild buttons. Easier to understand and to secure | A route per chart plus status/rebuild routes: rejected as duplication |
| 24 | Error rate counts 5xx only | Client mistakes shouldn't page the platform | Count 4xx too |

---

## 12. FILE INVENTORY (this session)

**metrics-projection**
```
api/HistogramQuantiles.java               ← bucket → quantile math
api/MetricsController.java                ← + requests/*, ledger/*, status, lag, rebuild (internal)
api/MetricsQueryService.java              ← + traffic, error rate, buckets, ledger queries
consumer/LagService.java                  ← Kafka consumer-group lag (total only)
consumer/KafkaConsumerConfig.java         ← + AdminClient bean
rollup/RebuildService.java                ← truncate + rewind offsets + replay
rollup/RetentionJob.java                  ← hourly → daily rollup
MetricsProjectionApplication.java         ← + @EnableScheduling
db/migration/V2__add_daily_rollups.sql    ← *_daily tables
test/.../HistogramQuantilesTest.java      ← quantile edge cases + brute-force check
test/.../MetricsRollupIT.java             ← publish → assert → replay → unchanged
```

**checkout-bff**
```
api/admin/AdminController.java            ← overview composition, generic timeseries switch
client/MetricsClient.java                 ← + status, lag, request/ledger fetches
test/.../AdminControllerIT.java           ← parameterized 401 on every admin route
```

**ledger-service**
```
test/.../BalanceProjectionIT.java         ← drift injected → red → rebuild → green
```

**storefront-web**
```
src/admin/api/adminClient.ts              ← new types + fetchers
src/admin/components/AdminLayout.tsx      ← tab navigation
src/admin/pages/DashboardPage.tsx         ← traffic / ledger / health sections
src/admin/pages/StubPage.tsx              ← drill-down placeholders
src/admin/main.tsx                        ← /traffic, /payments, /ledger routes
```

**repo**
```
.github/workflows/ci.yml                  ← bundle boundary check
loadtest/dashboard-vs-checkout.js         ← k6 dashboard-vs-checkout load check
```

---

## 13. STILL TODO

- [ ] Query the `*_daily` tables for ranges older than the hourly retention
      cutoff (30-day charts currently show only about 7 days)
- [ ] Label chart timezone (UTC) and window explicitly
- [ ] Staleness signal that covers request metrics too, or document it as
      money events only in the UI
- [ ] Shared `<MetricTile>` / `<TimeSeriesChart>` / range picker extracted so
      the Phase 5 drill-down pages are assembly
- [ ] Inspect built chunks in CI, on top of the source-level grep
- [ ] Run the k6 load check and record baseline vs. contended p95 in
      `docs/performance/`
- [ ] `bucket=day` support on the timeseries endpoint (it only accepts hourly
      today)
