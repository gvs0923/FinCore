# FinCore Settlement Service — Phase 5 Architecture Guide

What we built, how it works, why the important decisions were made, and what
is deliberately not production-ready. This describes the implementation as of
2026-11-18 on the `settlement` branch, including the refund-adjustment fixes
(`V7__add_refund_adjustment_batches.sql`).

## 1. What Phase 5 added

Before Phase 5 a captured payment ended at a balanced capture journal: money
sat in `LIABILITY:MERCHANT_RECEIVABLE` forever. Phase 5 adds the merchant
side of the money's lifecycle:

- A new `settlement-service` module (port 9097) that ingests capture events
  into its own read model, `settlement_captures`.
- Daily settlement batches per merchant, currency, and completed UTC day, with
  gross, fees, refunds, and net computed in integer minor units.
- A versioned demo fee policy: USD 2.9% + $0.30 per captured payment.
- Full refunds as new reversing ledger transactions, with an idempotency key,
  an audit row, and confirmation in the admin UI.
- Refund-adjustment batches for refunds that arrive after their daily batch
  is frozen, so reconciled or paid-out history is never rewritten.
- Reconciliation of a mock processor CSV report against internal records,
  persisted as dated runs with per-row `MATCHED` / `MISMATCHED` /
  `MISSING_INTERNAL` / `MISSING_EXTERNAL` evidence.
- Simulated payouts and recoveries, posted to the ledger through an outbox.
- Admin back-office screens inside the existing `/admin` shell: orders, order
  detail with its capture journal and refund action, settlement batches,
  reconciliation reports, and the ledger account/journal explorer.

There is no bank integration, no real processor file, and no partial refund.
Payouts are ledger postings, not money movement.

## 2. The big picture

```text
Admin browser (/admin/payments, /admin/settlement, /admin/ledger)
  | X-Admin-Token, /v1/admin/**
  v
checkout-bff (:8089)  ── only public origin; sanitizes upstream errors
  |-- payment-service (:9091)  GET /internal/orders, GET /v1/payments/{id}
  |-- settlement-service (:9097, bound to 127.0.0.1)
  |     batches, items, adjustments, reconciliation, refunds, payout
  +-- ledger-service (:9090)  GET /internal/ledger/** (read-only explorer)

payment-service ── outbox ──> payment.captured (schemaVersion 2)
                                 |-- ledger-service      capture journal
                                 |-- settlement-service  settlement_captures
                                 |-- checkout-bff / metrics / notifications

settlement-service ── settlement_outbox_events ──> Kafka
  |-- payment.refunded   -> ledger-service PaymentRefundedConsumer
  +-- settlement.payout  -> ledger-service SettlementPayoutConsumer
```

Ownership:

| Owner | Responsibility |
|---|---|
| Payment service | Authoritative payment state; emits the capture fact with merchant and processor references |
| Settlement service | Capture read model, batches, fee snapshots, refunds, reconciliation, payout/recovery decisions |
| Ledger service | Financial truth: every capture, refund, payout and recovery is a balanced, append-only journal |
| BFF | Public admin contract, input validation, actor attribution, error sanitization |
| Admin UI | Explicit operator actions with confirmation and reusable idempotency keys |

Reconciliation is a **package inside settlement-service**
(`com.fincore.settlement.reconciliation`), not a separate module. Settlement
already owns the batch, the fee maths, and the processor-facing view; a
separate service would only re-read these tables over HTTP. It keeps its own
tables so it can be extracted later.

## 3. Capture ingestion

Payment-service now emits `payment.captured` with **schemaVersion 2** from a
dedicated `publishCapturedEvent` (both for direct captures and for analyst-
approved REVIEW payments):

```json
{
  "schemaVersion": 2,
  "paymentId": "58b37d59-a5af-4821-82e7-75dce4ca6293",
  "merchantId": "demo-merchant",
  "merchantRef": "checkout-8facadce-…",
  "processorRef": "<stub processor capture ref>",
  "amount": 4999,
  "currency": "USD",
  "status": "CAPTURED",
  "cardBrand": "VISA",
  "cardLast4": "4242",
  "capturedAt": "2026-11-17T18:57:54.178Z"
}
```

