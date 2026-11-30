# FinCore — Manual Acceptance Tests Through Phase 5

Step-by-step local testing for settlement batches, refunds, refund
adjustments, reconciliation, payouts/recoveries, and the admin back-office.
Updated 2026-11-18.

This adds to, and does not replace,
[the Phase 4 acceptance guide](manual-test-cases-phase-4.md). Run Phase 4's
checkout and risk cases first if you need to re-verify those flows. Design
background: [settlement architecture guide](../ARCHITECTURE-GUIDE-settlement-service.md).

## 1. Ground rules and prerequisites

- Local test environment only. Test cards, stub processor, simulated payouts.
- These tests create permanent capture, batch, refund, reconciliation and
  ledger history. **Never** delete ledger rows, truncate settlement tables,
  edit `captured_at`, flush Redis, or delete Docker volumes to set up or clean
  up a run. Use a fresh merchant ID per scenario instead.
- Settlement batches accept only **completed UTC days**. A checkout made today
  cannot be batched today. Scenarios that need a batch inject historical
  capture events into Kafka (Recipe K) under an isolated merchant ID.
- Run one tester at a time; don't run Playwright concurrently. Before a real
  checkout, let card/IP velocity counters expire (≥ 61 s without payments).
- Never capture PAN/CVV in screenshots or notes.
- Record PASS / FAIL / NOT RUN per case.

### Startup

```bash
docker-compose up -d
gradle :ledger-service:bootRun
gradle :risk-service:bootRun
gradle :payment-service:bootRun
gradle :settlement-service:bootRun
gradle :metrics-projection:bootRun
gradle :notification-service:bootRun
gradle :checkout-bff:bootRun
cd storefront-web && npm ci && npm run dev
```

| Component | Address |
|---|---|
| Admin orders | `http://127.0.0.1:5173/admin/payments` |
| Admin settlement | `http://127.0.0.1:5173/admin/settlement` |
| Admin ledger | `http://127.0.0.1:5173/admin/ledger` |
| BFF | `http://localhost:8089` |
| Settlement (internal, diagnostics only) | `http://127.0.0.1:9097` |
| Kafka UI | `http://localhost:8088` |

Admin header for all BFF admin requests: `X-Admin-Token: dev-admin-token`
(unless `ADMIN_TOKEN` was overridden). **Not** `Authorization: Bearer`.

## 2. Reusable recipes

### Recipe Q — SQL

```bash
docker exec fincore-postgres-1 psql -U fincore -d fincore -tAc "<query>"
```

### Recipe K — inject historical captures for an isolated merchant

Pick `MERCHANT=manual-<uuid>`, `DAY=<yesterday, YYYY-MM-DD UTC>`, and two new
payment UUIDs `P1`, `P2`:

```bash
cat <<EOF | docker exec -i fincore-kafka-1 /opt/kafka/bin/kafka-console-producer.sh \
  --bootstrap-server localhost:9092 --topic payment.captured
{"schemaVersion":2,"status":"CAPTURED","paymentId":"$P1","merchantId":"$MERCHANT","merchantRef":"m-$P1","processorRef":"capture-$P1","amount":10000,"currency":"USD","capturedAt":"${DAY}T12:00:00Z"}
{"schemaVersion":2,"status":"CAPTURED","paymentId":"$P2","merchantId":"$MERCHANT","merchantRef":"m-$P2","processorRef":"capture-$P2","amount":10000,"currency":"USD","capturedAt":"${DAY}T12:00:00Z"}
EOF
```

Expected (Q): `SELECT count(*) FROM settlement_captures WHERE merchant_id='$MERCHANT'` → `2`
within a few seconds. These events have no payment-service row, so they are
for settlement scenarios only (not order detail).

### Recipe B — create or refresh a batch

`POST {{bff}}/v1/admin/settlement/batches?merchantId=$MERCHANT&currency=USD&settlementDate=$DAY`

Or use the form on `/admin/settlement`. Save the returned `id` as `BATCH`.

### Recipe R — refund

`POST {{bff}}/v1/admin/settlement/refunds`

```json
{ "paymentId": "<id>", "idempotencyKey": "<new uuid>", "reason": "Manual test" }
```

Save `id` as `REFUND` and `adjustmentBatchId` (may be `null`).

## 3. Test cases

### S-01 Batch totals and fee snapshot

