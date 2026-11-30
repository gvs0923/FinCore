# FinCore Event Backbone — Complete Architecture Guide

Phase 3: how payments moved from a synchronous REST call into Kafka events,
why every piece exists, and what to remember when something looks weird.

---

## THE BIG PICTURE

Before (Phase 2):

```
checkout-bff ──HTTP──> payment-service ──HTTP──> ledger-service
                              (synchronous, fragile: if ledger is down,
                               capture "succeeds" but nothing is posted)
```

Now (Phase 3):

```
checkout-bff ──HTTP──> payment-service ──┐
      ^                                  │ same DB transaction
      │                                  v
      │                     payments row + outbox_events row
      |                                  |
      |                    OutboxPublisher (polls every 500ms)
      |                                  |
      |                                  v
      |                               KAFKA
      |                          topics: payment.created
      |                                   payment.authorized
      |                                   payment.captured
      |                                   payment.declined
      |                                   payment.capture_failed
      |                             /         |           \
      |                            v          v            v
      |                     ledger-service checkout-bff notification-
      |                     (posts journal  (updates     service
      └────────SSE────────── entries)       session      (stub emails,
                                          status)        log only)
```

Payment capture no longer calls the ledger over HTTP. It writes an event
row in the **same transaction** as the payment state change, and a
background publisher pushes it to Kafka. The ledger, the BFF and the
notification service are independent consumers — each in its own consumer
group, each tracking its own offset.

---

## 1. Kafka in docker-compose.yml

```yaml
kafka:
  image: apache/kafka:3.8.1
  ...
  KAFKA_PROCESS_ROLES: broker,controller   # KRaft mode
```

**Why KRaft mode?** Modern Kafka runs without ZooKeeper — the broker
doubles as its own controller (`broker,controller`). One container instead
of two, one less moving part to explain.

**Why `apache/kafka` and not Confluent?** It's the official Apache image —
no vendor extras, nothing to license-think-about.

**`kafka-ui`** (provectuslabs, port `8088`) is purely a debugging tool —
peek at topics, messages, consumer lag in a browser. Not required for
anything to work.

**`KAFKA_ADVERTISED_LISTENERS: PLAINTEXT://localhost:9092`** — this is the
address Kafka *tells clients to use*. It's `localhost` because the services
run on the host via `bootRun`, not inside Docker. If we ever run the
services in containers too, this needs a second listener.

---

## 2. The Transactional Outbox (payment-service)

### The problem it solves

The naive version — `paymentRepository.save(p); kafkaTemplate.send(...)` —
has a **dual-write problem**: if the DB commit succeeds but the Kafka send
fails (or vice versa), the two systems disagree forever. You cannot send to
Kafka and commit a transaction atomically.

### The pattern

`payment-service/src/main/resources/db/migration/V5__create_outbox_events.sql`

```sql
CREATE TABLE outbox_events (
    id             UUID PRIMARY KEY,
    aggregate_type VARCHAR(64),    -- 'Payment'
    aggregate_id   UUID,           -- the payment's id
    event_type     VARCHAR(128),   -- also the Kafka topic name
    payload        JSONB,          -- the full event body
    created_at     TIMESTAMPTZ,
    published_at   TIMESTAMPTZ     -- NULL = not yet sent
);

-- Partial index: the publisher only ever queries unpublished rows,
-- so the index stays tiny no matter how many events accumulate.
CREATE INDEX idx_outbox_unpublished ON outbox_events(created_at)
    WHERE published_at IS NULL;
```

`PaymentService.publishEvent()` writes an `OutboxEvent` row inside the
**same `@Transactional`** as the payment state change. Commit = both or
neither. Delivery to Kafka is then someone else's problem.

### The publisher

`payment-service/src/main/java/com/fincore/payment/outbox/OutboxPublisher.java`

```java
@Scheduled(fixedDelay = 500)
@Transactional
public void publishPendingEvents() {
    for (OutboxEvent event : repo.findUnpublishedForUpdate()) {
        kafkaTemplate.send(event.getEventType(),      // topic
                           event.getAggregateId().toString(), // key
                           event.getPayload()).get();  // block for the ack
        event.markPublished();
    }
}
```

Decisions worth remembering:

- **Topic = `event_type`, key = `aggregate_id`.** Kafka guarantees order
  only within a partition, and the key determines the partition — so all
  events for one payment (`created` → `authorized` → `captured`) arrive in
  order.
- **`.get()` blocks on each send.** Deliberate: if a send fails we
  `break` out of the batch and retry next poll. Fire-and-forget would mark
  events published that Kafka never received.