A successful capture without a processor reference is an error, not an event.
`merchantId` is currently the constant `demo-merchant`; multi-merchant data in
tests and E2E comes from injected events.

`CaptureEventParser` is strict: JSON object, `schemaVersion == 2`,
`status == CAPTURED`, integral (not quoted, not fractional, in-range) amount,
non-blank strings, USD only. Legacy v1 capture events are rejected. Rejected
messages are retried three times, one second apart, then sent to the
dead-letter topic (`DeadLetterPublishingRecoverer`, fail-if-send-fails).

`CaptureIngestionService` inserts with `ON CONFLICT (payment_id) DO NOTHING`.
An identical redelivery is a no-op; a redelivery with **different** contents
for the same payment throws, so the original row is never overwritten and the
conflict surfaces through retries and the DLT. `(merchant_id, processor_ref)`
is also unique.

`UnbatchedSweep` runs every five minutes and logs a warning when captures
older than one day have no batch item. It reports; it does not repair.

## 4. Fee policy and totals

`FeePolicy.calculate(amountMinor, "USD")`:

```text
fee = round_half_up(amountMinor × 0.029) + 30
```

| Capture | Percentage part | Fee |
|---:|---:|---:|
| 10,000 (USD 100.00) | 290 | 320 |
| 4,999 | 144.971 → 145 | 175 |
| 100 | 2.9 → 3 | 33 |

`BigDecimal` is used only for the percentage multiplication; the result is an
exact `long`. The policy is versioned (`USD_2_9_PERCENT_PLUS_30_V1`) and the
fee **and** version are snapshotted on every `settlement_batch_items` row, so
changing the policy later cannot silently re-price historical batches.

`SettlementTotals` enforces `net = gross − fees − refunds` with non-negative
components and overflow-checked arithmetic. The database enforces the same
equation as a `CHECK` constraint. Net can be zero or negative (e.g. every
capture refunded); that is representable but not payable.

## 5. Daily batches

`POST /internal/settlement/batches {merchantId, currency, settlementDate}` is
**create-or-refresh**:

1. Validate scope: merchant ID 1–128 chars, USD, and `settlementDate` must be
   a **completed UTC day** (strictly before today in UTC).
2. Take the merchant advisory lock (section 8).
3. `INSERT … ON CONFLICT DO NOTHING` on the partial unique index
   `(merchant_id, currency, settlement_date) WHERE batch_kind = 'DAILY'`, then
   `SELECT … FOR UPDATE`.
4. If the batch is not `OPEN`, return it unchanged.
5. Select unbatched captures in `[day 00:00Z, next day 00:00Z)` — inclusive
   start, exclusive end — ordered by payment ID, capped at 10,000 (more → 409).
6. Insert one item per capture with its fee snapshot. `settlement_batch_items`
   is keyed by `payment_id`, so a capture can belong to only one batch ever.
7. Recompute totals from items, joined to `REFUNDED` refunds.

Repeated calls never duplicate items; a late-arriving capture for that day is
picked up by the next refresh **while the batch is still OPEN**. Batches are
created on demand from the admin UI and by the scheduled daily batch job.

Because only completed days are allowed, a checkout made today cannot be
batched until tomorrow (UTC). The E2E suite injects historical capture events
for that reason, instead of rewriting capture dates.

### State machines

```text
DAILY:             OPEN ──clean recon──> RECONCILED ──payout (net > 0)──> PAID_OUT
                     ^  └─break: stays OPEN, re-import allowed
REFUND_ADJUSTMENT: OPEN ──clean recon──> RECONCILED ──recovery (net < 0)──> RECOVERED
```

- Refresh and reconciliation only act on `OPEN` batches.
- Payout requires `RECONCILED`; anything else is 409.
- A DAILY payout requires `net > 0`; an adjustment recovery requires
  `net < 0`. A second payout attempt is 409 because the status has moved on.
- `RECONCILED`, `PAID_OUT`, and `RECOVERED` batches are **frozen**: their
  totals never change again.

The V7 `settlement_batch_kind_check` constraint makes the two kinds
structurally distinct: DAILY rows have no `original_batch_id` /
`adjustment_refund_id` and only DAILY statuses; adjustment rows must reference
an original batch and a refund, have zero captures/gross/fees, positive
refunds, `net = −refunds`, and only adjustment statuses.

