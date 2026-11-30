# FinCore System Architecture

## Component Diagram

┌─────────────────────────────────────────────────────────────┐
│ Browser │
│ ┌───────────────────┐ ┌────────────────────────┐ │
│ │ Storefront (/) │ │ Admin (/admin.html) │ │
│ │ React + Vite │ │ React + Vite │ │
│ └───────┬───────────┘ └──────────┬─────────────┘ │
└──────────┼──────────────────────────────┼───────────────────┘
│ /v1/checkout/* │ /v1/admin/*
│ │ + X-Admin-Token
▼ ▼
┌──────────────────────────────────────────────────────────────┐
│ checkout-bff :8089 │
│ The only public origin. Owns CORS, rate limits, auth. │
│ Composes backend calls. No DB of its own (beyond sessions). │
│ │
│ PaymentEventConsumer ◄── Kafka: payment.captured/declined │
│ RequestMetricsInterceptor ──► Kafka: request.metrics │
└──────┬──────────────┬────────────────────┬───────────────────┘
│ │ │
▼ ▼ ▼
┌──────────┐ ┌──────────────┐ ┌─────────────────────┐
│ payment │ │ ledger │ │ metrics-projection │
│ -service │ │ -service │ │ :9095 │
│ :9091 │ │ :9090 │ │ │
└──┬───────┘ └──────┬───────┘ └──────┬──────────────┘
│ │ │
│ Outbox │ Outbox │ Consumes from Kafka
▼ ▼ │ ◄── notification-service
┌─────────────────────────────┐ │ (group: notification-service,
│ Kafka │◄────────┘ stub log-only emails →
│ Topics: │ `notifications` table)
│ payment.created │
│ payment.captured │
│ payment.declined │
│ payment.refunded (Phase 5) │
│ settlement.payout (Phase 5) │
│ risk.assessed (Phase 4) │
│ ledger.transaction.posted │
│ request.metrics │
└─────────────────────────────┘

┌──────────────────────────────────────────────────────────────┐
│ settlement-service :9097 (127.0.0.1, internal) — Phase 5 │
│ Consumes payment.captured (v2) → settlement_captures │
│ Daily batches, fees, refunds, refund adjustments, │
│ reconciliation runs. Outbox → payment.refunded, │
│ settlement.payout → ledger-service │
│ Called only by checkout-bff /v1/admin/settlement/** │
└──────────────────────────────────────────────────────────────┘

┌─────────────────────────────┐
│ PostgreSQL :5432 │
│ fincore DB │
│ - accounts, ledger_* │
│ - payments, payment_* │
│ - payment_metrics_hourly │
│ - ledger_metrics_hourly │
│ - request_metrics_hourly │
│ - *_daily rollups, notifications │
│ - processed_events, outbox_events │
│ - risk_decisions (Phase 4) │
│ - settlement_captures, │
│   settlement_batches(_items), │
│   settlement_refunds, │
│   refund_audit_events, │
│   reconciliation_runs/items, │
│   settlement_outbox_events │
└─────────────────────────────┘

┌───────────────┐
│ Redis :6379 │
│ Rate limits │
└───────────────┘


## Data Flow: Payment Capture

1. Shopper submits card on `CheckoutPage`
2. Browser POSTs to `checkout-bff /v1/checkout/sessions/{id}/pay`
3. BFF forwards to `payment-service /v1/payments` with idempotency key
4. Payment-service runs state machine → CAPTURED, writes to `outbox_events`
5. `OutboxPublisher` polls outbox, publishes to `payment.captured` topic
6. Four consumers react:
   - `PaymentCapturedConsumer` (ledger-service) → posts balanced journal entries
   - `PaymentMetricsConsumer` (metrics-projection) → increments rollup counters
   - `PaymentEventConsumer` (checkout-bff) → updates CheckoutSession status
   - `NotificationConsumer` (notification-service) → writes `notifications` row, logs stub email
7. Browser polls `GET /v1/checkout/sessions/{id}` → sees SUCCEEDED

## Data Flow: Admin Dashboard

1. Admin enters token, browser loads `/admin.html`
2. `DashboardPage` queries `GET /v1/admin/overview` (every 30s)
3. BFF's `AdminAuthInterceptor` validates `X-Admin-Token`
4. BFF's `AdminController` calls `MetricsClient` → metrics-projection's `MetricsController`
5. `MetricsQueryService` queries `payment_metrics_hourly` (read-only, no locks)
6. Response flows back: metrics → BFF → browser → Recharts renders chart

## Data Flow: Settlement (Phase 5)

Details: [settlement architecture guide](../ARCHITECTURE-GUIDE-settlement-service.md).

1. `payment.captured` (schemaVersion 2, with `merchantId` and `processorRef`)
   is ingested by settlement-service into `settlement_captures` (idempotent)
2. Admin creates/refreshes a DAILY batch for a merchant + completed UTC day →
   items with per-capture fee snapshot (2.9% + 30¢), gross/fees/refunds/net
3. Admin imports a processor CSV → reconciliation run; clean → `RECONCILED`,
   any break → stays `OPEN`
4. Admin pays out → `PAID_OUT`, outbox `settlement.payout` → ledger posts
   `settlement:{batchId}` (Dr receivable, Cr fees, Cr merchant payout)

## Data Flow: Refund (Phase 5)

1. Admin confirms a full refund on `/admin/payments/{id}`; the UI reuses one
   idempotency key per attempt
2. BFF `POST /v1/admin/settlement/refunds` (actor set server-side) →
   settlement-service locks key then merchant, writes refund + audit +
   outbox `payment.refunded` in one transaction
3. Ledger posts `refund:{refundId}` (Dr receivable, Cr processor clearing)
4. If the capture's batch is still `OPEN` its totals absorb the refund;
   if frozen (`RECONCILED`/`PAID_OUT`) a separate `REFUND_ADJUSTMENT` batch is
   created → reconcile signed row → simulate recovery → `RECOVERED`
   (Dr merchant payout, Cr receivable). The frozen batch never changes.