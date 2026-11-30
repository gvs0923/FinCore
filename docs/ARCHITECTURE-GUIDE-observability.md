# Architecture Guide — Observability (Metrics, Tracing, Audit)

Session date: 2026-11-24. Branch: `observability-metrics`.

Phase 6 observability slice: Prometheus metrics on every service, end-to-end
distributed tracing (browser → BFF → service → outbox → Kafka → consumer),
and immutable audit rows for every money-moving admin action.

---

## THE BIG PICTURE

```
Browser (storefront-web)
    │  fetch + W3C "traceparent" minted per call (src/lib/tracing.ts)
    ▼
checkout-bff :8089 ────────────┐
    │  RestClient (auto-configured builder) carries
    │  traceparent + X-Fincore-Actor-* headers downstream
    ▼
payment / settlement / ledger / risk / metrics / notification
    │  @Transactional method writes row + outbox row (with traceparent) + audit row
    ▼
@Scheduled OutboxPublisher every 500ms–1s
    │  restores traceparent → named "outbox publish" span → kafka.send()
    ▼
KAFKA (record headers carry traceparent via KafkaTemplate observation)
    │
    ▼
consumers continue the same trace

Every service:   :<app-port>       → public API
                 :<app-port+10000> → /actuator/health, /actuator/prometheus (loopback only)
                                     ▲
                                     │ scrapes every 15s
                              Prometheus :9099 ──► Grafana :3000 (provisioned dashboard)
Traces: OTLP/HTTP ─────────────────► Jaeger :16686
```

Two parallel views of latency exist on purpose: `RequestMetricsInterceptor`
(times the controller) and Micrometer's `http.server.requests` (times the
whole filter chain including Spring Security). Both use the same buckets, so
the gap between them is the security-filter overhead.

---

## 1. Dependencies — root `build.gradle`

Before: only three services had `spring-boot-starter-opentelemetry`, and
actuator/prometheus were added ad-hoc per module. Now one block covers every
Boot service:

```groovy
plugins.withId('org.springframework.boot') {
    dependencies {
        implementation 'org.springframework.boot:spring-boot-starter-actuator'
        implementation 'org.springframework.boot:spring-boot-starter-opentelemetry'
        implementation 'org.springframework.boot:spring-boot-starter-restclient'
        runtimeOnly 'io.micrometer:micrometer-registry-prometheus'
    }
}
```

- **actuator** — `/actuator/health`, `/actuator/prometheus`, Micrometer.
- **opentelemetry** — tracing + `RestClient.Builder`/`KafkaTemplate` instrumentation.
- **restclient** — in Boot 4 the auto-configured, *instrumented*
  `RestClient.Builder` lives here. Injecting it is what makes `traceparent`
  flow between services (see §4).
- **micrometer-registry-prometheus** — exposes `/actuator/prometheus` in
  Prometheus text format.
- `notification-service` also gained `spring-boot-starter-webmvc`: it was a
  pure Kafka consumer with no web server, so it could not serve a management
  port at all. It now binds :8080 (main) and :19098 (management).

---

## 2. `application.properties` — every service

Appended the same block to all seven services (management port varies):
BFF 18089, ledger 19090, payment 19091, metrics 19095, risk 19096,
settlement 19097, notification 19098.

```properties
management.server.port=19091
management.server.address=127.0.0.1                      # loopback only — never public
management.endpoints.web.exposure.include=health,prometheus
management.endpoint.health.probes.enabled=true         # /actuator/health/liveness|readiness
management.metrics.tags.application=${spring.application.name}   # app label on every series
management.metrics.distribution.slo.http.server.requests=50ms,100ms,250ms,500ms,1s,2500ms

management.tracing.sampling.probability=1.0            # Boot default is 10% — you'd lose 9/10 traces
management.opentelemetry.tracing.export.otlp.endpoint=${FINCORE_OTLP_ENDPOINT:http://localhost:4318/v1/traces}

spring.kafka.template.observation-enabled=true         # producer spans + traceparent in record headers
spring.kafka.listener.observation-enabled=true         # consumer spans continue the trace
```

Why a separate management port: `/actuator/prometheus` exposes internal
metrics to anyone who can reach it. Keeping it off the public port means the
public route table doesn't have to defend it — the port simply isn't
published.

Why the flags stay env-gated: tracing/metrics export is opt-in
(`FINCORE_TRACING_EXPORT_ENABLED`, `FINCORE_METRICS_EXPORT_ENABLED`) so tests
and non-observability runs don't spam a dead endpoint. Metrics are pulled by
Prometheus anyway, so OTLP metrics export defaults off everywhere.

### Test properties

Every test `application.properties` gets:

