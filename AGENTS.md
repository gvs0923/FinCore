# FinCore — Agent Notes

Production-inspired, event-driven payment & ledger platform. Personal
learning/portfolio project: open-source software and public docs only, no
proprietary employer code, data, or tooling.

## Guiding principle

Follow the phase order below. **Every phase must leave the repo runnable** —
prefer a working vertical slice over a half-built layer. Do not pull work
forward from a later phase just because it's interesting (e.g. Kafka stays out
of `docker-compose.yml` until Phase 3, and there is no frontend until
Phase 2.5 — there is nothing worth rendering before payments exist).

## Build & verify

```bash
gradle build            # system Gradle (brew install gradle), no wrapper committed
gradle test             # unit + Testcontainers integration tests
docker compose up -d    # Postgres + Redis (Kafka added in Phase 3)
```

Frontend (from Phase 2.5 onward; `storefront-web/` is **not** a Gradle module,
so `gradle build` stays pure JVM):

```bash
cd storefront-web
npm ci
npm run dev             # Vite dev server on :5173, proxies /v1 → checkout-bff :8080
npm run typecheck && npm run lint && npm test && npm run build
```

AI service (from Phase 7; `ai-service/` is **not** a Gradle module — Python,
runs on the host on 127.0.0.1:8000):

```bash
cd ai-service && . .venv/bin/activate          # python3.12 -m venv .venv first
pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8000   # GET /health
python -m pytest tests/                        # needs requirements-test.txt
python -m app.scoring.train                    # needs requirements-train.txt
```

