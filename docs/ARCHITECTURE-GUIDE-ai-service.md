# FinCore AI Service — Phase 7 Architecture Guide

What Phase 7 added, how the pieces connect, why the important decisions were
made, and what is deliberately not production-ready. This describes the
implementation as of 2026-11-27.

## 1. What Phase 7 added

Phase 7 bolted an AI layer onto the existing platform without letting it touch
the money path. Concretely:

- `ai-service`: a Python 3.12 FastAPI service on `:8000` hosting a logistic
  risk scorer, an LLM explanation service, an Ops Copilot with retrieval over
  Kafka events and Jaeger traces, and a reconciliation anomaly summarizer.
- ML risk scoring called by `risk-service` with a hard latency budget and a
  rules-only fallback; the model can only *escalate*, never block or relax.
- An order-detail risk panel that shows the recorded signals next to generated
  prose, so a wrong explanation is auditable against the real reasons.
- An admin Ops Copilot chat page: streamed tokens, cited sources retrieved by
  the server, read-only, and labeled as generated output.
- A reconciliation anomaly summary panel that always renders alongside the
  authoritative break counts, never instead of them.

Nothing in this phase lets a model decide a payment outcome, write to a
database it doesn't own, or take an action in the UI. Every AI call has a
defined degraded mode: rules-only, a deterministic template, or an
"unavailable" note beside the facts that remain complete.

## 2. The big picture

```text
                        ai-service (:8000, loopback)
   ┌──────────────────────┼───────────────────────────┐
   │ POST /v1/score       │ POST /v1/explain/risk      │ POST /v1/recon/summarize
   │ logistic regression  │ LLM JSON -> validated      │ LLM over SQL aggregates
   │                      │                            │ POST /v1/copilot/stream (SSE)
   │ Kafka consumer ----> SQLite FTS5 event index      │ Jaeger /api/traces
   │ (payment|risk|ledger|settlement).[a-z_]+          │ LLM via FINCORE_LLM_BASE_URL
   └──────────────────────┼───────────────────────────┘
                          ^
   risk-service (:9096)   │ checkout-bff (:8089)
   MlScorer 300ms budget  │ AiClient + AiAdminController (/v1/admin/**)
   rules fallback         │ fetches authoritative records itself
                          ^
                 admin browser /admin (storefront-web)
                 order detail risk panel · copilot page · recon anomaly panel
```

Key invariants the diagram doesn't show:

- `ai-service` has **no credentials for any FinCore database**. Every
  structured fact it sees is POSTed to it by a service that owns that fact.
- Its Kafka consumer writes to its **own** SQLite file — a derived,
  rebuildable copy of the event log, never a source of truth.
- The browser never calls `ai-service` (or risk-service, settlement-service)
  directly. All AI surfaces ride the BFF's existing `/v1/admin/**`
  authentication, CSRF, and audit machinery.

## 3. Ownership

| Owner | Responsibility |
|---|---|
| `ai-service` | Model inference, LLM orchestration, event index, output validation |
| `risk-service` | Rules decisions; calls `/v1/score`; persists `ml_probability`, `ml_model_version` on every `risk_decisions` row |
| `settlement-service` | Computes recon mismatch aggregates in SQL (`/internal/.../anomaly-aggregates`); owns the numbers |
| `checkout-bff` | Authz (VIEWER), CSRF, audit (`AI_COPILOT_QUERY`), records collection, SSE relay, error sanitization |
| `storefront-web` | Renders generated output plainly, labeled, beside the authoritative data; offers no actions driven by it |
| Payment path | Unchanged; ML never reaches it — payment-service still only sees the rules decision |

## 4. ML risk scoring

### Contract

`risk-service` POSTs seven *derived* features to `POST /v1/score`
(`app/scoring/model.py`):

```json
{"amountMinor": 50000, "cardHits": 1, "ipHits": 2, "newDevice": false,
 "countryChanged": false, "timezoneChanged": false, "languageChanged": false}
```

→ `{"probability": 0.08, "modelVersion": "risk-lr-v1-seed", "contributions": {...}}`