## 6. Refunds

`POST /internal/settlement/refunds {paymentId, idempotencyKey, reason, actor}`
— full refunds only.

Order of operations, all in one database transaction:

1. Validate inputs (key ≤ 255, reason ≤ 1000, actor ≤ 128, all non-blank).
2. Advisory-lock the **idempotency key**.
3. If the key already exists: same payment → return the original result with
   `replayed: true` (including its adjustment batch ID); different payment →
   409.
4. Look up the capture's merchant (404 if the capture has not been ingested)
   and advisory-lock the **merchant**.
5. Note whether the capture sits in a non-`OPEN` (frozen) batch.
6. `SELECT … FOR UPDATE` the capture row; if a refund already exists for the
   payment → 409 "Payment already refunded".
7. Insert `settlement_refunds` (`ON CONFLICT (idempotency_key) DO NOTHING`,
   falling back to replay if another instance won).
8. Write a `payment.refunded` outbox event with ledger reference
   `refund:{refundId}`, and a `refund_audit_events` row (`FULL_REFUND`, actor,
   reason).
9. If the capture is in an `OPEN` batch, add the amount to its refunds and
   subtract it from net. If it is unbatched, the next refresh picks it up.
10. If the capture is in a **frozen** batch, create a `REFUND_ADJUSTMENT`
    batch instead (section 7). The frozen batch is not touched.

The stub processor always succeeds. A real processor failure would persist a
`FAILED` refund and write no outbox event; that branch is not exercised yet.

**Actor attribution is server-side.** The BFF's `RefundRequest` accepts only
`paymentId`, `idempotencyKey`, and `reason`; it always sends
`actor = "local-admin"`. An `actor` field in the browser's body is ignored
(the E2E test sends `untrusted-client` and asserts `local-admin` is stored).

**Idempotency in the UI.** `OrderDetailPage` stores
`{key, reason}` under `sessionStorage["fincore-refund:{paymentId}"]` the first
time the operator confirms, and reuses it for every retry, including after a
network error or a remount. A fresh key is never minted on retry, matching the
checkout rule.

Refunds do **not** change payment-service state: the payment stays `CAPTURED`
there. The refund's source of truth is `settlement_refunds` plus the ledger's
`refund:{id}` journal.

## 7. Late refunds and refund-adjustment batches

Problem: once a batch is `RECONCILED` it has been matched against a processor
report, and once `PAID_OUT` the payout has been posted to the ledger. Editing
either would rewrite history the reconciliation and the ledger already
depend on.

Solution: a refund against a frozen batch creates a separate batch:

| Field | Value |
|---|---|
| `batch_kind` | `REFUND_ADJUSTMENT` |
| `original_batch_id` | the frozen DAILY batch |
| `adjustment_refund_id` | the refund (unique: one adjustment per refund) |
| `settlement_date` | today (UTC) |
| gross / fees / captures | 0 |
| refunds / net | `amount` / `−amount` |
| status | `OPEN` |

Each late refund gets its own adjustment, even for the same merchant/day; the
partial unique index only applies to DAILY batches. Original fees are retained
(the merchant still pays the fee on a refunded capture).

The adjustment has its own lifecycle:

1. **Reconcile** it against a signed processor row:
   `refund:{refundId},USD,-10000,0` (negative amount, zero fee).
2. **Simulate recovery** (`POST …/payout`), which moves it to `RECOVERED` and
   emits `settlement.payout` with `batchKind = REFUND_ADJUSTMENT`.

`GET …/batches/{id}/adjustments` lists adjustments for an original batch
(paginated, newest first). For an adjustment batch, `…/items` returns its one
synthetic row: `processorRef = refund:{id}`, negative amount, zero fee,
policy `REFUND_ADJUSTMENT`.

## 8. Concurrency

Every merchant-scoped mutation — batch refresh, reconciliation import, payout,
and refund — takes a **transaction-scoped PostgreSQL advisory lock**:

```sql
SELECT pg_advisory_xact_lock(namespace, hashtext(key))
-- namespace 1 = refund idempotency key, namespace 2 = merchant ID
```