- Java 21 toolchain, Spring Boot 4.1.1, Flyway migrations, Gradle multi-module.
- Docker is **Colima**, not Docker Desktop. `build.gradle` points `DOCKER_HOST`
  at `~/.colima/default/docker.sock` and sets `TESTCONTAINERS_RYUK_DISABLED=true`
  (Ryuk doesn't start reliably under Colima's VM; cleanup falls back to
  Testcontainers' JVM shutdown hooks).

## Conventions

- Financial history is append-only: `ledger_transactions` / `ledger_entries` are
  never updated or deleted. Corrections are new reversing transactions.
- `account_balances` is a projection — the only table updated in place, and only
  in the same DB transaction as the journal entries.
- **ADR-001**: `account_balances` rows are created (at zero) when an account is
  created, never lazily on first posting. Lazy creation makes concurrent
  first-time postings race on inserting the same row, with nothing yet to lock.
- Concurrent postings serialize via `PESSIMISTIC_WRITE` on the balance row;
  lock accounts in deterministic `accountRef` order to avoid deadlocks.
- Ledger posting is safe to retry: re-posting the same `reference` is rejected.

### Web / BFF conventions (from Phase 2.5)

- **The browser never talks to a core service.** `ledger-service` and friends
  stay on the internal network; `checkout-bff` is the only public origin and
  owns CORS, rate limiting, and the public contract. A public route that
  reaches the ledger directly is a bug, not a shortcut.
- **No real card data, ever.** Test PANs only (`4242…`). The processor is a
  stub, so this project has **zero PCI scope** — keep it that way: never log,
  never persist a PAN or CVV, store only `brand` + `last4` for display.
- **Money crosses the wire as integer minor units** plus an ISO-4217 currency
  code (`{"amount": 10000, "currency": "USD"}`). No floating-point arithmetic
  in TypeScript; format with `Intl.NumberFormat` at the render edge only. The
  ledger's `NUMERIC(19,4)` is the DB representation, not the API one.
- **One `Idempotency-Key` per checkout attempt**, minted when the checkout
  session is created and reused across every retry, so double-clicks, refreshes
  and network retries cannot double-charge. The UI must not generate a fresh
  key on retry.
- **Treat payment outcomes as asynchronous from day one.** Even while Phase 2
  is synchronous, the UI carries a real `PROCESSING` state and polls for the
  result. This is what stops Phase 3's Kafka conversion from being a frontend
  rewrite.
- **API types are generated from the BFF's OpenAPI spec** and committed — never
  hand-written and never drifting.

### Admin dashboard conventions (from Phase 3.5)

- **`/admin` lives in `storefront-web` but is a separate Vite build entry**, not
  a lazily-loaded route of the shopper bundle. One repo, one dev server, two
  HTML entrypoints — so admin code, admin dependencies and admin route names
  are never served to a shopper. (Chosen over a separate `admin-web` app, but
  the bundle boundary is non-negotiable: it is the only thing that keeps an XSS
  in the storefront from being an admin-shaped XSS.)
- **Authorization is enforced at the BFF on every admin request.** Hiding a nav
  item is cosmetic. Admin endpoints live under a distinct `/v1/admin/**` prefix
  so the authz rule is one matcher, not a per-controller decision.
- **Dashboard reads never touch the write path's locks.** In particular do
  *not* reuse `AccountBalanceRepository.findByAccountId` — it is annotated
  `@Lock(PESSIMISTIC_WRITE)` and a dashboard poll would take `FOR UPDATE` row
  locks against live postings. Query paths need their own explicitly
  non-locking, read-only methods.
- **Aggregates are served from rollup tables, never from live `COUNT`/`SUM`
  over `payments` or `ledger_entries`.** Dashboards are polled; the
  transactional tables are the payment hot path. Rollups are projections and
  must be rebuildable from the event log.
- **Latency percentiles come from histogram buckets, not stored averages.**
  Averaging an average is meaningless and a "p99" derived from per-minute mean
  latency is a lie. Store fixed `le_*` bucket counters per window and compute
  quantiles from the buckets at query time.
- **No PII or PAN data in any metric, dimension, or chart label.** Metrics are
  aggregates; if a tile can be drilled down to one person, it needs the same
  authz and masking as the order detail page.
- **Custom charts do not replace Prometheus/Grafana** (Phase 7). The admin
  dashboard is a product surface for domain metrics; Grafana remains the
  on-call tool for infra alerting. Don't let one delete the other.

---

## Implementation progress (resume point)

Phases 0–2.6 are implemented: ledger API and ADR-001 provisioning, ADR-001
doc, CI, payment-service, checkout-bff, storefront-web. Phase 3 (Kafka event
backbone) is **complete**: outbox, consumers (ledger, notification),
both chaos tests, SSE. Phase 3.5 (admin dashboard & metrics) is mostly
done; see its checklist below for what is left. Phase 7 (AI layer) is
implemented: ai-service (FastAPI, host-run :8000), ML risk scoring with a
rules-only fallback, LLM explanations, Ops Copilot, and recon anomaly
summaries; see "Phase 7 — AI layer" below. Along the way: BFF
`max.block.ms=2000` fixed the 60s hang when Kafka is down (best-effort
request metrics were blocking the request thread), and `e2e/checkout.spec.ts`
was fixed (sync `expect(page.url())` → auto-waiting `toHaveURL`; double-submit
now clicks concurrently via `Promise.allSettled` — a sequential second click
blocked 30s in actionability checks because the pay button detaches on
navigation). Phase 4 (risk engine) is signed off for local demo. Phase 5
(settlement & reconciliation) is implemented on the `settlement` branch; see
"Phase 5 — verification" below and its known gaps.

### Docs to read before touching Phase 5

- `docs/ARCHITECTURE-GUIDE-settlement-service.md`: capture v2 ingestion, fee
  policy, batches and state machines, refunds, refund adjustments, advisory
  locks, reconciliation, ledger postings, BFF routes, admin UI, known gaps.
- `docs/testing/manual-test-cases-phase-5.md`: manual acceptance cases
  (inject historical captures per isolated merchant; never edit dates).

### Docs to read before touching Phase 3.5

- `docs/ARCHITECTURE-GUIDE-admin-metrics.md`: part 1. Rollup schema,
  consumers, ledger outbox, request interceptor, admin auth, first dashboard.
- `docs/ARCHITECTURE-GUIDE-admin-metrics-dashboard.md`: part 2. Quantiles from
  buckets, consumer lag, staleness, rollup rebuild, hourly→daily retention,
  drift repair, authz/bundle checks, known gaps.

### Docs to read before touching Phase 7

- `docs/ARCHITECTURE-GUIDE-ai-service.md`: ML scoring contract and
  guardrails, model artifact/training, explanation validation, copilot
  retrieval + SSE grammar, recon grounding check, BFF routes, admin UI,
  configuration, tests, known gaps.
- `docs/testing/manual-test-cases-phase-7.md`: manual acceptance cases —
  standalone probes (health, /v1/score, retrain), ML scoring through
  risk-service (recording, fallback, escalate-only, latency), explanation
  panel, copilot (citations, abort, outage, read-only), anomaly summary,
  authz/CSRF/audit/bundle checks, regression list.

### Phase 7 — AI layer (2026-11-27)

Implemented per the roadmap bullets. Code verified to exist and match the
contracts below; `gradle build`, pytest, and frontend checks not yet re-run
by an agent session this round — run before sign-off.

- `ai-service` (Python 3.12, FastAPI, `uvicorn app.main:app --host
  127.0.0.1 --port 8000`) is **not** a Gradle module and has no
  Dockerfile/Compose/k8s entry yet. `requirements.txt` serves;
  `requirements-train.txt` retrains; `requirements-test.txt` runs pytest.
- LLM provider is any OpenAI-compatible `chat/completions` endpoint
  (`FINCORE_LLM_BASE_URL`, e.g. Ollama `:11434/v1`). **Unset = templates
  only** — the whole layer works with no model at all.
- ML scoring: `risk-service` → `POST /v1/score` with 7 derived features
  (no identifiers), 200 ms connect / 300 ms read, 30 s cooldown breaker.
  Guardrail: ML can only move `ALLOW`→`REVIEW` (≥0.85), never `BLOCK`,
  never relax rules. `ml_probability`/`ml_model_version` persisted per
  decision (risk Flyway `V3`).
- Model artifact `app/scoring/risk_model_v1.json` is a hand-set seed;
  `app/scoring/train.py` fits synthetic data and overwrites it. Serving
  rejects a feature-order mismatch at startup; train and serve share
  `feature_vector`/`ScoreRequest`.
- Explanations: BFF → `POST /v1/explain/risk` sends only structured
  signals (no payment id). LLM output is schema + grounding validated
  (cited rules == fired rules; no unfired rule ids; exact decision word),
  else deterministic template with `fallbackReason` shown in the UI.
- Copilot: Kafka→SQLite FTS5 index keyed by (topic, partition, offset),
  `INSERT OR IGNORE`, commit-after-insert, 14-day prune, topic regex
  excludes `-dlt`. Retrieval = BFF-fetched order/risk records → exact
  payment-id events → FTS5 → Jaeger trace summaries. SSE frames are
  JSON-encoded (`sources`/`token`/`done`/`error`); `done` reports
  `citations`/`unknownCitations` and the UI flags uncited output.
- Recon summary: settlement `GET .../anomaly-aggregates` computes counts,
  same-currency deltas, top-5 refs in SQL; LLM narrates only, and every
  numeral in its output must appear in the aggregates input. Clean runs
  skip the LLM.
- BFF (`AiAdminController`): `GET /v1/admin/orders/{id}/risk-explanation`,
  `GET /v1/admin/settlement/reconciliation-runs/{id}/anomaly-summary`,
  `POST /v1/admin/ai/copilot` (VIEWER, SSE relay, 1 KB flush chunks,
  synthesized error frame, `spring.mvc.async.request-timeout=120s`).
  Audit records `AI_COPILOT_QUERY` without bodies.
- `OpenApiConfig.nullableRefs()` rewrites springdoc nullable `$ref`s to
  `oneOf`; without it `openapi-typescript` drops `| null` on object fields.
- Frontend: `streamCopilot` (fetch-streamed SSE — `EventSource` can't POST
  + CSRF), `GeneratedBadge`, `RiskExplanationPanel` on order detail,
  `AnomalyPanel` on recon page, `/admin/copilot` route + nav. Model output
  renders as plain text only.
- Known gaps: no log store indexed (events/traces/records only), no
  ai-service container/k8s entry, no service-to-service auth beyond
  loopback, no per-admin copilot rate limit, `app/rules.py` rule ids
  mirror `RiskEngine` manually, synthetic training labels only.

### Phase 3.5: latest session (2026-10-30)

Verified: `gradle compileJava compileTestJava`, `:checkout-bff:test`,
storefront typecheck/lint/test all pass; services restarted and smoke-tested
(checkout, decline, SSE, every admin route, 401 without token). Full
`gradle build` (Testcontainers ITs) not re-run this session.

- metrics-projection: `HistogramQuantiles` (p50/p95/p99 from `le_*` buckets),
  `LagService` (`{"totalLag": n}`, `-1` = unknown),
  `GET /metrics/status` (stale if no processed event in 5 min),
  `RebuildService` (truncate rollups → rewind consumer group → replay;
  internal `POST :9095/metrics/rebuild` only),
  `RetentionJob` + `V2__add_daily_rollups.sql` (hourly → daily after 7 days),
  `@EnableScheduling`, and request/ledger summary + timeseries queries.
- checkout-bff: the admin API is **three routes**, kept deliberately small:
  `GET /v1/admin/overview` (payments + traffic + ledger + health: stale flag
  and lag), `GET /v1/admin/metrics/timeseries?metric=` (one generic chart
  endpoint: `payment_count | payment_volume | request_count |
  ledger_transactions`), `GET /v1/admin/integrity/balances`. No rebuild
  routes and no separate status route; don't add per-chart routes.
- Bug fixed: `PaymentMetricsConsumer` used `topicPattern = "payment\\..*"`,
  which also matched its own `-dlt` topics → failing messages looped into
  `…-dlt-dlt-dlt` topics. Now `"payment\\.[a-z_]+"`. Leftover `-dlt` topics in
  local Kafka are unused and can be deleted from Kafka UI.
- storefront-web: traffic/ledger/health sections, stale banner (reads
  `overview.health.status`), tab nav, `StubPage` drill-downs for `/traffic`,
  `/payments`, `/ledger`.
- Tests: `HistogramQuantilesTest`, `MetricsRollupIT` (replay doesn't
  double-count), `BalanceProjectionIT` (drift → red → rebuild → green), and a
  parameterized 401 test over every `/v1/admin/**` route.
- CI: source-level bundle boundary check (shopper code may not import
  `admin/`).

### Phase 4 — sign-off verification (2026-11-12, uncommitted)

Phase 4 is ready for local-demo sign-off. Verified `gradle build --rerun-tasks`
(all modules and Testcontainers tests), frontend API generation with no schema
change, typecheck, lint (no warnings), 41 Vitest tests, production build, and
6 Playwright tests. This is not a public-production security sign-off: the
localhost-only stub admin token remains until Phase 7.

- Risk engine tests cover amount boundaries, card/IP velocity, new devices,
  country drift, and timezone/language contributions. Normal engine high-amount
  REVIEW is strictly above 1,000,000 minor units; outage fallback REVIEW is
  strictly above 500,000. Fallback decisions use the UNKNOWN score bucket.
- Review approval/rejection and concurrent approvals are covered: exactly one
  capture on approval, 409 for another resolution, no capture on rejection,
  shopper transitions out of REVIEW, and resolved payments leave the queue.
- Live outage acceptance passed at 500,001 minor units with risk-service
  stopped throughout checkout, queue read, approval, and queue reload. Risk
  details degrade to unavailable; capture does not require risk-service.
- Risk summary integration coverage proves decision counts, rule counts,
  score buckets, empty arrays, and redelivery deduplication. The running metrics
  service was rebuilt and restarted; risk overview renders score distribution.
- Admin routes use `/admin` and `/admin/risk`; Vite dev and production preview
  rewrite document requests to the separate `admin.html` entry. Legacy
  `/admin.html` links redirect to `/admin`. A deployed static server must apply
  the same admin HTML fallback separately from the shopper fallback.
- Production builds enforce the emitted shopper chunk graph boundary: neither
  admin modules nor the dev harness may be reachable, including shared chunks.
  The dev harness is routed at `/dev/risk` only in development and visibly
  reports `RISK_BLOCK` when velocity trips.
- Playwright requires the local Docker stack and current backend services.
  It runs with one worker and waits for the test card/IP velocity TTLs before
  each independent scenario group; do not run manual checkouts concurrently.
  Tests never clear Redis counters. They create local test payment history.
- Current service ports: BFF 8089, ledger 9090, payment 9091, metrics 9095,
  risk 9096, settlement 9097 (bound to 127.0.0.1). Frontend `/v1` proxy and
  `generate:api` target BFF 8089.
- `payment-service` test `application.properties` shadows the main one; new
  `fincore.*` properties must be added there too.
- On this workstation, Compose is available as standalone `docker-compose`
  even when the `docker compose` plugin is missing.
- Phase 5 late refunds leave RECONCILED/PAID_OUT batches unchanged. Each
  creates one REFUND_ADJUSTMENT batch linked by original_batch_id and unique
  adjustment_refund_id. Its gross/fees are zero and net is -refunds. Reconcile
  its signed processor row (reference refund:{id}, negative amount, zero fee)
  before simulating recovery; terminal state is RECOVERED, not PAID_OUT.
  Recovery debits merchant payout and credits merchant receivable, offsetting
  the refund reversal without posting it twice. Original fees are retained.
  Refund, refresh, reconciliation, and payout serialize per merchant using
  transaction-scoped PostgreSQL advisory locks; acquire the refund-key lock
  before the merchant lock. Keep this ordering across instances.
- `e2e/settlement.spec.ts` requires settlement-service on 9097 as well as the
  checkout stack. It appends isolated mock historical capture events to Kafka
  for the batch scenario and creates a real stub checkout for the refund UI;
  it does not rewrite capture dates, clear counters, or delete test history.

### Phase 5 — verification (2026-11-18, `settlement` branch)

Verified: `gradle build` (all modules + Testcontainers ITs), storefront
typecheck, lint, 54 Vitest tests, production build, and a live smoke run with
all six services (checkout → CAPTURED, admin overview, balance integrity
healthy, settlement batches, risk queue, 401 without token). Playwright was
not re-run this session.

- `:settlement-service:test` can flake on teardown: the 500 ms
  `OutboxPublisher` keeps polling after the Testcontainers Postgres stops and
  Gradle may lose `in-progress-results-generic.bin`. All tests pass; re-run
  with `--rerun-tasks`. Proper fix: disable scheduling in ITs.
- `payment.captured` is now schemaVersion 2 (adds `merchantId`,
  `processorRef`, `capturedAt`); settlement rejects v1 to the DLT.
  `merchantId` is hard-coded `demo-merchant` in payment-service.
- Batches only for completed UTC days; batch creation and reconciliation are
  manual admin actions *and* scheduled jobs (see below). `UnbatchedSweep`
  only logs.
- Fee policy `USD_2_9_PERCENT_PLUS_30_V1` (half-up), snapshotted per item.
- Ledger: new `REVENUE:PROCESSOR_FEES`, `LIABILITY:MERCHANT_PAYOUT` (V6).
  References: `refund:{refundId}`, `settlement:{batchId}`. Duplicate postings
  throw `DuplicatePostingException`, acknowledged by all ledger consumers.
- BFF admin uses header `X-Admin-Token`. Refund actor is always
  `local-admin` server-side; client-supplied actor is ignored. Upstream
  errors are sanitized by `AdminExceptionHandler`.
- Phase 5 known gaps: full refunds only; payment-service never learns of
  refunds (order stays CAPTURED); DAILY recon compares captures only; a DAILY
  batch with net ≤ 0 can't be paid out; ledger explorer entries capped at 200.

### Phase 5 — jobs & overview metrics (2026-11-20, `settlement` branch)

Phase 5 checklist complete. Verified `:settlement-service:test`,
`:checkout-bff:test`, API regeneration, typecheck, lint, 57 Vitest tests,
production build, and **all 9 Playwright tests** (checkout + settlement specs)
against the live stack.

- `SettlementJobs` holds the logic, `SettlementJobScheduler` the triggers
  (`@ConditionalOnProperty fincore.settlement.jobs.enabled`, default true in
  main properties). Every settlement IT must set
  `fincore.settlement.jobs.enabled=false`. Otherwise the poller reads the real
  inbox. (`spring.task.scheduling.enabled` is not a real switch.)
- Daily batches: cron `0 15 0 * * *` UTC. Creates/refreshes the DAILY batch
  for every (merchant, currency, completed UTC day) with unbatched captures in
  the last 7 days, via `createOrRefresh` (same advisory lock, idempotent).
- Reconciliation inbox: polled every 60 s at
  `~/.fincore/processor-reports` (`FINCORE_SETTLEMENT_REPORT_INBOX`). Files
  are `settlement_{merchantId}_{currency}_{yyyy-MM-dd}.csv`, same CSV format as
  the UI (`ProcessorReportCsv` mirrors `processorCsv.ts`). A file is claimed by
  an atomic move to `processing/`, then moved to `processed/` (run recorded,
  clean or break) or `failed/` (bad name/CSV, already reconciled…). Producers
  must write elsewhere and rename in. reportRef = file name. DAILY only;
  REFUND_ADJUSTMENT reports stay manual. A crash mid-file leaves it in
  `processing/` (not auto-retried).
- Overview: `GET /internal/settlement/summary?from&to` (settlement-service,
  31-day max) → BFF `overview.settlement` (best-effort, `null` when
  settlement-service is down, 15 s cache) → `SettlementSection` on the
  dashboard. Batch counts by kind/status are current state; refunds,
  payouts (DAILY PAID_OUT by `paid_out_at`), recon runs and breaks are for the
  24 h window. Live SQL over settlement's own small tables, not a rollup.

### Phase 6 — security integration notes (2026-11-24)

- BFF defaults to the `local` profile and loopback binding. Only
  `application-local.properties` permits HTTP session cookies and the demo
  OIDC client secret. Non-local/non-test profiles require HTTPS public/issuer
  URLs, secure cookies and a non-demo secret. Set `FINCORE_PUBLIC_BASE_URL`
  and `FINCORE_OIDC_CLIENT_SECRET` explicitly outside local development.
- OIDC callback, successful login and logout use the configured public base,
  not the reverse proxy's upstream Host. The default public origin remains
  `http://127.0.0.1:5173`. Keycloak startup imports do not update existing
  realms; reconcile existing clients explicitly without deleting the realm.
- The finance-role demo account is `admin`; it is not a superuser and cannot
  resolve risk reviews. Playwright setup saves separate finance, analyst and
  viewer sessions. An anonymous `playwright.request.newContext` must explicitly
  pass an empty storageState, otherwise it inherits test authentication.
- BFF now requires PostgreSQL for `checkout_bff.audit_events`, with its own
  Flyway schema/history. Tests use isolated H2. Admin mutations record an
  intent before forwarding and an outcome afterward; unavailable intent
  storage returns 503 without executing the action. Audit rows never contain
  bodies, query strings, display names or arbitrary URL paths. Refund actor
  comes from the authenticated subject, never a client field or local stub.
- REST clients must use Boot's injected `RestClient.Builder`; Boot 4 requires
  `spring-boot-starter-restclient` for that auto-configuration. Browser pay
  requests send W3C traceparent; payment outbox V6 persists it and the publisher
  restores it before Kafka observation, so the scheduled boundary keeps the
  original trace. OTLP trace/metric export is opt-in via
  `FINCORE_TRACING_EXPORT_ENABLED` / `FINCORE_METRICS_EXPORT_ENABLED`.
- Build executable JARs before starting services. Do not overwrite a running
  service's bootJar: Boot's nested-JAR classloader can fail lazy class loads
  after the archive is rebuilt. Stop, build, then restart with Java 21.
- Vite dev CSP uses a nonce for its injected scripts/styles. Production preview
  and the BFF use strict self-only script/style policies without unsafe-inline.
  A deployed static server must supply the equivalent HTML response headers.
- Compose source binds every published port to loopback. Applying this to an
  existing stack requires data-preserving container recreation: Keycloak data
  is currently container-local; do not recreate it blindly. The user explicitly
  deferred live container recreation in this session.

### Phase 6 — observability & audit (2026-11-24, `observability-metrics` branch)

Verified `gradle build` (all modules + ITs), storefront typecheck/lint/63
Vitest tests.

- Every Boot service gets actuator + OTel + restclient + prometheus via the
  root `subprojects` block. Management port = app port + 10000, loopback only
  (BFF 18089 … notification 19098); `/actuator/prometheus` is never on the
  public port. `management.tracing.sampling.probability=1.0` locally;
  test props set `management.server.port=0` + sampling `0.0`.
- Services without a test `application.properties` (settlement, metrics,
  notification) now have one that copies main + test overrides — a fixed
  management port collides across IT Spring contexts.
- `ObservationPredicate` drops `tasks.scheduled.execution` spans in payment,
  ledger, settlement, metrics — the 500 ms pollers would drown real traces.
- Outbox traceparent: settlement V8 + ledger V7 add the column; `OutboxTrace`
  (copied per service) resumes the request trace at publish time. Payment
  already had its own (JPA `@PrePersist` + W3C extract) from the security slice.
- `OutboxMetrics` gauges (`fincore.outbox.pending`, `fincore.outbox.oldest.age`)
  exist per outbox table; `fincore.payments.outcome{outcome}` counts
  CAPTURED/DECLINED after commit only.
- Compose adds Jaeger (:16686, OTLP :4318), Prometheus (host :9099) and Grafana
  (:3000). Prometheus scrapes `host.docker.internal:<mgmt-port>` — services
  run on the host, not in containers. Dashboards/datasources provisioned as
  code under `infra/grafana`.
- Browser mints a W3C `traceparent` per API call; `ApiError` carries the trace
  ID and the checkout failure screen shows a 12-char support reference.
  `EdgeSamplingConfig` makes the BFF ignore the client-sent sample flag.
- Actor propagation: BFF `RestClientCustomizer` sets
  `X-Fincore-Actor-{Subject,Name,Roles}` on every internal call when an admin
  is authenticated. Settlement and payment have `ActorArgumentResolver` (400
  if absent/unsafe/`system:`) writing to append-only `*_audit_events` tables
  (update/delete/truncate triggers). `AuditLog.record` is
  `Propagation.MANDATORY` — same transaction as the change. Internal jobs use
  `Actor.system("...")`; refund `actor` left the request body for headers.

### Pre-Phase 5 hardening (2026-11-12)

- Request metrics use Spring's matched route template, not concrete session
  URLs; missing patterns use `UNMATCHED`. Existing historical rollups are not
  rewritten by this change.
- Concurrent first submissions exposed an idempotency-key insertion race:
  the payment captured but the BFF could show failure after the losing request.
  Provision keys with `INSERT ... ON CONFLICT DO NOTHING`, then acquire a
  pessimistic write lock before reading/processing the payment. Keep both
  operations inside the payment transaction; this must work across instances.
- Checkout E2E now forces concurrent upstream submissions and checks one
  payment, one distinct idempotency key, one capture, one journal transaction,
  and two entries. Declines check the payment state and zero captures,
  transactions, and entries, scoped by the checkout session's merchant ref.

### Slices 7–9 — containers and kind (2026-11-24)

- PAN message converters in checkout-bff and payment-service mask Luhn-valid
  13–19 digit candidates. This is a backstop, not permission to log bodies;
  throwable messages and stack traces are not masked.
- Risk IP and device Redis keys use namespaced HMAC-SHA256 tokens (first
  16 digest bytes). Set `FINCORE_RISK_PSEUDONYM_KEY` consistently in the risk
  service and Playwright environment. Rotating it resets recognition and
  velocity state; old raw keys expire under their existing TTLs.
- `docker-compose --profile apps up -d --build` adds seven JVM services and
  nginx at localhost:8080. Requires Docker Buildx/BuildKit. JVM build image
  matches local Gradle 9.7.1; all apps use Java 21 and uid 10001. On Apple
  Silicon/Colima set `FINCORE_JVM_EXTRA=-XX:UseSVE=0` in a local `.env`.
- Do not blindly run Compose up over existing Keycloak: imports do not update
  an existing realm, and recreating its container may lose local realm state.
  The realm source now also allows the localhost:8080 callback/logout URLs.
- nginx now emits enforced Content-Security-Policy (self-only scripts/styles).
  Full container-browser acceptance is still pending registry access; do not
  claim it from host Vite tests. Frame denial is enforced separately.
  HTTP local profiles are deliberately not production deployment.
- Settlement ITs disable `fincore.settlement.outbox.enabled`; production defaults
  to enabled. `UnbatchedSweep` follows `fincore.settlement.jobs.enabled`.
  Flyway test connection retries tolerate delayed container port forwarding.
  `SettlementBatchIT` asserts that background poller beans are absent.
- Checkout double-submit dispatches both DOM clicks synchronously; the route
  interceptor still sends two concurrent real upstream requests and asserts
  one capture/journal. Do not await a second Playwright click on a detached
  button, which consumes the test timeout even when checkout succeeds.
- Personal-PC setup needs only public registries/dependencies and normal TLS
  trust; never add company CA/proxy settings or disable TLS checks in this repo.
- Zod schemas set `jitless: true` before construction in both shopper checkout
  and admin CSV parsing. The default code-generation capability probe emits
  a CSP violation even when its eval failure is caught. Cached public nginx
  verified the production shopper with enforced CSP and no console violations.
- Buildx, kind, and kubectl are now installed locally. Public Docker pulls still
  fail certificate verification; kind creation and Jaeger acceptance remain
  blocked, not passed. Homebrew Buildx still needs Docker plugin discovery
  configuration before `docker buildx` is available. No company CA was added.
- kind uses `infra/kind-cluster.yaml`; install Calico before workloads because
  kindnet does not enforce the policies. Populate gitignored
  `infra/k8s/secrets.env` from its example (DB passwords must agree; the demo
  OIDC secret must match the imported realm), load the eight dev images into
  kind, then `kubectl apply -k infra/`. Compose and kind cannot simultaneously
  own host ports 8080/8180. Apply the SVE JVM option via a local Kustomize
  override on affected Apple Silicon VMs, including Kafka and Keycloak.
- Kubernetes is dev-grade: PostgreSQL and Kafka have PVCs; Redis, Keycloak,
  Jaeger and the settlement inbox are ephemeral. Install cluster monitoring
  separately; management port 8081 is denied by default NetworkPolicies and
  needs an explicit monitoring-namespace allow rule before scraping.
- Existing Compose Prometheus targets host-run services. Container-app metrics
  require a separate scrape configuration targeting service names on :8081.
- Verification: full `gradle build`, risk unit tests, frontend typecheck/lint/
  63 tests/build, Compose config, all 36 Kubernetes resource schemas, and real
  nginx HTTP fallback/cache/header checks passed. Full image/cluster smoke is
  pending: Docker Buildx, kind and kubectl are absent; Node in Docker cannot
  trust the npm registry's intercepted certificate (`SELF_SIGNED_CERT_IN_CHAIN`).
  Configure the approved CA/proxy chain; never disable TLS verification.

### Deployment verification — deferred (2026-11-25)

Application checks are green; full deployment sign-off is not yet green.
Revisit these checks later rather than treating them as passed:

- Public Docker image pulls fail certificate validation on this workstation.
  This blocks Jaeger trace verification, full Compose apps-profile acceptance,
  and kind NetworkPolicy testing.
- Buildx, kind, and kubectl are installed, but Buildx still needs Docker plugin
  discovery configured.
- Kubernetes needs its untracked local `infra/k8s/secrets.env`, populated from
  the example before applying manifests.
- Existing Keycloak/database state was preserved. Device security settings
  were not changed; no company certificates, VPN dependencies, or TLS bypasses
  were added.
- Resume deployment verification with working public-registry access, such as
  on a personal PC with a standard Docker installation. Keep TLS verification
  enabled and back up Keycloak state before recreating existing containers.

### Slices 11–12 — local load tests and cost-safe CI

- `loadtest/dashboard-vs-checkout.js` obtains a client-credentials viewer token
  from Keycloak; no X-Admin-Token. Token lifetime must cover the two-minute run.
  `loadtest/browser-checkout.js` uses k6 browser and real shopper headings;
  REVIEW/FAILED are valid handoffs and time-to-heading is a separate trend.
- `docs/performance/README.md` is the sole unignored performance doc and holds
  the manual kind chaos runbook/results template. No fault has been executed
  and no checkout load measurement has been claimed. Faults require explicit
  operator approval; never target a paid cloud cluster.
- New image jobs and the storefront budget/Lighthouse steps run only when
  `github.event.repository.private == false` on standard Ubuntu runners.
  No image pushes, remote build caches, Docker record uploads or Lighthouse
  service uploads. Existing private-repo CI behavior is not changed.
- Frontend: `npm run build && npm run check:bundle`; `npm test` now runs 63
  Vitest tests plus four Node budget-checker tests. Gzip static-import budgets
  are 145 KB shopper / 241 KB admin (measured 131.8 / 218.7 KB initially).
  Dynamic imports and CSS are excluded; shared JS is counted once per entry.
- `npm run lighthouse` needs Node >=22.19 and installed Chrome. The default
  terminal has Node 20; the Homebrew Node binary is newer and was used only for
  Lighthouse. Newer Node WebStorage globals can break existing jsdom tests;
  Node 20 tests pass and CI remains on Node 22.
- Verified frontend typecheck/lint/build, all 67 tests, bundle checks, k6
  inspect for both scripts and workflow cost guards. Three local Lighthouse
  runs passed all assertions with performance/accessibility both 100 after
  correcting footer contrast and catalogue heading hierarchy. Reports remain
  local under ignored `.lighthouseci/`, also excluded from Docker contexts.
- npm audit still flags pre-existing packages (including undici, Vite, Zod
  and fast-uri at unchanged lockfile versions); no broad dependency upgrade
  or audit-force workaround was performed as part of this slice.

### Known gaps (pick up here)

- ~~`MetricsQueryService` reads only `*_hourly`~~ — fixed: the three
  timeseries queries `UNION ALL` with `*_daily` (hourly and daily partition
  cleanly, so old ranges return day-granularity points). Summary endpoints
  (`paymentSummary`, `topDeclineReasons`, `ledgerSummary`, latency buckets)
  still read hourly only — fine for now since the overview uses short ranges.
- Staleness reads `processed_events`, which request metrics never write. A
  system with no payments looks "stale". Use it together with consumer lag.

---

## Roadmap

### Phase 0 — Setup (Week 0)
- [x] Create repo, `README.md` skeleton
- [x] Monorepo decided (services as Gradle modules)
- [x] Spring Boot multi-module Gradle project + Docker Compose (Postgres, Redis)
- [ ] `AGENTS.md` (this file) and `docs/` tree: `architecture`, `decisions`,
      `reliability`, `performance`, `security` — ADR-001 is referenced by the
      README but not yet written down
- [ ] GitHub Actions CI (build + test on push)
- [ ] Kafka + Kafka UI in Compose — deliberately deferred to Phase 3

### Phase 1 — Ledger core (Weeks 1–2)
- [x] Schema: `accounts`, `ledger_transactions`, `ledger_entries`
      (double-entry), Flyway `V1__create_ledger_schema.sql`
- [x] Ledger Service: post transaction → balanced journal entries, application
      check that `sum(debits) == sum(credits)`
- [ ] Enforce the same invariant as a **DB constraint/trigger** (currently
      application-level only)
- [x] Balance projection table (`account_balances`), read-optimized
- [ ] Rebuild-from-entries routine for the projection
- [x] Unit + Testcontainers integration tests proving the invariant holds under
      concurrent writes (`LedgerServiceIT`)

### Phase 2 — Payment state machine (Weeks 3–4)
- `payments`, `payment_attempts` tables and state machine
  CREATED→VALIDATED→AUTHORIZED→CAPTURED→SETTLED plus failure paths, with
  explicit transition guards
- `POST /v1/payments` with `Idempotency-Key` header, `idempotency_keys` table,
  dedupe logic
- Mock/stub external processor client
- Payment Service → Ledger Service on capture (synchronous first, no Kafka yet)

### Phase 2.5 — Checkout demo & BFF (Weeks 4–5)

The first user-visible slice: a fake merchant storefront that drives real
payments through the platform end to end. Numbered 2.5 rather than renumbering
Phases 3–7, so existing references to "Phase 3 = Kafka" stay valid.

**Prerequisite (carried over from Phase 1 — do this first):** `ledger-service`
currently exposes *no* HTTP API and has no account-creation path, so ADR-001's
zero-balance provisioning is unimplemented and `LedgerService` still lazily
falls back to `new AccountBalance(...)`. The demo needs real accounts, so:
- [ ] `POST /v1/accounts` + `GET /v1/accounts/{ref}/balance` on ledger-service
- [ ] Account provisioning creates the `account_balances` row at zero in the
      same transaction (ADR-001), then delete the lazy `orElseGet` fallback
- [ ] Seed migration for the demo chart of accounts (customer wallet, merchant
      receivable, fee revenue, processor clearing)

**`checkout-bff` module** (Spring Boot, port 8080 — the only public origin):
- [ ] `POST /v1/checkout/sessions` → creates a session (cart, amount in minor
      units, currency), mints and stores the `Idempotency-Key`, returns an
      opaque session id. The amount is authoritative **server-side**; the
      browser may not send a price it chose itself.
- [ ] `POST /v1/checkout/sessions/{id}/pay` → forwards to payment-service with
      the session's stored idempotency key
- [ ] `GET /v1/checkout/sessions/{id}` → polling endpoint returning
      `PROCESSING | SUCCEEDED | FAILED` plus a display-safe reason
- [ ] Stable public error envelope (`type`, `code`, `message`) that never leaks
      internal exception names, stack traces, or upstream service identities
- [ ] OpenAPI spec published at `/v3/api-docs`; CORS locked to the storefront
      origin; per-session and per-IP rate limits via Redis
- [ ] Sanity guard: BFF has no DB of its own beyond session state — it is a
      composition layer, not a second source of truth

**`storefront-web` module** (Vite + React + TypeScript):
- [ ] Scaffold: Vite, TS strict mode, React Router, TanStack Query, Tailwind,
      Vitest + React Testing Library, MSW for mocked API tests
- [ ] Generate typed client from the BFF OpenAPI spec (`openapi-typescript`),
      commit the output, fail CI if regeneration produces a diff
- [ ] Product catalogue + cart (client-side only, hardcoded products)
- [ ] Hosted checkout page: test-card form with `react-hook-form` + `zod`,
      Luhn-checked PAN, expiry/CVV validation, obvious "test cards only" notice
- [ ] Payment result flow: `PROCESSING` spinner → poll the session endpoint →
      succeeded / failed / needs-review screens, with a disabled-on-submit pay
      button and a visible "retry is safe" path that reuses the same key
- [ ] Accessibility baseline: keyboard-navigable form, labelled inputs, focus
      management on state change, `aria-live` on the result region
- [ ] Vite dev proxy `/v1` → `:8080`; `.env` for the BFF base URL, no secrets
      in frontend env (anything in the bundle is public by definition)

**Verification for the phase:**
- [ ] Playwright end-to-end test: add to cart → pay with `4242…` → assert a
      balanced ledger transaction exists and both balances moved
- [ ] Double-submit test: fire the pay request twice, assert exactly one
      payment and one ledger transaction
- [ ] Declined-card path (`4000 0000 0000 0002`) surfaces a clean failure and
      writes **no** ledger entries
- [ ] `docs/architecture/` diagram updated: browser → BFF → services → ledger

### Phase 2.6 — Storefront polish (Week 5)

Pure frontend phase: make the demo store look like a real product without
touching the payment contract. No backend changes — everything here composes
the existing BFF API.

- [x] Real design system: Tailwind v4 actually imported (`@import "tailwindcss"`
      + `@custom-variant dark`), shared layout with sticky header, consistent
      card/typography/dark-mode styling across every page
- [x] Multi-product catalogue: `src/products.ts` as the hardcoded catalogue,
      responsive grid of product cards
- [x] Cart: `CartContext`/`CartProvider` (context and provider in separate
      files so `react-refresh` lint stays clean), persisted to `localStorage`,
      `/cart` page with quantity steppers, line totals and a checkout button
      that creates one session for the cart total
- [x] Checkout polish: live card preview, card-number auto-grouping and expiry
      auto-slash formatting (zod `preprocess` strips spaces before Luhn),
      card-brand detection (Visa/MC/Amex/Discover) sent to `paySession`,
      order summary fetched from the session endpoint
- [x] Result polish: animated success/failure icons (`stroke-dashoffset` draw
      with `prefers-reduced-motion` fallback), receipt card with description,
      total and payment id, "back to store" links on every terminal state
- [x] Dark mode: `ThemeContext` toggling `.dark` on `<html>`, persisted to
      `localStorage`, defaults to `prefers-color-scheme`
- [x] Money displayed via `Intl.NumberFormat` (`src/lib/money.ts`) — minor
      units on the wire, formatted only at the render edge

### Phase 3 — Event backbone (Weeks 5–6)
- [x] `outbox_events` table + transactional outbox pattern in Payment Service
- [x] Kafka topics (`payment.created`, `payment.captured`, …) + outbox publisher
- [ ] Convert Ledger and Notification into Kafka consumers (idempotent consumers,
      dead-letter topic)
      - [x] Ledger: `PaymentCapturedConsumer` (dedupe on `payment:{id}`
            reference) + DLT via `KafkaConsumerConfig`
      - [x] **Notification: done.** `notification-service` module, `NotificationConsumerIT` green (plan was:)
            - New `notification-service` Gradle module (add to `settings.gradle`)
            - Consume `payment.captured`, `payment.declined`,
              `payment.capture_failed` with its own group id
              (`notification-service`)
            - Idempotent: payload has no event id, so derive one as
              `UUID.nameUUIDFromBytes(paymentId + ":" + topic)` (same as
              `PaymentMetricsConsumer`) and insert with
              `ON CONFLICT (event_id) DO NOTHING`; skip if 0 rows
            - Stub sender: log only, no real email. Log payment id, merchant
              ref, amount, currency — never PAN/CVV. The payload carries no
              customer email and no `declineReason`
            - DLT: copy ledger's `KafkaConsumerConfig` (3 × 1s retries →
              `DeadLetterPublishingRecoverer`). Spring Kafka 4.1.1 names the
              DLT `<topic>-dlt` (e.g. `payment.captured-dlt`), not `.DLT`
            - Shared `fincore` DB: own Flyway table
              (`notification_schema_history`) with `baseline-on-migrate=true`,
              `baseline-version=0`, like metrics-projection
            - Testcontainers IT (copy `MetricsRollupIT` setup): duplicate event
              → one notification; malformed message → lands on the DLT