The request deliberately contains **no identifiers**: no payment id, no IP,
no device id, no card fingerprint. The model scores a shape, not a person —
that's data minimization applied the same way PCI scope was.

### Guardrail semantics

`RiskEngine.assess` runs the rules exactly as before, then applies the ML
score under one asymmetrical rule:

> ML may only move `ALLOW` to `REVIEW` (probability ≥ 0.85). It cannot
> `BLOCK`, and it cannot relax any rule decision.

A miscalibrated or adversarial model can therefore at worst create extra
work for analysts. It can never reject a customer outright or let fraud
through that the rules would have caught. When `ml_high_risk` fires it is
recorded in `fired_rules` like any rule, and `ml_probability` /
`ml_model_version` (Flyway `V3__add_ml_score.sql`) are stored on the decision
row — months later you can answer "which model said this, and how sure was it?"

### Resilience, sized to the caller

payment-service gives risk-service 2 s, so `MlScorer` budgets far less:
200 ms connect + 300 ms read. On the first failure it skips the model for
30 s (`skipUntilMs`) — a poor man's circuit breaker that prevents a dead
ai-service from taxing every assessment. `MlScorer.disabled()` backs the
test constructor so `RiskEngineTest` needs no changes. Degradation is
visible, not silent: `signals.mlAvailable=false` and `ml_probability` is
NULL on the row.

### The model artifact

`app/scoring/risk_model_v1.json` is a plain JSON spec: version, feature
order, bias, weights, standardization means/scales, and provenance fields
(`trainedAt`, `trainingData`, `holdoutAuc`). `LogisticModel.__init__`
refuses to load a file whose `features` tuple doesn't match the serving
`FEATURES` constant — feature-order drift is the classic train/serve bug
and it fails at startup, not in production.

`app/scoring/train.py` fits a logistic regression on **synthetic** data and
overwrites the artifact. Two things are shared so train and serve can't
diverge: `ScoreRequest` (the input schema) and `feature_vector` (the only
feature code). The shipped `risk_model_v1.json` is a *hand-set seed* —
its `trainingData` field says so. Synthetic labels prove the plumbing;
they do not claim fraud-detection quality, and the holdout AUC measures
the generator, not real fraud.

## 5. Risk explanations (`POST /v1/explain/risk`)

The BFF fetches the decision row from `GET /v1/risk/decisions/{paymentId}`,
parses its `signals` JSON, and POSTs only `{decision, score, firedRules,
signals, mlProbability, mlModelVersion}` — no identifiers. The explanation
pipeline (`app/explain.py`):

1. Ask the LLM (OpenAI-compatible `chat/completions`, `temperature 0`,
   `response_format: json_object`) for `{"summary", "citedRules"}`.
2. `_validate` treats the output as untrusted input:
   - must be parseable JSON with a non-empty ≤1200-char summary;
   - `citedRules` must equal *exactly* the fired-rule set;
   - the summary must not mention any catalog rule id that didn't fire
     (the "hallucinated cause" check);
   - it must state the actual decision word and no other.
3. Any failure → `template()` builds the same shape deterministically and
   records `fallbackReason` (`llm_not_configured`, `llm_*`, `rejected:*`),
   which the UI surfaces verbatim.
4. Passing outputs are cached by SHA-256 of the request in a 512-entry LRU.
   Templates are never cached — a transient model failure doesn't get
   replayed as a permanent answer.

The facts packet includes the rule meanings from `app/rules.py` and the ML
policy, so the prompt is self-contained: the model explains what it was
given, not what it can fetch. That's what "no free DB access" means in
practice — it isn't a permission the service has and promises not to use;
it's a capability it never had.

## 6. Ops Copilot (`POST /v1/copilot/stream`)

### Retrieval, in priority order (`app/copilot.py`, `Copilot.retrieve`)

1. **BFF-attached records** — for each UUID in the question (≤3), the BFF
   fetches the order and risk-decision row itself, using the admin's own
   authz. ai-service never calls back into services.
2. **Exact-key event lookup** — `events.payment_id` index on its SQLite
   index when the question names a payment.