Batch-ID operations resolve the batch's merchant first and lock that. Refunds
take the **key lock before the merchant lock**; keep that order everywhere to
avoid deadlocks. Row locks (`FOR UPDATE` on the batch or capture) are still
taken inside the advisory lock.

Why advisory locks rather than only row locks: a refund needs to decide
"open batch vs. adjustment" and a refresh needs to decide "which captures are
unbatched" — both are predicates over sets of rows, not one row. A merchant
lock serializes these decisions across service instances, which an in-memory
lock could not.

Proven by tests: concurrent batch creation yields one batch and one item;
concurrent same-key refunds yield one refund; concurrent late refunds (same or
different key) yield exactly one adjustment.

## 9. Reconciliation

`POST /internal/settlement/batches/{id}/reconciliation {reportRef, rows[]}`
where each row is `{processorRef, currency, amountMinor, feeMinor}`.

1. Validate: non-blank `reportRef` ≤ 255, ≤ 10,000 rows, non-blank refs,
   non-negative fees, non-zero amounts; DAILY reports may not contain negative
   amounts; every row's currency must equal the batch currency.
2. Merchant advisory lock, then `FOR UPDATE` on the batch; must be `OPEN`.
3. Internal side:
   - DAILY: the persisted batch items (`processor_ref`, amount, fee).
   - REFUND_ADJUSTMENT: `refund:{id}`, `−amount`, fee `0`.
4. `ReconciliationEngine.compare` indexes both sides by `processorRef`
   (duplicates rejected) and classifies the union of references:

| Classification | Meaning |
|---|---|
| `MATCHED` | Present on both sides; currency, amount and fee all equal |
| `MISMATCHED` | Present on both sides; amount, fee or currency differs |
| `MISSING_INTERNAL` | Processor reported it; we have no record in this batch |
| `MISSING_EXTERNAL` | We have it; the processor report does not |

5. Persist one `reconciliation_runs` row (counts + `break_detected`) and one
   `reconciliation_items` row per reference with **both sides' evidence**.
6. A clean run (no breaks) moves the batch to `RECONCILED`. A break leaves it
   `OPEN` for investigation; a corrected report can be imported as a new run.
   Earlier runs are never deleted.

Reconciliation never edits financial history. A discovered break produces a
report row; a correction, if warranted, is a new transaction (today: a refund
or an adjustment), never an edit to original entries.

The admin UI parses CSV in the browser (`processorCsv.ts`): exact header
`processorRef,currency,amountMinor,feeMinor`, ≤ 2 MB, 1–10,000 rows, RFC-4180
quoting and CRLF, a BOM is stripped, integer-only money (`^-?\d+$`, safe
integers), USD only, no duplicates, no zero amounts. Negative amounts are
accepted only when the batch is a refund adjustment. The server re-validates
everything; client checks are for usability.

## 10. Ledger postings

New accounts (V6 migration, ADR-001 — balance rows created at zero):
`REVENUE:PROCESSOR_FEES` and `LIABILITY:MERCHANT_PAYOUT`.

| Event | Reference | Debit | Credit |
|---|---|---|---|
| Capture (existing) | `payment:{paymentId}` | `ASSET:PROCESSOR_CLEARING` amount | `LIABILITY:MERCHANT_RECEIVABLE` amount |
| Refund | `refund:{refundId}` | `LIABILITY:MERCHANT_RECEIVABLE` amount | `ASSET:PROCESSOR_CLEARING` amount |
| Daily payout | `settlement:{batchId}` | `LIABILITY:MERCHANT_RECEIVABLE` gross − refunds | `REVENUE:PROCESSOR_FEES` fees; `LIABILITY:MERCHANT_PAYOUT` net |
| Adjustment recovery | `settlement:{adjustmentBatchId}` | `LIABILITY:MERCHANT_PAYOUT` refunds | `LIABILITY:MERCHANT_RECEIVABLE` refunds |

Worked example — two USD 100.00 captures, one refunded **before** the batch is
frozen: gross 20,000, fees 640, refunds 10,000, net 9,360.

```text
captures   Cr RECEIVABLE 200.00
refund     Dr RECEIVABLE 100.00
payout     Dr RECEIVABLE 100.00   Cr FEES 6.40   Cr PAYOUT 93.60
           → RECEIVABLE for this batch nets to 0.00
```