- [x] Chaos test #1: kill Kafka/broker mid-flow, verify no lost/duplicated events
      (`KafkaChaosIT` — pauses the broker container, outbox drains on resume)
- [x] **Web**: replace checkout polling with SSE (`GET /v1/checkout/sessions/{id}
      /events`) on the BFF, keeping polling as the documented fallback for proxies
      that buffer SSE. Capture is now genuinely async, so the storefront's
      `PROCESSING` state becomes load-bearing — add a timeout screen ("still
      processing, we'll email you") rather than hanging forever.
      (`CheckoutController.sessionEvents`, 30s → `timeout` event; `ResultPage`
      tries `EventSource`, falls back to polling, renders "Still processing")
- [x] **Web**: chaos test #2 — `docker pause fincore-kafka-1` mid-checkout,
      assert the UI never claims success unless the session is truly
      `SUCCEEDED`, then unpause and poll the session to a terminal state
      (`e2e/checkout.spec.ts`, broker-pause test)

### Phase 3.5 — Admin dashboard & metrics (Weeks 6–7)

Internal console at `/admin`, answering "what is this platform actually doing
right now": traffic, transaction volume, and whether the ledger still balances.
Sits after Phase 3 because the rollups are built from Kafka events. It also
supplies the shell that Phase 5's back-office screens plug into, so there is
one internal console rather than two competing ones.

**Prerequisite (Phase 1 debt) — done:** the integrity page needs the unchecked
"rebuild-from-entries routine for the projection" — without a recompute there
is nothing to compare the projection against, and drift detection is the whole
point of the page.

**`metrics-projection` — rollups fed by Kafka consumers:**
- [x] Flyway migration for hourly + daily rollup tables, keyed by
      `(window_start, dimension…)` with a unique constraint so a replayed event
      upserts instead of double-counting:
      - `payment_metrics_hourly` — count and minor-unit volume by state,
        currency, decline reason
      - `ledger_metrics_hourly` — transactions posted, entries written, total
        debits, total credits
      - `request_metrics_hourly` — hit counts by route + status class, plus
        fixed `le_*` latency buckets (see conventions: buckets, not averages)
- [x] Idempotent consumer on `payment.*` / `ledger.*` topics doing the upserts;
      reuses the Phase 3 dead-letter setup
- [x] Servlet filter / `HandlerInterceptor` in `checkout-bff` recording hits and
      latency buckets, so the request path never blocks on a dashboard write.
      *As built:* `RequestMetricsInterceptor` publishes to Kafka
      `request.metrics` (async send) instead of buffering in Redis
- [x] Rebuild job: drop and replay rollups from the event log, proving the
      projection is derived and not a second source of truth
- [x] Retention: roll hourly into daily after N days, don't accumulate forever
      (`RetentionJob`, N = 7). Queries don't read `*_daily` yet

**`checkout-bff` — admin API under `/v1/admin/**`:**
- [x] `GET /v1/admin/overview` — headline tiles in one round trip
- [x] `GET /v1/admin/metrics/timeseries?metric=&from=&to=&bucket=` — one
      generic, validated endpoint; reject unbounded ranges and cap the returned
      point count rather than letting the browser ask for a year of minutes
      (metric allowlist, 31-day max, `bucket=hour` only so far)
- [x] `GET /v1/admin/ledger/integrity` — global trial balance + projection drift
      (*as built:* `GET /v1/admin/integrity/balances`)
- [x] Stub admin auth (single role, env-configured credentials) clearly marked
      `TODO Phase 7: replace with OIDC + RBAC`. **Never expose this build
      publicly** — the stub is for localhost only.
- [x] Short-TTL caching on aggregate endpoints; dashboards poll, and every tile
      should not be a fresh query

**`storefront-web` — `/admin` (separate Vite build entry):**
- [x] Second Vite entrypoint + admin app shell (sidebar, auth guard, layout),
      sharing the design system but not the shopper bundle
- [x] Recharts + TanStack Query with polling
- [x] **Overview page** (all three areas, one screen, per the chosen priority):
      - *Traffic*: hits over time, requests by route, error-rate %, p50/p95/p99
        from buckets
      - *Payments*: volume and count over time, funnel by state, approval vs.
        decline rate, top decline reasons
      - *Ledger & health*: transactions posted, total debits vs. total credits
        with a pass/fail balance badge, projection-drift count, consumer lag
- [x] Drill-down routes behind each tile (`/admin/traffic`, `/admin/payments`,
      `/admin/ledger`) — stubs are fine here, Phase 5 fills them in
- [x] Honest empty and error states: "no data in range" and "metrics stale as
      of HH:MM" are required, not decorative. A chart that silently renders
      zeroes when the consumer is down is worse than an error.

**Verification for the phase:**
- [x] Testcontainers test: publish a known set of payment events → assert exact
      rollup rows, then replay the same events → assert rollups are unchanged
- [x] Quantiles computed from buckets match a brute-force percentile over the
      raw sample within bucket resolution
- [x] Integrity endpoint goes red when a hand-crafted drift row is injected into
      `account_balances`, and green after the rebuild routine runs
- [x] Authz test: every `/v1/admin/**` route returns 401/403 unauthenticated
- [x] Bundle check in CI: the shopper entry contains no admin chunk
      (source-level import grep; built-chunk inspection still TODO)

### Phase 4 — Risk engine (Weeks 7–8)
- [x] Deterministic rule engine (amount, velocity via Redis counters, new
  device/country) → risk score → ALLOW/REVIEW/BLOCK
- [x] Insert Risk step into orchestration before capture
- [x] Fallback: risk service down → rules-only/conservative decision
- [x] **Web**: `REVIEW` is a first-class checkout outcome — an "order pending
  review" screen distinct from both success and decline
- [x] **Web**: collect device/context signals the risk rules actually consume
  (a stable device fingerprint in `localStorage`, timezone, accept-language)
  and pass them through the BFF. Disclose this on the page; never collect
  anything the rules don't use.
- [x] **Web**: velocity demo harness — a dev-only page that fires N rapid
  checkouts so the Redis velocity rule visibly trips into `BLOCK`
- [x] **Admin**: `risk_metrics_hourly` rollup + a risk section on the overview —
  decisions by outcome (ALLOW/REVIEW/BLOCK), score distribution, which rules
  fire most, and a review queue with drill-down into the triggering signals

### Phase 5 — Settlement & Reconciliation (Weeks 9–10)

**Agreed scope (2026-11-16):**
- Daily settlement batches grouped by merchant and currency; simulated payouts
  only, with no real bank integration.
- Demo USD fee rule: 2.9% + $0.30 per captured payment. Calculate and display
  gross, fees, refunds, and net using integer minor units.
- Full refunds only initially, posted as new reversing ledger transactions.
  Reconcile mock processor CSV reports against internal records and persist
  match, mismatch, and missing-record results; never edit original ledger entries.

- [x] Settlement Service: batch captured payments → gross/fees/refunds/net → state
  machine (DAILY: OPEN→RECONCILED→PAID_OUT; REFUND_ADJUSTMENT:
  OPEN→RECONCILED→RECOVERED)
- **Reconciliation is a feature of `settlement-service`, not its own module.**
  Settlement already owns the batch, the fee maths and the processor-facing
  view, so a separate service would only re-read settlement's tables over HTTP
  to compare them against a file. Reconciliation stays a first-class *concept* —
  it is the detective control over the whole platform — but it ships as a
  package (`…settlement.reconciliation`) with its own tables and its own
  scheduled job, so it can be extracted later if it ever grows a real
  independent life (multiple processors, different cadence, its own scaling).
  *(Package and tables done; the scheduled job is not — imports are manual.)*
- [x] Recon within settlement: ingest a mock processor settlement report → match
  against internal records → classify every row `MATCHED` / `MISMATCHED`
  (amount or fee differs) / `MISSING_INTERNAL` / `MISSING_EXTERNAL`, persisted
  as a dated `reconciliation_runs` + `reconciliation_items` report
- [x] Recon never mutates financial history: a discovered break produces a report
  row and, if a correction is warranted, a new reversing ledger transaction —
  never an edit to the original entries
- [x] **Admin**: merchant back-office screens inside the Phase 3.5 `/admin` shell
  (not a second console) — order list, order detail with its ledger entries,
  settlement batch view (gross/fees/refunds/net), and a reconciliation report
  table. This is where the double-entry work finally becomes visible.
- [x] **Admin**: fill in the `/admin/ledger` drill-down stubbed in Phase 3.5 —
  account browser, per-account entry history, journal view of a transaction
- [x] **Admin**: refund action from order detail, which posts a reversing ledger
  transaction — never an update to the original. First mutating admin action,
  so it needs confirmation, an idempotency key, and an audit record.
- [x] Late refunds against RECONCILED/PAID_OUT batches create separate
  REFUND_ADJUSTMENT batches (V7) instead of editing frozen history
- [x] Scheduled daily batch + reconciliation jobs (`SettlementJobScheduler`;
  see "Phase 5 — jobs & overview metrics" above)
- [x] Settlement/refund metrics on the admin overview

  ### Phase 6 — Security, Observability, Cloud (Weeks 11–13)
- OAuth2/OIDC + RBAC roles, `audit_events` table, PII masking
- OpenTelemetry tracing across services, Prometheus + Grafana dashboards
- Dockerize everything, deploy to Kubernetes (kind/minikube first, then AWS/EKS
  via Terraform)
- k6 load tests + chaos scenarios; record before/after metrics in
  `docs/performance/`
- **Web**: replace the Phase 3.5 stub admin login with the real OAuth2/OIDC
  flow (authorization code + PKCE); `/v1/admin/**` enforces RBAC server-side at
  the BFF, with the UI merely reflecting it — hidden buttons are not authz
- **Admin**: Grafana dashboards land here for on-call alerting; the `/admin`
  charts stay as the product surface. Cross-link the two rather than deleting
  either, and reconcile the two latency numbers — if the custom buckets and
  Micrometer's histogram disagree, one of them is wrong and it matters.
- **Web**: security headers and CSP from the BFF/nginx (no `unsafe-inline`),
  `SameSite=Lax` httpOnly session cookies, no tokens in `localStorage`
- **Web**: propagate W3C `traceparent` from the browser so a checkout click is
  traceable through BFF → payment → ledger in one OpenTelemetry span tree
- **Web**: multi-stage Docker build → nginx image, added to Compose and the
  K8s manifests; Lighthouse and bundle-size budgets enforced in CI
- **Web**: k6 browser-driven checkout scenario alongside the API load tests

### Phase 7 — AI layer (Weeks 14–16)

See `docs/ARCHITECTURE-GUIDE-ai-service.md` and "Phase 7 — AI layer
(2026-11-27)" above. Verification (gradle build, pytest, frontend checks,
live smoke) is pending for this round.