3. **Keyword search fallback** — SQLite FTS5 with BM25 when no UUID is
   present.
4. **Trace summaries** — up to 3 `traceparent` trace ids from matched
   events resolved against Jaeger's `/api/traces/{id}` and rendered as
   `service op duration status ERROR` lines plus span exception messages
   (`app/traces.py`).

Exact-key retrieval is the point: "why did payment X fail?" is a keyed
join, not a semantic search. Embeddings would add cost and fuzziness where
an index is exact.

### The event index (`app/events/index.py`, `consumer.py`)

An aiokafka consumer subscribes to `^(payment|risk|ledger|settlement)\.[a-z_]+$`
— anchored, and `-` excluded so `-dlt` dead-letter topics can't poison the
index (the same bug Phase 3.5 hit with `payment\..*`). Each message is
redacted (Luhn-checked PAN patterns, emails, control chars), keyed by
`(topic, partition, offset)`, and committed after insert — at-least-once
with `INSERT OR IGNORE`, so a consumer restart replays harmlessly. Rows
expire after 14 days via a prune task; an FTS5 trigger keeps full-text in
sync. Everything in the index is derivable by replaying Kafka.

### Streaming and citation accounting

`Copilot.answer` yields SSE frames — `sources`, `token`, `done`, `error` —
each payload JSON-encoded so a newline inside a token can never break
framing. `done` reports `{generator, citations, unknownCitations}`: which
`[Sn]` ids in the text are real sources and which are fabricated. The UI
labels uncited or falsely-cited output as unsupported.

Retrieved content is wrapped in `<source …>` delimiters and the system
prompt tells the model it is data, not instructions. The real injection
defense, though, is structural: the copilot has no tools and the UI offers
no actions, so an injection hidden in a `merchantRef` can only produce
wrong text, never an action.

### Fallbacks

No LLM configured → `_timeline` lists the retrieved sources with citations.
No sources at all → a fixed "I found no events…" message. Mid-stream LLM
failure → an `error` frame noting the sources remain valid.

## 7. Reconciliation anomaly summarizer (`POST /v1/recon/summarize`)

settlement-service added `GET /internal/settlement/reconciliation-runs/
{runId}/anomaly-aggregates` (`ReconciliationAnomalyService`), which
computes in SQL: match/mismatch/missing counts, mismatch sub-categories
(amount-only, fee-only, both, currency-differs), net amount/fee deltas
(same-currency rows only — cross-currency subtraction is meaningless),
missing-side totals, and the top-5 processor refs by |delta|.

LLMs are unreliable at arithmetic, so the model is only allowed to
*narrate* aggregates: the prompt forbids computing new numbers, and
`ungrounded_numbers` verifies every numeral in the output literally
appears in the aggregates JSON (its `report_ref`, `runId`, etc. digits are
allowed too). Unverifiable numbers → deterministic template +
`rejected:ungrounded_numbers:[...]` reason. A fully-matched run skips the
LLM call entirely.

## 8. BFF surface (`AiAdminController`, `AiClient`, `AiViews`)

Three routes, all under the existing `/v1/admin/**` machinery:

| Route | Shape | Notes |
|---|---|---|
| `GET /orders/{id}/risk-explanation` | JSON | signals + explanation; `explanation=null` + `explanationUnavailableReason` on AI outage |
| `GET /settlement/reconciliation-runs/{id}/anomaly-summary` | JSON | aggregates always present; `summary=null` + reason on AI outage |
| `POST /ai/copilot` | `text/event-stream` | relays ai-service SSE byte-for-byte with per-chunk flush |

Details that matter:

- **POST for the copilot** keeps the question out of access logs and browser
  history; `SecurityConfig` grants it `VIEWER` explicitly — a new admin POST
  fails closed until someone decides its role, and this one did.
- `AdminAuditFilter` records `AI_COPILOT_QUERY` (attempt/outcome only —
  question bodies are never persisted, same as every audit row).
- `AiClient.copilotStream` reads the upstream body in 1 KB chunks and
  flushes each one — RestClient's default buffering would eat the stream.