Same captures, second one refunded **after** `PAID_OUT`:

```text
payout     Dr RECEIVABLE 200.00   Cr FEES 6.40   Cr PAYOUT 193.60
refund     Dr RECEIVABLE 100.00   (receivable now −100.00: merchant owes us)
recovery   Dr PAYOUT     100.00   Cr RECEIVABLE 100.00
           → RECEIVABLE back to 0.00, PAYOUT 93.60, payout journal untouched
```

The refund reversal is posted once (by `payment.refunded`); the recovery only
offsets it against the merchant's payable. Nothing is posted twice and the
original payout journal is never rewritten.

`SettlementPayoutConsumer` re-validates totals before posting: DAILY requires
`refunds ≥ 0`, `net > 0` and `gross − refunds = fees + net`; adjustments
require zero gross/fees, positive refunds and `net = −refunds`. Invalid
payloads go to retry → DLT. Older payout events without `refundsMinor` derive
it from `gross − fees − net`.

Ledger idempotency: `LedgerService` now throws a typed
`DuplicatePostingException` for an already-posted reference. All three ledger
consumers (capture, refund, payout) acknowledge that exception as a duplicate
delivery; any other failure (e.g. a missing balance row) propagates for retry.
Previously the capture consumer swallowed every `IllegalStateException`, which
could hide real failures.

Minor units become ledger `NUMERIC` with `BigDecimal.valueOf(minor, 2)`.
That assumes two-decimal currencies, which holds while settlement is USD-only.

### Outbox

`settlement_outbox_events` is written in the same transaction as the refund or
payout state change. `OutboxPublisher` polls every 500 ms, takes up to 50
unpublished rows with `FOR UPDATE SKIP LOCKED`, sends synchronously
(`acks=all`), marks each published, and **stops at the first failure** so
later events don't overtake earlier ones. Keys are the aggregate ID
(payment ID for refunds, batch ID for payouts). Delivery is at-least-once;
the ledger's reference uniqueness makes it effectively-once.

## 11. Ledger explorer (fills the Phase 3.5 stub)

Internal, read-only routes on ledger-service:

| Route | Returns |
|---|---|
| `GET /internal/ledger/accounts` | All accounts with projected balance |
| `GET /internal/ledger/accounts/{accountRef}/entries` | Latest 200 entries for the account, with transaction reference |
| `GET /internal/ledger/transactions/{reference:.+}` | One journal with all its entries |

These use plain `JdbcTemplate` / read-only repository queries. They do **not**
use `AccountBalanceRepository.findByAccountId` (which takes
`PESSIMISTIC_WRITE`), so an admin browsing the ledger cannot block postings.
The `{reference:.+}` pattern lets references like `settlement:uuid` match.

## 12. BFF admin routes and error handling

All under `/v1/admin/**`, therefore all behind `AdminAuthInterceptor`
(`X-Admin-Token`):

| Method | Route | Upstream |
|---|---|---|
| GET | `/orders?page=` | payment `/internal/orders` (50/page, newest first) |
| GET | `/orders/{paymentId}` | payment `/v1/payments/{id}` |
| GET | `/settlement/batches?limit=&offset=` | settlement list |
| POST | `/settlement/batches?merchantId=&currency=&settlementDate=` | create-or-refresh |
| GET | `/settlement/batches/{id}` | batch |
| GET | `/settlement/batches/{id}/items?limit=&offset=` | items (limit 1–100, checked at BFF too) |
| GET | `/settlement/batches/{id}/adjustments?limit=&offset=` | refund adjustments |
| POST | `/settlement/batches/{id}/reconciliation` | import report |
| GET | `/settlement/batches/{id}/reconciliation-runs` | runs |
| GET | `/settlement/reconciliation-runs/{runId}/items` | run items |
| POST | `/settlement/batches/{id}/payout` | payout or recovery |
| POST | `/settlement/refunds` | refund (Bean Validation before upstream) |
| GET | `/ledger/accounts` | explorer |
| GET | `/ledger/accounts/{accountRef}/entries` | explorer |
| GET | `/ledger/transactions/{reference}` | explorer |

