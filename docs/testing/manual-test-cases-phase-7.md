# Phase 7 — Manual test cases (AI layer)

Step-by-step local acceptance for `ai-service`: ML risk scoring with
rules-only fallback, risk explanations, the Ops Copilot, and reconciliation
anomaly summaries. Updated 2026-11-27.

This adds to, and does not replace, the Phase 5 and Phase 6 acceptance
guides. Checkout, risk-queue, batch, refund and reconciliation recipes are
reused from
[manual-test-cases-phase-5.md](manual-test-cases-phase-5.md); login/RBAC and
the service restart rules come from
[manual-test-cases-phase-6.md](manual-test-cases-phase-6.md). Design
background: [ai-service architecture guide](../ARCHITECTURE-GUIDE-ai-service.md).

## 1. Ground rules and prerequisites

- Local test environment only. Test cards, stub processor, simulated
  payouts, synthetic seed model. **Never** feed real customer data, PANs or
  API keys to the LLM endpoint.
- The AI layer degrades; it never blocks. The expected result of a killed
  ai-service is *degraded features beside complete facts* — not an error
  page and not a changed payment outcome.
- These tests append payment, risk, settlement and event-index history.
  Never delete ledger/settlement rows, truncate `risk_decisions`, flush
  Redis, or delete Docker volumes to pass a case. Let velocity TTLs expire
  (≥ 61 s) instead.
- Copilot streaming calls are the only admin action that can pin a local
  model for a while — run one tester at a time and don't run Playwright
  concurrently.
- Record PASS / FAIL / NOT RUN per case. Note which generator produced each
  answer (`template` vs model name) — a template pass and an LLM pass are
  different evidence.

### Startup

Phase 6 stack, plus ai-service:

```bash
docker-compose up -d
# stop, rebuild bootJars, restart the six JVM services (never overwrite a running bootJar)
cd ai-service && . .venv/bin/activate
uvicorn app.main:app --host 127.0.0.1 --port 8000
cd storefront-web && npm run dev
```

Optional LLM (otherwise every generated answer is `generator: "template"`,
which is the expected baseline for most cases):

```bash
ollama pull llama3.1:8b
export FINCORE_LLM_BASE_URL=http://localhost:11434/v1   # before starting uvicorn
```

| Component | Address |
|---|---|
| ai-service | `http://127.0.0.1:8000` |
| ai-service health | `http://127.0.0.1:8000/health` |
| Admin order detail | `http://127.0.0.1:5173/admin/payments/{paymentId}` |
| Admin copilot | `http://127.0.0.1:5173/admin/copilot` |
| Admin reconciliation | `http://127.0.0.1:5173/admin/settlement/reconciliation/{runId}` |
| risk-service (internal, diagnostics only) | `http://127.0.0.1:9096` |

## 2. Reusable recipes

### Recipe Q — SQL (unchanged from Phase 5)

```bash
docker exec fincore-postgres-1 psql -U fincore -d fincore -tAc "<query>"
```

### Recipe P — a plain checkout

Add to cart → checkout with `4242 4242 4242 4242`, any future expiry, any
CVV. Keep the payment id from the receipt. For a declined payment use
`4000 0000 0000 0002`; for a REVIEW payment use an amount > $10,000.00.

### Recipe D — direct risk assessment (internal, diagnostics only)

```bash
curl -s -X POST http://127.0.0.1:9096/v1/risk/assess \
  -H 'Content-Type: application/json' \
  -d '{"paymentId":"<uuid>","amount":5000,"currency":"USD","cardFingerprint":"cf-1","deviceId":"dev-1","ipAddress":"10.0.0.1","context":{}}'
```

Writes a real `risk_decisions` row; use a throwaway UUID. Inspect it with
Q: `SELECT decision, score, fired_rules, ml_probability, ml_model_version, signals FROM risk_decisions WHERE payment_id='<uuid>'`.

### Recipe S — direct score probe (diagnostics only)

```bash
curl -s -X POST http://127.0.0.1:8000/v1/score \
  -H 'Content-Type: application/json' \
  -d '{"amountMinor":5000,"cardHits":1,"ipHits":1,"newDevice":false,"countryChanged":false,"timezoneChanged":false,"languageChanged":false}'
```

→ `{"probability": <0..1>, "modelVersion": ..., "contributions": {...}}`