1. Recipe K, then Recipe B.
2. Expected: `status=OPEN`, `captureCount=2`, `grossMinor=20000`,
   `feesMinor=640`, `refundsMinor=0`, `netMinor=19360`, `batchKind=DAILY`.
3. Open `/admin/settlement/$BATCH`. Totals show USD 200.00 / 6.40 / 0.00 /
   193.60. Each capture row shows fee USD 3.20 and policy
   `USD_2_9_PERCENT_PLUS_30_V1`.
4. Repeat Recipe B. Expected: same `id`, still 2 items
   (Q: `SELECT count(*) FROM settlement_batch_items WHERE batch_id='$BATCH'` → `2`).

### S-02 Batch scope validation

| Request | Expected |
|---|---|
| `settlementDate` = today (UTC) or later | 400 |
| `currency=EUR` | 400 |
| Batch list `limit=0` or `limit=101` | 400 |
| Unknown batch ID | 404 |

### S-03 Refund before freeze rolls into the batch

1. With an `OPEN` batch from S-01, Recipe R for `P1`.
2. Expected: `status=REFUNDED`, `replayed=false`, `adjustmentBatchId=null`.
3. Reload the batch. Expected: `refundsMinor=10000`, `netMinor=9360`
   (fees are retained).
4. Q: `SELECT count(*) FROM ledger_transactions WHERE reference='refund:$REFUND'` → `1`
   within ~15 s. `SELECT actor FROM refund_audit_events WHERE refund_id='$REFUND'` → `local-admin`.

### S-04 Refund idempotency

1. Resend S-03's exact request (same key). Expected: same `id`,
   `replayed=true`; still one ledger transaction and one audit row.
2. Same payment, **new** key → 409 with the sanitized "conflicts with current
   state" message.
3. Same key, **different** payment → 409.
4. Payment ID with no ingested capture → 404.
5. Body containing `"actor":"someone-else"` → stored actor is still `local-admin`.

### S-05 Clean reconciliation freezes the batch

1. On `/admin/settlement/$BATCH`, Report reference `manual-$BATCH`, CSV:

   ```text
   processorRef,currency,amountMinor,feeMinor
   capture-P1,USD,10000,320
   capture-P2,USD,10000,320
   ```

2. Import. Expected: run shows 2 matched, 0 mismatched, 0 missing, no BREAK.
   Batch heading shows `RECONCILED`. Import button is disabled.
3. Open the run link. Expected: two `MATCHED` rows with internal and external
   amounts and fees side by side.
4. Retry the import through the API. Expected: 409.

### S-06 Reconciliation breaks keep the batch OPEN

Use a **new** merchant (Recipe K + B). Import each CSV as a separate run:

| CSV change | Expected classification | Batch status |
|---|---|---|
| `capture-P2` fee `321` | P2 `MISMATCHED` | OPEN |
| Omit `capture-P2` | P2 `MISSING_EXTERNAL` | OPEN |
| Add `capture-unknown,USD,500,45` | `MISSING_INTERNAL` | OPEN |
| Correct CSV | all `MATCHED` | RECONCILED |

All four runs remain listed under "Runs"; earlier runs are not removed.

Client-side rejections (no request sent): wrong header, `EUR` row, `100.50`
amount, `0` amount, negative amount on a DAILY batch, duplicate reference,
unclosed quote. Server rejects a direct API report with a foreign currency
with 400.

### S-07 Payout

1. On the RECONCILED batch from S-05, click **Pay out**.
2. Expected: status `PAID_OUT`; second payout via API → 409.
3. Q (after ~15 s):

   ```sql
   SELECT a.account_ref, e.entry_type, e.amount
   FROM ledger_entries e
   JOIN ledger_transactions t ON t.id = e.transaction_id
   JOIN accounts a ON a.id = e.account_id
   WHERE t.reference = 'settlement:$BATCH';
   ```

   With S-03's refund applied: `MERCHANT_RECEIVABLE DEBIT 100.0000`,
   `PROCESSOR_FEES CREDIT 6.4000`, `MERCHANT_PAYOUT CREDIT 93.6000`.
   Debits minus credits = `0.0000`.
4. Payout on an `OPEN` batch → 409.

### S-08 Late refund against a frozen batch (run twice: RECONCILED and PAID_OUT)