```properties
management.server.port=0
management.tracing.sampling.probability=0.0
```

`management.server.port=0` matters: ITs in one module create *several* Spring
contexts (each Testcontainers config is a different context), and a fixed
management port would collide on the second context. `0` = random free port.

Settlement, metrics-projection and notification-service had **no** test
properties file at all — the main file applied in tests. Each now has
`src/test/resources/application.properties` that copies main plus the test
overrides (same shadowing convention payment-service already used — new
`fincore.*` props must be added in both places).

---

## 3. Dropping noise spans — `ObservationConfig` (4 services)

Spring creates a `tasks.scheduled.execution` observation for every
`@Scheduled` run. The outbox pollers run every 500 ms / 1 s — that's ~2
empty traces per second per service burying the real ones.

```java
// payment, ledger, settlement, metrics-projection — one per service
@Configuration
class ObservationConfig {
    @Bean
    ObservationPredicate skipScheduledTaskObservations() {
        return (name, context) -> !"tasks.scheduled.execution".equals(name);
    }
}
```

`ObservationPredicate` is a Micrometer filter: returning `false` skips the
observation entirely. Scheduled work still runs and still logs — it just
doesn't emit traces.

---

## 4. Propagation that actually works — instrumented `RestClient.Builder`

Instrumentation attaches to **beans**, not objects you `new` yourself. The
auto-configured `RestClient.Builder` (prototype-scoped, one per client) is
what copies `traceparent` into outgoing requests. All six clients already
inject it — that was the fix for "tracing works but every service shows a
separate trace":

```java
public SettlementClient(RestClient.Builder builder,
                        @Value("${fincore.settlement.base-url}") String baseUrl) {
    this.restClient = builder.baseUrl(baseUrl).build();
}
```

`RiskClient`/`RiskAdminClient` layer timeouts on top via
`.requestFactory(new JdkClientHttpRequestFactory(http))` — instrumentation
survives because it's the same builder.

---

## 5. Carrying the trace across the outbox

The outbox writes in the request thread but **publishes later from a poller
thread** — the trace dies at the database unless the context is stored with
the row.

### Schema