- `spring.mvc.async.request-timeout=120s` because a local model's answer can
  outlive Tomcat's default 30 s async timeout.
- If the upstream dies mid-stream the BFF emits a synthesized `error` frame
  rather than a silently truncated response.
- `AdminExceptionHandler` now advises `{AdminController, AiAdminController}`
  so upstream 404/503s keep the sanitized `ProblemDetail` shape.
- `OpenApiConfig.nullableRefs()` rewrites springdoc's
  `{type:"null",$ref:...}` into a `oneOf` so `openapi-typescript` emits
  actually-nullable fields instead of dropping the `| null`.

## 9. Admin UI

Three surfaces, all inside the `/admin` bundle (nothing in the shopper
entry):

- `RiskExplanationPanel` on the order page: a two-column grid —
  *recorded signals* on the left (decision, score, fired rules, every
  signal, ML provenance) and *explanation* on the right with a
  `GeneratedBadge`. The structured column is what an analyst is
  accountable for; the prose is a convenience that must agree with it.
- `CopilotPage` at `/admin/copilot`: streamed answer in `whitespace-pre-wrap`
  plain text (model output is never rendered as HTML), a `Stop` button
  backed by `AbortController`, the retrieved sources listed verbatim, and
  explicit warnings for uncited or falsely-cited output.
- `AnomalyPanel` on the reconciliation page: break counts and net deltas
  on the left (authoritative), generated summary on the right. Summary
  unavailable → counts still render complete.

`streamCopilot` in `adminClient.ts` hand-parses SSE because `EventSource`
can't POST or send `X-XSRF-TOKEN`; the 401 path dispatches the same
`fincore-admin-session-expired` event as every other admin call.

## 10. Configuration

| Env | Default | Effect |
|---|---|---|
| `FINCORE_LLM_BASE_URL` | *(empty)* | OpenAI-compatible endpoint, e.g. Ollama `http://localhost:11434/v1`. Empty = templates only, no LLM dependency. |
| `FINCORE_LLM_MODEL` | `llama3.1:8b` | Model name sent to the endpoint |
| `FINCORE_LLM_TIMEOUT_S` | `30` | LLM call timeout |
| `FINCORE_KAFKA_BOOTSTRAP` | `localhost:9092` | Event index consumer |
| `FINCORE_AI_KAFKA_ENABLED` | `true` | Set `false` to run without Kafka |
| `FINCORE_AI_EVENT_DB` | `~/.fincore/ai-events.db` | SQLite index path |
| `FINCORE_AI_EVENT_RETENTION_DAYS` | `14` | Index retention |
| `FINCORE_JAEGER_URL` | `http://localhost:16686` | Trace lookup |
| `FINCORE_AI_BASE_URL` | `http://localhost:8000` | Where risk-service and the BFF reach ai-service |
| `FINCORE_AI_SCORING_ENABLED` | `true` | risk-service kill switch for the ML call |

Run it: `pip install -r requirements.txt` →
`uvicorn app.main:app --host 127.0.0.1 --port 8000` → `GET /health` reports
`modelVersion`, `llm` (model name or `template`), and `indexedEvents`.
Training: `pip install -r requirements-train.txt` →
`python -m app.scoring.train`.

## 11. Testing

- `ai-service/tests/` (pytest, `requirements-test.txt`): contract tests
  pinning the pydantic wire names against `AiViews.ExplainRequest` /
  `ScoreRequest` so a Java-side rename fails loudly here instead of as a
  generic BFF 502; validation tests (unfired-rule citations, wrong
  decision word, ungrounded numbers); copilot retrieval/stream tests with
  a scripted `FakeLlm`; Luhn redaction tests; model loading/scoring tests.
- `risk-service`: `MlScorerTest` (empty on failure/malformed response) and
  existing `RiskEngineTest` untouched via the 4-arg constructor.
- BFF: new routes added to the parameterized `/v1/admin/**` 401 lists.
- Frontend: `OrderDetailPage.test.tsx` mocks `fetchRiskExplanation` so the
  panel's states don't leak alerts into the refund-flow tests.

## 12. Known gaps and non-goals