- **`findUnpublishedForUpdate()`** uses `FOR UPDATE SKIP LOCKED` so that
  if we ever run multiple payment-service instances, pollers don't fight
  over the same rows.
- **At-least-once, not exactly-once.** If the publish succeeds but the
  `markPublished()` commit crashes, the event is sent twice on the next
  poll. That's why every consumer must be idempotent (see §3).
- **`@Scheduled` requires `@EnableScheduling`** on
  `PaymentServiceApplication` — if events pile up unpublished, check that
  annotation first.

This trades the 500ms poll latency for correctness without a 2-phase
commit or a CDC tool like Debezium. For a portfolio scale, a poller is the
right amount of machinery.

### What changed in PaymentService

`LedgerClient.java` was **deleted**. Step 5 used to call
`POST /v1/transactions` on ledger-service synchronously and swallow
failures into a log line ("needs reconciliation" — i.e., a human fixes it
later). Now `markCaptured()` just records the ledger reference and writes
`payment.captured` to the outbox; the ledger catches up on its own.

`payment-service` no longer has `fincore.ledger.base-url` — it has zero
HTTP dependencies on other services.

---

## 3. Consumers

### ledger-service — `PaymentCapturedConsumer`

`@KafkaListener(topics = "payment.captured", groupId = "ledger-service")`

Translates the event into a double-entry posting:

```java
BigDecimal amount = BigDecimal.valueOf(amountMinorUnits, 2);  // cents → decimal
ledgerService.postTransaction("payment:" + paymentId, ..., List.of(
    JournalLine.debit("ASSET:PROCESSOR_CLEARING", amount),
    JournalLine.credit("LIABILITY:MERCHANT_RECEIVABLE", amount)));
```

**Idempotency is free:** the ledger already rejects a duplicate
`reference`, and we derive the reference deterministically from the
payment id. A redelivered event hits `IllegalStateException: already
posted`, which we catch and treat as success.

```java
} catch (IllegalStateException e) {
    log.info("Duplicate event ...");          // safe — ack and move on
} catch (Exception e) {
    throw new RuntimeException(e);            // real failure → retry/DLT
}
```

### Dead-letter handling — `KafkaConsumerConfig`

```java
DefaultErrorHandler(recoverer, new FixedBackOff(1000L, 3))
```

A genuinely broken event (bad payload, bug) is retried 3 times with a 1s
backoff, then published to `<topic>-dlt` (Spring Kafka's naming, e.g.
`payment.captured-dlt`) by the `DeadLetterPublishingRecoverer` instead of
blocking the partition forever. DLT messages need human attention — they
sit in Kafka-UI waiting.

### checkout-bff — `PaymentEventConsumer`

Listens to `payment.captured`, `payment.declined`,
`payment.capture_failed`, `payment.failed` under group `checkout-bff` and
calls `checkoutService.updateSessionFromEvent(...)` — this is how the
checkout session flips from `PROCESSING` to `SUCCEEDED`/`FAILED` **without
the browser polling**.

**Why does the BFF consume Kafka at all?** It has no DB of its own, but it
*does* hold session state (Redis). Consuming events directly is what makes
the SSE push (§4) possible.

**Two consumers, same event, independent progress:** consumer groups mean
`ledger-service` and `checkout-bff` each maintain their own offset —
ledger can be down for an hour and the BFF still updates sessions, and
vice versa. Each replays what it missed on restart.

**`auto-offset-reset` differs deliberately:**
- `ledger-service`: `earliest` — never lose a financial event; replay from
  the start on first deploy.
- `checkout-bff`: `latest` — session status for payments that finished
  while the BFF was down is uninteresting; the shopper will just poll.

### notification-service — `NotificationConsumer`

`@KafkaListener(topicPattern = "payment\\.[a-z_]+", groupId = "notification-service")`

Stub email/notification sender — log-only today (`notification-service`
module, no HTTP surface, no port). Listens to `payment.captured`,
`payment.declined`, `payment.capture_failed`; other `payment.*` events
match the pattern but are skipped by a `switch` — they're not
customer-notifiable.

**The topic pattern is deliberate:** `[a-z_]+` can't match `-`, so the
consumer can never match its own `-dlt` topics. An earlier
`payment\\..*` in metrics-projection did — a failing message was
re-consumed from the DLT and dead-lettered again (`-dlt-dlt-dlt…`).