- settlement: `V8__outbox_trace_context.sql` — `traceparent VARCHAR(55)` +
  partial index on `(created_at) WHERE NOT published` (the poller's query).
- ledger: `V7__outbox_trace_context.sql` — same column.
- payment: already had `V6` + a JPA `@PrePersist` capture from the security
  slice — kept as-is.

### `OutboxTrace` (copied into settlement and ledger)

Two methods:

```java
public String currentTraceparent()        // inject context → "traceparent" string
public void   inTrace(String tp, String name, Work work)  // extract → child span → run
```

- **Write path** (request thread, inside the transaction): the INSERT gains
  `outboxTrace.currentTraceparent()` — done in `RefundService`,
  `SettlementBatchService.payout`, `LedgerService`.
- **Read path** (poller): the SELECT gains `traceparent`, and the Kafka send
  is wrapped:

```java
outboxTrace.inTrace((String) event.get("traceparent"),
        "outbox publish " + event.get("event_type"),
        () -> kafkaTemplate.send(...).get());
```

`inTrace` extracts the stored context as the **parent**, starts a named
`outbox publish …` span, marks errors on it, and ends it. The
`KafkaTemplate` observation then creates a producer span *under* ours and
writes `traceparent` into the Kafka record headers — the consumer's listener
observation picks it up. Result in Jaeger: one tree
`BFF → service HTTP → outbox publish → kafka → consumer`.

Ledger's publisher also now does `send().get()` inside `inTrace`: before, it
fire-and-forget `send()`ed and marked the row published even if the broker
was down — rows were lost, not just untraced.

Any async handoff (outbox, queue, retry table) needs this answer: *where does
the trace context go while the data waits?* Here: a column next to the
payload.

---

## 6. Two metrics that matter

### `OutboxMetrics` — one per outbox table (settlement, ledger, payment)

```java
Gauge fincore.outbox.pending       // rows WHERE NOT published
Gauge fincore.outbox.oldest.age    // seconds since the oldest unpublished row
```

Count says *how much is queued*; **age says whether anything is moving**. A
stuck outbox with a low count is still a stuck system — `OutboxStuck` alerts
on age > 60 s. The gauges poll the DB lazily at scrape time (Micrometer
calls the lambda each collection), so there's no writer thread to keep alive.

### `fincore.payments.outcome` — payment-service

Inside the `@Transactional` methods that reach a terminal state:

```java
TransactionSynchronizationManager.registerSynchronization(
    new TransactionSynchronization() {
        public void afterCommit() {
            meterRegistry.counter("fincore.payments.outcome",
                                  "outcome", outcome).increment();
        }
    });
```

Counted in `afterCommit`, not inline — a rolled-back transaction is no
outcome. Called at every CAPTURED/DECLINED transition (auth decline,
risk block, capture, review approve/reject). The label stays low-cardinality:
`outcome` only — never paymentId/merchantRef/PII (every distinct label value
is a new time series, and PII in metrics violates the project convention).

---

## 7. The monitoring stack — `docker-compose.yml` + `infra/`

```yaml
jaeger:      :16686 UI, :4318 OTLP/HTTP      (jaegertracing/jaeger:2.5.0)
prometheus:  host :9099 → :9090              (prom/prometheus:v3.2.1)
grafana:     :3000, admin/admin              (grafana/grafana:11.5.2)
```

### `infra/prometheus/prometheus.yml`

Services run **on the host** via Gradle, not as containers — so Prometheus
scrapes `host.docker.internal:<management-port>` (with
`extra_hosts: host-gateway` so it resolves under Colima too). One job, all
seven targets, `metrics_path: /actuator/prometheus`, 15 s interval.

### `infra/prometheus/alerts.yml`

| Alert | Fires when |
|---|---|
| `ServiceDown` | `up == 0` for 2 m |
| `HighServerErrorRate` | 5xx ratio > 5 % for 5 m, per application |
| `CheckoutP99Slow` | checkout p99 > 1 s for 10 m (histogram_quantile over the SLO buckets) |
| `OutboxStuck` | `fincore_outbox_oldest_age_seconds > 60` for 5 m |

### Grafana — provisioned as code

`infra/grafana/provisioning/datasources/datasources.yml` wires Prometheus
(default, `uid: prometheus`) and Jaeger. `provisioning/dashboards/fincore.yml`
loads `dashboards/fincore-services.json`: requests/s, p95 (quantile from the
same SLO buckets), 5xx ratio, oldest outbox row — all labelled by
`application` (the `management.metrics.tags.application` tag).

Dashboards-as-code survives container restarts; anything clicked together in
the UI doesn't. And note the split this keeps: **Grafana answers "is the
system healthy"** (on-call), **`/admin` answers "what is the business
doing"** (operators) — the Phase 3.5 rule, not a duplicate.

---

## 8. Slice 5 — the browser joins the trace

`storefront-web/src/lib/tracing.ts` mints a spec-shaped W3C header per call:

```ts
traceHeaders()  →  { traceparent: "00-<16B hex>-<8B hex>-01" }
traceIdOf(h)    →  the middle field (the trace ID)
```

`src/api/client.ts` attaches it to every fetch and throws a typed error:

```ts
export class ApiError extends Error { readonly traceId: string; }
```

`CheckoutPage` keeps the trace ID on failure and renders
`Support reference: {traceId.slice(0, 12)}` — support pastes it straight
into Jaeger's trace-ID search. Even when a trace isn't sampled, the ID still
lands in every service's log context, so "grep logs for this ref" always
works.

### Don't trust the edge — `EdgeSamplingConfig` (BFF only)

A client can set the `-01` sampled flag on every request to force you to keep
(and pay for) 100 % of traces. The BFF uses a **ratio-based, not
parent-based** sampler:

```java
@Bean
Sampler edgeSampler(@Value("${management.tracing.sampling.probability}") double p) {
    return Sampler.traceIdRatioBased(p);
}
```

Downstream services keep the default parent-based sampler, so they follow
the BFF's decision — no half-sampled traces, no hostile forcing.

---

## 9. Slice 6 — the actor travels downstream, and every mutation is audited

### 9.1 BFF → services: `ActorPropagation`

A `RestClientCustomizer` applies to the shared builder, so **every**
internal call carries identity when an admin is authenticated:

```java
builder.requestInterceptor((request, body, execution) -> {
    Actor.current().ifPresent(actor -> {
        request.getHeaders().set("X-Fincore-Actor-Subject", actor.subject());
        request.getHeaders().set("X-Fincore-Actor-Name",    actor.displayName());
        request.getHeaders().set("X-Fincore-Actor-Roles",   String.join(",", actor.roles()));
    });
    return execution.execute(request, body);
});
```

`Actor.current()` reads the Spring Security context (`user:<sub>` for OIDC
logins, `token:<sub>` for JWT). Shopper calls have no actor → no headers →
nothing breaks.

Consequence: `SettlementClient.refund` no longer sends `"actor"` in the JSON
body — identity comes from the trusted header, which a client can't forge.
`BatchModels.RefundRequest` lost the field; `RefundActorTest` now asserts
the header.

### 9.2 Receiving side: `Actor` + `ActorArgumentResolver` + `AuditLog`

Copied into `com.fincore.settlement.audit` and `com.fincore.payment.audit`
(~60 lines each — a shared JAR would couple release cycles; the contract is
the three header names, documented here).

`ActorArgumentResolver` is a `HandlerMethodArgumentResolver` — controllers
just declare `Actor actor`:

```java
@PostMapping("/{batchId}/payout")
public BatchResponse payout(@PathVariable UUID batchId, Actor actor) { ... }
```

It **fails closed**: missing/unsafe headers (allowlist `[A-Za-z0-9._@:,-]`,
≤160 chars) or a `system:`-prefixed subject → 400. HTTP callers may never
impersonate an internal job.

`AuditLog.record(actor, action, resourceType, resourceId, details)`:

```java
@Transactional(propagation = Propagation.MANDATORY)
```

MANDATORY throws when there's no transaction — so the audit row can never
commit without the change it describes, or the change without its audit row.
It also stamps the current `traceId`, linking every audit row back to its
trace.

### 9.3 The tables — append-only at the database, not just in Java

`V9__create_settlement_audit_events.sql` / `V7__create_payment_audit_events.sql`
(same shape, prefixed names — all services share `fincore.public`):

```sql
id, occurred_at, actor_subject, actor_name, actor_roles,
action, resource_type, resource_id, details JSONB, trace_id
+ indexes on (resource_type, resource_id, occurred_at DESC) and actor
+ triggers raising an exception on UPDATE / DELETE / TRUNCATE
```

The trigger is a speed bump, not a vault (the table owner can drop it) —
real immutability would need a separate DB role with only INSERT+SELECT.

### 9.4 What gets audited

| Where | Action | Actor source |
|---|---|---|
| `SettlementBatchService.createOrRefresh` | `BATCH_CREATE_OR_REFRESH` | header or `Actor.system("daily-batch-job" / "report-inbox")` |
| `SettlementBatchService.payout` | `BATCH_PAYOUT` (+net, currency) | header |
| `ReconciliationService.importReport` | `RECONCILIATION_IMPORT` (+reportRef, row count, breakDetected) | header or `system("report-inbox")` |
| `PaymentService.resolveReviewedPayment` | `REVIEW_APPROVED` / `REVIEW_REJECTED` (+resultStatus) | header |
| `RefundService.refund` | existing `refund_audit_events` — now gets `user:<sub>` instead of `local-admin` | `actor.subject()` from header |

Committed facts only: a failed payout rolls back its transaction **and** its
audit row. Attempts live in logs/traces; denials live in `checkout_bff`'s
`audit_events` (the `AdminAuditFilter` from the security slice).
`SettlementJobs` passes system actors; tests pass `Actor.system("test")`
(all IT call sites updated mechanically to the new signatures).

`PaymentController.resolve` also takes `Actor` — its BFF caller
(`AdminController` → `PaymentClient.resolvePayment`) sends headers
automatically via the same interceptor.

---

## 10. Files changed, by slice

| Area | Files |
|---|---|
| Build | root `build.gradle`, `notification-service/build.gradle` |
| Properties | `*/src/main/resources/application.properties` ×7; test props ×6 (3 new) |
| Noise spans | `*/config/ObservationConfig.java` ×4 |
| Outbox trace | `OutboxTrace.java` ×2, `OutboxPublisher` ×2, `LedgerService`, `RefundService`, `SettlementBatchService`, migrations V7/V8 |
| Metrics | `OutboxMetrics.java` ×3, `PaymentService.countOutcome` |
| Stack | `docker-compose.yml`, `infra/prometheus/*`, `infra/grafana/*` |
| Browser | `lib/tracing.ts`, `api/client.ts`, `pages/CheckoutPage.tsx` |
| Edge sampling | `checkout-bff/observability/EdgeSamplingConfig.java` |
| Actor + audit | `security/ActorPropagation.java`, `SettlementClient`, `*/audit/*` ×2 services, `*_audit_events` migrations, 4 controllers, `SettlementJobs`, `PaymentService`, `PaymentController`, `RefundActorTest` + IT call sites |

Verified: `gradle build` (all modules + Testcontainers ITs), storefront
typecheck / lint / 63 Vitest tests.

## Known gaps / next steps

- `CAPTURE_FAILED` is not counted in `fincore.payments.outcome` (spec:
  CAPTURED/DECLINED only).
- Jaeger UI is not wired into `/admin` yet — link, don't merge (per the
  Grafana-vs-admin rule).
- The internal-token alternative (pass and validate the user's JWT inside
  each service) remains the Phase 7+ upgrade over header trust.
- Playwright e2e and a live Jaeger/Grafana smoke test were not run this
  session.