`AdminExceptionHandler` (scoped to `AdminController`) never forwards upstream
error bodies:

| Upstream | Browser sees |
|---|---|
| 400 | 400 "Invalid admin request" |
| 404 | 404 "Requested record not found" |
| 409 | 409 "Request conflicts with current state; refresh the record before retrying" |
| other 4xx | 502 "Admin data is unavailable" |
| 5xx or connection failure | 503 "Admin data is temporarily unavailable" |

The API types are regenerated from the BFF OpenAPI spec into
`storefront-web/src/api/schema.d.ts`; nullable UUIDs are annotated with
`@Schema(nullable = true)` so the generated types are honest.

## 13. Admin UI

Routes in the separate `admin.html` entry (`storefront-web/src/admin/main.tsx`):

| Route | Page | What it does |
|---|---|---|
| `/admin/payments` | `OrdersPage` | Paginated order list |
| `/admin/payments/:paymentId` | `OrderDetailPage` | Order, capture journal `payment:{id}`, refund with confirm dialog, reversal journal `refund:{id}`, link to adjustment |
| `/admin/settlement` | `SettlementPage` | Batch list; create-or-refresh form |
| `/admin/settlement/:batchId` | `SettlementDetailPage` | Totals, items, CSV import, runs, adjustments, Pay out / Simulate recovery |
| `/admin/settlement/reconciliation/:runId` | `ReconciliationPage` | Per-row classification with both sides' amounts and fees |
| `/admin/ledger` | `LedgerPage` | Accounts, per-account entries, journal drill-down |

Money arrives as integer minor units and is formatted with `Intl.NumberFormat`
at render time. Ledger amounts arrive as `NUMERIC` strings and are converted to
minor units for display only (`ledgerMoney.ts`); no ledger arithmetic happens
in the browser. The "Pay out" button is disabled unless the batch is
`RECONCILED`; "Import processor report" is disabled unless it is `OPEN`. The
server enforces both regardless.

No PAN/CVV appears anywhere in settlement: only `cardBrand` + `last4` on
orders, and processor references on batches.

## 14. Persistence

Settlement-service shares the local `fincore` database but has its own Flyway
history table, `settlement_schema_history` (baseline 0).

| Migration | Introduces |
|---|---|
| `V1__create_settlement_captures.sql` | `settlement_captures` (USD-only, positive amounts, unique processor ref per merchant), batch lookup index |
| `V2__create_settlement_batches.sql` | `settlement_batches` (net equation `CHECK`), `settlement_batch_items` (one batch per capture, fee snapshot) |
| `V3__create_reconcilation.sql` | `reconciliation_runs`, `reconciliation_items` |
| `V4__create_settlement_outbox.sql` | `settlement_outbox_events`, `paid_out_at` |
| `V5__create_refunds.sql` | `settlement_refunds` (one per payment, unique idempotency key) |
| `V6__create_refund_audit_events.sql` | `refund_audit_events` (one per refund) |
| `V7__add_refund_adjustment_batches.sql` | `batch_kind`, `original_batch_id`, `adjustment_refund_id`, partial DAILY unique index, kind/status `CHECK` |

Ledger-service: `V6__add_settlement_accounts.sql` (fee revenue and merchant
payout accounts, with zero balances).

Mutable rows are workflow state (batch status and totals while `OPEN`, outbox
`published`). Financial facts — captures, items, refunds, audit events,
reconciliation evidence, and ledger journals — are insert-only.

## 15. Important decisions and trade-offs