**Idempotency without an event id:** payment events carry no event id, so
the consumer derives one — `UUID.nameUUIDFromBytes(key + ":" + topic)` —
deterministic, so a redelivery produces the same UUID. It inserts a
`notifications` row with `UNIQUE (event_id)`; a `DuplicateKeyException`
means "already sent, skip". The DB unique constraint is the dedupe gate —
no `SELECT`-then-`INSERT` race. The dedupe insert and the business write
share one `@Transactional`, so a failed send rolls back the dedupe row
too and the retry isn't blocked.

**Persistence even though the sender only logs:** the `notifications`
table is the audit trail ("notification X dispatched for payment Y") and
the dedupe key store. Never logs PAN/CVV — the payload only carries
display-safe fields anyway. Same shared `fincore` DB with its own Flyway
history (`notification_schema_history`, `baseline-on-migrate=true`).

**Same retry → DLT setup** as ledger (`KafkaConsumerConfig`, 3 × 1s →
`DeadLetterPublishingRecoverer`; Spring Kafka names the DLT `<topic>-dlt`).

---

## 4. SSE on the BFF, polling fallback in the UI

### `GET /v1/checkout/sessions/{id}/events` (checkout-bff)

```java
SseEmitter emitter = new SseEmitter(30_000L);
// terminal already? send and complete immediately
// else poll session state on a virtual thread for 30s,
// emit "status" on terminal state or "timeout" at the end
```

Honest caveat in the code: this polls session state internally rather than
pushing straight off the Kafka consumer. Wiring the consumer to live
emitters (a map of sessionId → emitter) is the "production" version; for
now the virtual-thread poll is simple and correct.

Why SSE and not WebSocket? One-directional server→client stream, plain
HTTP, auto-reconnect in the browser, and it survives proxies better.

### `ResultPage.tsx` (storefront-web)

```
EventSource open?
  ├─ "status" event  → render result, stop
  ├─ "timeout" event → "Still processing, we'll email you" screen
  └─ error/close     → fall back to TanStack Query polling every 1.5s
```

The polling fallback matters: corporate proxies and some browsers buffer
or kill SSE. **The page must never hang** and must never show a false
success — the timeout screen is deliberately non-committal ("still
processing"), not a guess.

---

## 5. Config cheat-sheet

| Service          | New config                                             |
|------------------|--------------------------------------------------------|
| payment-service  | `spring.kafka.bootstrap-servers`, `producer.acks=all`  |
| ledger-service   | consumer group `ledger-service`, `auto-offset-reset=earliest`, producer serializers (needed for the DLT recoverer) |
| checkout-bff     | consumer group `checkout-bff`, `auto-offset-reset=latest`, `producer.properties.max.block.ms=2000` |
| notification-service | consumer group `notification-service`, `auto-offset-reset=earliest`, Flyway `notification_schema_history` |

`acks=all` on the producer: the broker only acks after the event is
replicated — consistent with "the outbox must not lose events".

Ports: Postgres `5432`, Redis `6379`, Kafka `9092`, Kafka-UI `8088`,
ledger `9090`, payment `9091`, BFF `8080`, Vite `5173`.

---

## 6. Tests

- `OutboxEventIT` — Testcontainers Postgres: events written in the
  payment transaction land unpublished, publisher flips `published_at`.
- `PaymentServiceApplicationTests` — `@MockitoBean KafkaTemplate` so the
  context loads without a broker.
- `PaymentServiceIT` — asserts an `outbox_events` row exists per state
  transition instead of mocking `LedgerClient` (which is gone).
- `ResultPage.test.tsx` — covers the SSE timeout and polling-fallback
  paths.
- `KafkaChaosIT` — pauses the broker container mid-flow; the outbox
  drains on resume, no lost/duplicated events.
- `NotificationConsumerIT` — duplicate event → one `notifications` row;
  malformed message → retry → DLT, nothing persisted.
- `e2e/checkout.spec.ts` broker-pause test — `docker pause
  fincore-kafka-1` mid-checkout; the UI may only claim success if the BFF
  session is truly `SUCCEEDED` (a synchronous capture is a truthful
  success). Truthfulness, not "never shows success".

Note on the BFF's `max.block.ms=2000`: request metrics are published via
`kafka.send()` on the request thread. A dead broker would otherwise block
each request for the default `max.block.ms` of 60s while the producer
retries metadata fetch. Metrics are best-effort, so 2s is the cap.

---

## 7. What's deliberately NOT here yet

- **Real notification sender** — `notification-service` logs only; no
  SMTP/SES. The `notifications` table already carries the audit row.
- **DLT alerting** — events in `*-dlt` are invisible unless you open
  Kafka-UI; Phase 7 (Prometheus/Grafana) owns that.