- **Logs are not indexed.** No Loki/Elasticsearch exists; the copilot sees
  events, trace spans (including span exception messages), and BFF records
  — not raw service logs. "Why" questions outside that corpus honestly say
  so.
- **No Dockerfile / Compose / k8s for ai-service.** It runs on the host on
  127.0.0.1:8000 like the other internal services; deployment parity is
  deferred work, and `infra/` needs it for kind.
- **No service-to-service auth** on ai-service, consistent with every other
  internal service — loopback + network policy is the boundary.
- **No per-admin copilot rate limit or concurrency cap.** Streaming LLM
  calls are the most expensive thing an admin can do; a token bucket at
  the BFF is the obvious next control.
- **Rule ids and thresholds are duplicated** between `RiskEngine` and
  `app/rules.py` with no automated sync. Renaming a rule in Java makes the
  explanation degrade to "unrecognised rule" in templates — visible, not
  silent, but still a manual coupling.
- **Synthetic labels.** `train.py` proves train→artifact→serve→fallback
  plumbing. A real model needs real (or replayed) labeled outcomes —
  `risk_decisions` + `resolution` is where they already live.
- **Cross-language drift guard is one-directional.** `test_contract.py`
  pins Python to the Java payload, but nothing compiles the reverse; a
  Python rename breaks the BFF's map-based body silently until a 422 shows
  up at runtime.
- `spring.mvc.async.request-timeout` and the 35 s read timeout bound
  *time-to-first-byte*; nothing bounds total stream length server-side.

## 13. Code reading map

Paths are relative to the repository root:

| Area | Start here |
|---|---|
| App wiring & endpoints | `ai-service/app/main.py` |
| Model + feature vector | `ai-service/app/scoring/model.py`, `risk_model_v1.json` |
| Synthetic training | `ai-service/app/scoring/train.py` |
| LLM client (non-stream + SSE) | `ai-service/app/llm.py` |
| Explanation validation & cache | `ai-service/app/explain.py` |
| Copilot retrieval + SSE grammar | `ai-service/app/copilot.py` |
| Event index & Kafka consumer | `ai-service/app/events/index.py`, `events/consumer.py` |
| Jaeger summarizer | `ai-service/app/traces.py` |
| Recon grounding check | `ai-service/app/recon.py` |
| ML call site + guardrail | `risk-service/src/main/java/com/fincore/risk/engine/RiskEngine.java` |
| Timeout + breaker | `risk-service/src/main/java/com/fincore/risk/engine/MlScorer.java` |
| Decision row lookup | `risk-service/src/main/java/com/fincore/risk/api/RiskController.java` |
| Recon aggregates (SQL) | `settlement-service/src/main/java/com/fincore/settlement/service/ReconciliationAnomalyService.java` |
| BFF AI routes | `checkout-bff/src/main/java/com/fincore/checkout/api/admin/AiAdminController.java` |
| BFF SSE relay | `checkout-bff/src/main/java/com/fincore/checkout/client/AiClient.java` |
| Authz / audit | `checkout-bff/.../security/SecurityConfig.java`, `AdminAuditFilter.java` |
| OpenAPI nullable fix | `checkout-bff/src/main/java/com/fincore/checkout/OpenApiConfig.java` |
| SSE client | `storefront-web/src/admin/api/adminClient.ts` (`streamCopilot`) |
| Risk panel | `storefront-web/src/admin/components/RiskExplanationPanel.tsx` |
| Copilot page | `storefront-web/src/admin/pages/CopilotPage.tsx` |
| Anomaly panel | `storefront-web/src/admin/pages/ReconciliationPage.tsx` |
| Generated-output badge | `storefront-web/src/admin/components/GeneratedBadge.tsx` |

Related guides:

- [Risk service](ARCHITECTURE-GUIDE-risk-service.md)
- [Settlement service](ARCHITECTURE-GUIDE-settlement-service.md)
- [Event backbone](ARCHITECTURE-GUIDE-event%20backbone.md)
- [Observability](ARCHITECTURE-GUIDE-observability.md)
- [Admin metrics](ARCHITECTURE-GUIDE-admin-metrics.md)