| Decision | Why | Trade-off / boundary |
|---|---|---|
| Settlement keeps its own capture read model | No synchronous dependency on payment-service; replayable from Kafka | Eventually consistent; a capture must be ingested before it can be refunded |
| Strict v2 capture schema | Settlement needs merchant + processor refs; guessing is worse than rejecting | Legacy v1 events land in the DLT |
| Batches only for completed UTC days | A batch can't be missing captures that haven't happened yet | Today's checkouts can't be batched until tomorrow |
| Fee + policy version snapshotted per item | Re-pricing history is impossible by construction | Policy changes need a new version, not an edit |
| Clean reconciliation is the only way to `RECONCILED` | Payout is gated on external agreement | A processor-side mistake blocks payout until a corrected run |
| Late refunds create adjustments, not edits | Frozen batches and posted payouts stay true | More batches; recovery is a separate operator step |
| Advisory locks per merchant / key | Serializes set-level decisions across instances | Same-merchant operations serialize |
| Refund via settlement, not payment-service | Settlement owns the merchant money; ledger owns truth | Payment status stays `CAPTURED` after refund |
| Outbox + reference-idempotent ledger | Exactly one journal per business fact despite redelivery | Ledger lags settlement by up to one poll |
| Reconciliation as a package | Shares batch and fee ownership without HTTP round trips | Must stay internally decoupled to be extractable |

## 16. Local operations

| Service | Port |
|---|---:|
| Storefront/admin Vite server | 5173 |
| Checkout BFF | 8089 |
| Ledger | 9090 |
| Payment | 9091 |
| Metrics projection | 9095 |
| Risk | 9096 |
| Settlement | 9097 (bound to `127.0.0.1`) |

```bash
docker-compose up -d
gradle :ledger-service:bootRun
gradle :risk-service:bootRun
gradle :payment-service:bootRun
gradle :settlement-service:bootRun
gradle :metrics-projection:bootRun
gradle :notification-service:bootRun
gradle :checkout-bff:bootRun
```

BFF needs `fincore.settlement.base-url` (default `http://localhost:9097`); the
BFF test `application.properties` sets it too.

## 17. Verification and what we proved

```bash
gradle :settlement-service:test :ledger-service:test :checkout-bff:test
gradle build
cd storefront-web
npm run typecheck && npm run lint && npm test && npm run build
npm run test:e2e   # needs the full stack including settlement-service
```

| Test | Guarantee exercised |
|---|---|
| `FeePolicyTest` | $100 → 320, half-up rounding, fixed fee on small captures, rejects non-positive / non-USD |
| `SettlementTotalTest` | Net equation, empty batch, negative net representable, rejects negatives / inconsistent net / overflow |
| `CaptureEventParserTest` | Valid v2 parse; rejects fractional, quoted, out-of-range amounts, non-USD, legacy v1 |
| `CaptureIngestionIT` | Identical redelivery → one row; conflicting redelivery doesn't change the original |
| `SettlementBatchIT` | Totals + fee snapshots, no duplicate items, late arrival while OPEN, inclusive/exclusive day bounds, merchant isolation, payout gating, concurrent creation, future date / currency / pagination rejection |
| `ReconciliationIT` | Clean run → RECONCILED, fee mismatch stays OPEN, both missing kinds, no re-reconcile/refresh once frozen, foreign currency rejected |
| `RefundIT` | Persist + outbox, same-key replay, different key conflicts, pre-freeze refund in totals, missing capture, concurrent same key, key reuse across payments, OPEN batch updated without refresh, frozen (RECONCILED/PAID_OUT) → separate adjustment with original unchanged, concurrent late refunds → one adjustment, separate adjustments same day |
| `SettlementLedgerIT` | Capture + refund + payout balanced and idempotent; late-refund recovery balanced, payout not rewritten, in either order |
| `PaymentCapturedConsumerTest` | Duplicate acknowledged; other failures and missing balance rows propagate for retry |
| `AdminControllerIT` | 401 on every mutation route; reconciliation reads forward; invalid refund rejected before upstream; upstream 409 sanitized |
| `processorCsv.test.ts` | Integer money, CRLF, quoted refs; signed amounts only when enabled |
| `OrderDetailPage.test.tsx` | Confirmation required; same attempt reused after network failure and remount; cancel submits nothing |
| `e2e/settlement.spec.ts` | Real checkout → refund in UI → one reversing journal + audit as `local-admin`; for RECONCILED and PAID_OUT originals: late refund → adjustment, replay returns same adjustment, reconcile signed row, recover → RECOVERED, balanced journals, second recovery 409, original batch byte-for-byte unchanged |