- [x] Python model service (FastAPI) for ML risk scoring, called by Risk
  Engine over internal API; fallback to rules if unavailable.
  *As built:* `ai-service` logistic scorer on :8000 (`POST /v1/score`,
  300 ms budget + 30 s breaker); ML can only escalate `ALLOW`→`REVIEW`,
  model version + probability persisted per decision
- [x] LLM explanation service: structured risk signals → human-readable
  explanation (no free DB access). *As built:* output validated against
  the fired-rule set and decision word; deterministic template +
  `fallbackReason` on rejection or outage; no identifiers ever sent
- [x] Ops Copilot: RAG over payment events/logs/traces → "why did payment
  X fail?". *As built:* Kafka→SQLite FTS5 event index, Jaeger trace
  summaries, BFF-attached order/risk records. **Logs are not indexed** —
  no log store exists; traces carry span exception messages instead
- [x] Reconciliation anomaly summarizer (LLM over mismatch aggregates
  from `settlement-service`'s recon reports). *As built:* aggregates
  computed in SQL; every numeral in the LLM output must appear in the
  input, else template + rejection reason
- [x] **Admin**: risk explanation panel on the order detail page —
  renders the structured signals alongside the LLM prose, so a wrong
  explanation is auditable against the real reasons
- [x] **Admin**: Ops Copilot chat panel (streamed tokens, cited event/log
  sources, read-only). Explicitly label output as generated; no action
  buttons driven by model output. *As built:* `GeneratedBadge`, plain-text
  rendering, uncited/false-citation warnings, abortable stream
- [x] **Admin**: anomaly summaries surfaced on the reconciliation page,
  always alongside the underlying mismatch counts — never replacing them



## Planned modules

| Module                   | Purpose                                            |
|--------------------------|----------------------------------------------------|
| `ledger-service`         | Double-entry ledger, source of financial truth     |
| `checkout-bff`           | Public frontend-facing API (BFF) + admin API        |
| `storefront-web`         | Vite + React: storefront/checkout + `/admin` console|
| `metrics-projection`     | Kafka-fed rollup tables behind the admin dashboard  |
| `payment-service`        | Payment state machine, idempotency, orchestration  |
| `notification-service`   | Kafka consumer: stub (log-only) payment emails — Phase 3 |
| `risk-service`           | Fraud/risk rules engine                            |
| `settlement-service`     | Merchant settlement batches + reconciliation       |
| `ai-service`             | Python ML risk scoring + LLM explanations          |

### Port map

| Port   | Service                                  |
|--------|------------------------------------------|
| `5173` | `storefront-web` — `/` shopper, `/admin` console (two Vite entries, one dev server) |
| `8080` | `checkout-bff` — **only** public origin  |
| `8081` | `ledger-service` (internal)              |
| `8082` | `payment-service` (internal)             |
| `8083` | `risk-service` (internal)                |
| `8084` | `settlement-service` (internal, incl. recon) |
| `8000` | `ai-service` (FastAPI, internal)         |