1. New merchant: Recipe K + B, reconcile cleanly (S-05). For the PAID_OUT
   variant, also pay out.
2. Save the original batch JSON (`GET …/batches/$BATCH`).
3. Recipe R for `P2` with key `K`. Expected: `adjustmentBatchId` is a UUID.
4. Replay with key `K`. Expected: `replayed=true`, same `adjustmentBatchId`.
5. `GET …/batches/$BATCH` equals the saved JSON exactly (no total or status
   change).
6. Reload the original batch page. "Refund adjustments" lists
   `Adjustment <id>` with net −USD 100.00, status OPEN.
7. Open the adjustment. Expected: "Refund adjustment · simulated merchant
   recovery" banner, link to the original batch, one item
   `refund:$REFUND` amount −USD 100.00, fee 0.00, policy `REFUND_ADJUSTMENT`;
   button reads **Simulate recovery** and is disabled.
8. Import CSV:

   ```text
   processorRef,currency,amountMinor,feeMinor
   refund:$REFUND,USD,-10000,0
   ```

   Expected: RECONCILED, Simulate recovery enabled.
9. Click **Simulate recovery**. Expected: `RECOVERED`; another payout → 409.
10. Q: `settlement:<adjustment id>` journal has
    `MERCHANT_PAYOUT DEBIT 100.0000` and `MERCHANT_RECEIVABLE CREDIT 100.0000`.
    The original `settlement:$BATCH` journal (PAID_OUT variant) is unchanged:
    still one transaction.
11. RECONCILED variant only: the original batch can still be paid out
    afterwards, and its payout journal balances.

### S-09 Order detail refund from the UI

1. Make a real checkout (USD 100.00, test card `4242…`). Wait for
   Q: `SELECT count(*) FROM settlement_captures WHERE payment_id='<id>'` → `1`.
2. Open `/admin/payments/<id>`. Expected: status `CAPTURED`, card brand and
   last4 only, capture journal (`DEBIT … PROCESSOR_CLEARING`, `CREDIT …`).
3. Refund button is disabled until a reason is entered.
4. Click **Refund payment** → confirm dialog. **Cancel** sends nothing
   (Q: no `settlement_refunds` row).
5. Confirm. Expected: "Refund recorded: …", then the reversal journal appears
   once the ledger has processed it.
6. Network retry: stop settlement-service, confirm a refund on another
   captured order (error, "Retrying is safe"), start settlement-service, retry.
   Expected: exactly one refund row; the idempotency key in
   `sessionStorage["fincore-refund:<id>"]` was reused.
7. Known gap: after reload the order still shows `CAPTURED` (payment-service
   isn't told about refunds). A second refund attempt replays or returns 409;
   it never creates a second refund.

### S-10 Ledger explorer

1. `/admin/ledger` lists accounts including `REVENUE:PROCESSOR_FEES` and
   `LIABILITY:MERCHANT_PAYOUT` with balances.
2. Select `LIABILITY:MERCHANT_RECEIVABLE`; entries show `payment:`, `refund:`
   and `settlement:` references (latest 200).
3. Click a reference; the journal shows all its entries and is balanced.
4. `GET /v1/admin/integrity/balances` → `healthy: true`, no drifted accounts.

### S-11 Admin authorization and error sanitization

1. Every route in section 12 of the architecture guide without
   `X-Admin-Token` → 401.
2. With settlement-service stopped: `GET /v1/admin/settlement/batches` → 503
   "Admin data is temporarily unavailable". No upstream stack trace or body.
3. Upstream 409 (e.g. S-04 step 2) shows the sanitized message, not
   settlement's internal text.

### S-12 Capture ingestion robustness (optional, Kafka UI)

1. Re-send an S-01 event unchanged → still one capture row.
2. Re-send it with a different amount → original row unchanged; after three
   retries the message appears on the dead-letter topic.
3. Send a `schemaVersion: 1` event → dead-letter topic; no capture row.

## 4. Automated equivalents

```bash
gradle :settlement-service:test :ledger-service:test :checkout-bff:test
cd storefront-web && npm test && npm run test:e2e
```

`e2e/settlement.spec.ts` covers S-03/S-04 (replay), S-05, S-07, S-08 (both
variants) and S-09 steps 1–5. It needs settlement-service on 9097 plus the
full checkout stack, waits out velocity TTLs instead of clearing Redis, and
leaves its history in place.