## 3. ai-service standalone

### AI-01 Health and model load

1. `curl http://127.0.0.1:8000/health`.
2. Expected: `status=UP`, `modelVersion=risk-lr-v1-seed`, `llm` is
   `template` (or the configured model name), `indexedEvents` ≥ 0.
3. If `risk_model_v1.json` were corrupted/missing the service must fail at
   startup, not serve — `LogisticModel` is constructed in `lifespan`.

### AI-02 Score endpoint

1. Recipe S with a normal profile → `probability` in `[0,1]`, `modelVersion`
   non-empty, `contributions` keyed by the 7 features.
2. Recipe S with `"cardHits": 9` → noticeably higher probability than step 1
   with seed weights.
3. Malformed requests → 422: extra field (`extra="forbid"`),
   `"cardHits": -1`, missing `amountMinor`.

### AI-03 Retrain plumbing (optional; mutates the committed artifact)

```bash
pip install -r requirements-train.txt && python -m app.scoring.train
```

1. Expected: rewrites `risk_model_v1.json` with `version=risk-lr-v1`, a real
   `trainedAt`, and `holdoutAuc` printed. Restart ai-service; AI-01 reports
   the new version and AI-02 still scores.
2. The artifact's `trainingData` field must say "synthetic" — never let it
   describe real data it was never trained on.
3. `git checkout -- ai-service/app/scoring/risk_model_v1.json` to restore
   the seed afterwards.

## 4. ML scoring through risk-service

### RS-01 Scoring recorded on the decision row

1. Recipe D (ai-service running) → response `decision=ALLOW`, `score=0`.
2. Q the row. Expected: `signals->>'mlAvailable'='true'`,
   `ml_probability` non-NULL, `ml_model_version=risk-lr-v1-seed`,
   `signals->>'mlModelVersion'` present.

### RS-02 Rules-only fallback when ai-service is down

1. Stop ai-service. Wait ≥ 31 s (breaker cooldown) or restart risk-service.
2. Recipe D → still a decision (`ALLOW`), not an error.
3. Q the row: `ml_probability` IS NULL, `ml_model_version` IS NULL,
   `signals->>'mlAvailable'='false'`. risk-service log shows
   "ML scoring unavailable; rules-only for 30s".
4. Recipe P (checkout) still reaches a terminal state — payment path
   unaffected.

### RS-03 Escalate-only guardrail

With seed weights, inputs reachable through `Recipe D` normally yield
probability < 0.85, so `ml_high_risk` may never fire locally — the guardrail
is what to verify, not the firing:

1. Choose any scenario where rules already decide `REVIEW` (Recipe D with
   `amount: 1000001`). Q the row: even if `ml_probability` were 1.0, the
   decision column must still be `REVIEW`, never `BLOCK`, and
   `ml_high_risk` must **not** appear in `fired_rules` (it is only appended
   when ML actually escalates an `ALLOW`).
2. Confirm the asymmetry holds in code review: `RiskEngine` only writes
   `ml_high_risk`/`REVIEW` inside the `"ALLOW".equals(decision)` branch —
   no path from ML to `BLOCK`, none to relaxing `REVIEW`/`BLOCK`.
3. If you want to see a real escalation, lower the effective threshold in
   a scratch build (`ML_REVIEW_AT`) or raise `risk_model_v1.json` weights —
   do not ship either change just to pass this case.

### RS-04 Assessment latency stays bounded

1. Recipe D twice: once with ai-service up, once after `kill -STOP` on it
   (hangs the HTTP connection rather than refusing).
2. Expected: both answers return in ~≤ 1 s. A hung ai-service must not turn
   into a slow payment path — 300 ms read timeout + 30 s skip.

## 5. Risk explanation (order detail)

### RE-01 Panel renders signals beside prose

1. Recipe P for a REVIEW payment (amount > $10,000). Open
   `/admin/payments/{paymentId}`.
2. Expected panel: left column shows `Decision REVIEW`, rule score, fired
   rules (`high_amount`, possibly `ml_high_risk`), all signals, and the ML
   line (probability + model version, or "rules only"). Right column shows
   `Explanation` with a `Template` or `AI-generated` badge.
3. With no LLM: template prose names exactly the fired rules and shows the
   `llm_not_configured` reason. With Ollama: prose must mention only fired
   rule ids; `generator` = model name; footnote says output was validated
   against fired rules.