Session result (2026-11-18): `gradle build` passed for all modules, including
Testcontainers ITs. `:settlement-service:test` failed once on a teardown race
(the 500 ms outbox poller ran after the Testcontainers Postgres stopped and
Gradle lost its in-progress results file); `--rerun-tasks` passed with every
test green. Frontend typecheck, lint, 54 Vitest tests, and production build
passed. A live smoke run with all six services confirmed checkout →
`CAPTURED`, settlement batch listing with adjustment fields, healthy balance
integrity across 8 accounts, and 401 without the admin token. Playwright was
not re-run in this session.

## 18. Known limits and what comes next

- Full refunds only; no partial refunds, chargebacks, or disputes.
- One merchant (`demo-merchant`) from real checkouts; USD-only everywhere,
  and ledger conversion assumes two decimal places.
- Scheduled jobs (`SettlementJobScheduler`): daily batches at 00:15 UTC with
  a 7-day catch-up, and a 60 s poll of the processor report inbox
  (`settlement_{merchantId}_{currency}_{yyyy-MM-dd}.csv` → `processed/` or
  `failed/`). The inbox handles DAILY batches only; REFUND_ADJUSTMENT reports
  are still imported manually. `UnbatchedSweep` only logs.
- DAILY reconciliation compares captures only. Refunds inside an `OPEN` batch
  reduce its net but are not reconciled against a processor refund report.
- A DAILY batch whose net is ≤ 0 (e.g. everything refunded) can be reconciled
  but never paid out; there is no merchant-debit flow for it.
- Payment-service does not learn about refunds: the order still shows
  `CAPTURED`. The refund button relies on settlement's 409 / replay.
- The processor is a stub; refunds always succeed. The `FAILED` refund path
  has a schema but no code path.
- Payouts are ledger postings; `LIABILITY:MERCHANT_PAYOUT` is never debited by
  a real bank transfer.
- Reconciliation duplicate-reference rejection relies on the engine throwing;
  the browser parser catches duplicates first.
- Ledger explorer entry lists are capped at 200 without pagination.
- Actor is the fixed string `local-admin`; real identity, RBAC and audit
  belong to the OAuth2/OIDC phase. Internal settlement routes have no auth of
  their own — they rely on `127.0.0.1` binding and the BFF boundary.
- Settlement and refund activity are not yet in the metrics rollups or the
  admin overview.
- The settlement test suite can flake on teardown while the outbox poller is
  running; a fix is to stop scheduling in tests or tolerate shutdown errors.

## 19. Code reading map

| Area | Start here |
|---|---|
| Capture event v2 | `payment-service/src/main/java/com/fincore/payment/service/PaymentService.java` (`publishCapturedEvent`) |
| Ingestion | `settlement-service/.../consumer/CaptureEventParser.java`, `.../service/CaptureIngestionService.java` |
| Fee policy | `settlement-service/.../domain/FeePolicy.java` |
| Batches and payout | `settlement-service/.../service/SettlementBatchService.java` |
| Refunds and adjustments | `settlement-service/.../service/RefundService.java` |
| Locks | `settlement-service/.../service/SettlementLocks.java` |
| Reconciliation | `settlement-service/.../reconciliation/ReconciliationEngine.java`, `.../service/ReconciliationService.java` |
| Outbox | `settlement-service/.../outbox/OutboxPublisher.java` |
| Ledger postings | `ledger-service/.../consumer/PaymentRefundedConsumer.java`, `SettlementPayoutConsumer.java` |
| Ledger explorer | `ledger-service/.../service/LedgerExplorerService.java` |
| Public admin API | `checkout-bff/.../api/admin/AdminController.java`, `BackOfficeViews.java`, `AdminExceptionHandler.java` |
| Admin UI | `storefront-web/src/admin/pages/{Orders,OrderDetail,Settlement,SettlementDetail,Reconciliation,Ledger}Page.tsx` |
| CSV parsing | `storefront-web/src/admin/api/processorCsv.ts` |

Related guides:

- [Risk service (Phase 4)](ARCHITECTURE-GUIDE-risk-service.md)
- [Ledger service](ARCHITECTURE-GUIDE-ledger%20service.md)
- [Event backbone](ARCHITECTURE-GUIDE-event%20backbone.md)
- [Admin metrics](ARCHITECTURE-GUIDE-admin-metrics.md)
- [Manual test cases — Phase 5](testing/manual-test-cases-phase-5.md)