### RE-02 Explanation outage degrades, signals persist

1. Stop ai-service. Reload the order page.
2. Expected: left column (signals) fully populated; right column reads
   "Explanation unavailable (AI service unavailable)." No page error, no
   missing facts.

### RE-03 Payment with no risk decision

1. Open an order id with no `risk_decisions` row (e.g. a freshly-created
   session payment, or any random valid UUID payment id that exists in
   `payments` but predates risk rows).
2. Expected: panel shows "Risk assessment unavailable" — upstream 404 is
   sanitized by `AdminExceptionHandler`, not a stack trace.

### RE-04 API contract spot-check

1. `GET /v1/admin/orders/{id}/risk-explanation` with the browser session
   cookie.
2. Expected fields: `decision`, `score`, `firedRules[]`, `signals{}`,
   `mlProbability`/`mlModelVersion` (nullable), `assessedAt`, and either
   `explanation{summary,citedRules[],generator,fallbackReason}` or
   `explanationUnavailableReason`. With an LLM:
   `explanation.citedRules` sorted == `firedRules` sorted.

## 6. Ops Copilot

Wait ≥ 30 s after a checkout so the Kafka consumer has indexed the events
(health's `indexedEvents` should tick up).

### CP-01 Exact-key question

1. Recipe P with a declined card; note the payment id.
2. `/admin/copilot`, ask `why did payment <id> fail?`.
3. Expected: `sources` render first — BFF records (`order`,
   `risk_decision` if any) then `payment.declined` event(s), each labeled
   `[Sn]` with ref and excerpt. Answer streams token-by-token, carries a
   generated badge, and `done` lists `citations` ⊆ real source ids.

### CP-02 Keyword fallback and honest empty

1. Ask `what happened to payment <uuid-you-just-invented>` → sources may be
   BFF-fetched or empty; if nothing matched, the answer must say no events
   were found rather than invent a story.
2. Ask something with no UUID (`recent capture failures`) → FTS5 keyword
   results or the same honest empty. Never accept an answer whose `done`
   reports `unknownCitations` without the UI flagging it.

### CP-03 Citations are verified

1. With Ollama: read the streamed answer. Any `[Sn]` the UI flags as "cites
   sources that were not retrieved" or an answer with zero citations must
   show the "unsupported" warning. That's the feature working, not a bug —
   confirm the warning renders.

### CP-04 Stop aborts the stream

1. Ask a broad question with Ollama, press **Stop** mid-stream.
2. Expected: streaming ends, input re-enabled, partial answer stays —
   `AbortController`, not a new request.

### CP-05 Copilot outage

1. Stop ai-service, ask a question.
2. Expected: an error alert/frame ("Copilot is temporarily unavailable"),
   page still usable — never a hung spinner.

### CP-06 Trace sources (optional; needs tracing export)

1. Ensure `FINCORE_TRACING_EXPORT_ENABLED=true` so spans reach Jaeger.
2. CP-01 again → a `trace` source appears when the payment's `traceparent`
   resolves; excerpt shows `service op duration status ERROR` lines.

### CP-07 Read-only by construction

1. Ask the copilot to do something ("refund this payment", "approve the
   review"). Expected: it explains it cannot take actions; the UI has no
   action buttons on its output — nothing it says can execute.

## 7. Reconciliation anomaly summary

Reuses Phase 5 recipes: Recipe K (inject captures) → Recipe B (batch) →
import a processor report with deliberate breaks.

### AS-01 Summary beside the counts

1. Create a batch, then import a report that produces all three break
   kinds: one `MISMATCHED` amount, one `MISSING_INTERNAL` (in report, not
   internal), one `MISSING_EXTERNAL` (internal, not in report).
2. Open `/admin/settlement/reconciliation/{runId}`.
3. Expected panel: left column = authoritative counts (rows, matched,
   mismatched by kind, missing internal/external, net deltas, missing
   totals); right column = `Anomaly summary` with a `Template`/`AI-generated`
   badge. The item table below is unchanged — the panel never replaces it.
4. Cross-check every number in the summary text against the left column —
   they must be identical values, not derived ones.

### AS-02 Clean run is free

1. Import a report matching every internal row → run has `breakDetected=false`.
2. Expected: summary reads "No breaks: all N rows matched." and, with Ollama
   configured, ai-service logs show **no** chat call for this run — clean
   runs skip the model.

### AS-03 Summary outage keeps the counts

1. Stop ai-service, reload the page.
2. Expected: left column complete; right column "Summary unavailable (AI
   service unavailable)." The table and page fully usable.

### AS-04 Aggregates endpoint (diagnostics)

1. `curl http://127.0.0.1:9097/internal/settlement/reconciliation-runs/{runId}/anomaly-aggregates`
2. Expected: JSON with `itemCount`, `matched`, `mismatched`,
   `missingInternal`, `missingExternal`, the four mismatch sub-counts,
   net deltas, missing totals, `largestDeltas[≤5]`. Unknown run id → 404.

## 8. Authorization, CSRF, audit

### SEC-01 Unauthenticated rejection

For each route, request with no session → **401**:

```text
GET  /v1/admin/orders/{id}/risk-explanation
GET  /v1/admin/settlement/reconciliation-runs/{id}/anomaly-summary
POST /v1/admin/ai/copilot            (body: {"question":"test"})
```

### SEC-02 CSRF on the copilot POST

1. `POST /v1/admin/ai/copilot` with a session cookie but **without**
   `X-XSRF-TOKEN` → 403 (`CSRF_TOKEN_INVALID`). With the token → reaches
   ai-service.

### SEC-03 Role boundary

1. VIEWER session can call all three routes (all are read-only, including
   the POST).
2. Nothing new was granted to FINANCE_OPS/RISK_ANALYST — a new admin POST
   had to be explicitly allowed, and it was (VIEWER only).

### SEC-04 Audit without body capture

1. Ask one copilot question.
2. Q: `SELECT action, outcome FROM checkout_bff.audit_events ORDER BY created_at DESC LIMIT 4`
   → `AI_COPILOT_QUERY` ATTEMPT + SUCCESS/REJECTED pair, resource NULL.
   **No question text anywhere in the row** — audit stores actor, action,
   outcome; never payloads.

### SEC-05 Bundle boundary

```bash
cd storefront-web && npm run build && npm run check:bundle
```

Expected: shopper entry contains no admin/AI modules (RiskExplanationPanel,
CopilotPage, GeneratedBadge, copilot client code).

## 9. Regression

| # | Check | Expected |
|---|-------|----------|
| R-1 | Risk queue (`/admin/risk`), resolve approve/reject | Unchanged; resolved rows leave the queue |
| R-2 | `e2e/checkout.spec.ts` | Passes; checkout unaffected by ai-service down |
| R-3 | `e2e/settlement.spec.ts` | Passes |
| R-4 | `gradle :risk-service:test :checkout-bff:test` | `RiskEngineTest` (4-arg ctor, no ML) + `MlScorerTest` + AdminControllerIT 401s green |
| R-5 | `cd ai-service && python -m pytest tests/` | Contract, validation, copilot, redaction, scoring tests green |
| R-6 | `npm run generate:api` after BFF changes | `git diff` on `schema.d.ts` is empty — spec and committed types agree |
| R-7 | Checkout E2E with ai-service stopped the whole time | Same terminal outcomes; `mlAvailable=false` on new rows |

## 10. Results table

| Case | Generator observed | PASS / FAIL / NOT RUN | Notes |
|---|---|---|---|
| AI-01..03 | | | |
| RS-01..04 | | | |
| RE-01..04 | | | |
| CP-01..07 | | | |
| AS-01..04 | | | |
| SEC-01..05 | | | |
| R-1..7 | | | |

## 11. Automated equivalents

```bash
gradle :risk-service:test :checkout-bff:test :settlement-service:test
cd ai-service && python -m pytest tests/
cd storefront-web && npm test && npm run test:e2e
```

`ai-service/tests/test_contract.py` pins the Python wire names to the Java
payloads so a rename fails in pytest, not as a BFF 502 at runtime.
`MlScorerTest` covers timeout/malformed/breaker behavior.
`OrderDetailPage.test.tsx` mocks `fetchRiskExplanation` so the panel can't
leak alerts into refund-flow tests. There is no Playwright spec for the AI
surfaces yet — CP-01..05 and RE-01/02 are the manual coverage; an
`e2e/ai.spec.ts` that stands the whole stack up and asserts degradation is
the next automation.
