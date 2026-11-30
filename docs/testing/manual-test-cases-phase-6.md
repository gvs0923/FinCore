# Phase 6 — Manual test cases (Security, Observability, Cloud)

Local development only. Use the laptop/Colima stack or `kind-fincore`. Never
run these against a paid cloud environment. Tests append stub payment, ledger
and audit history — never clear Redis counters or delete financial history to
make a result pass. Do not run Playwright or manual checkouts concurrently
with load tests.

Ports used below: BFF `8089`, ledger `9090`, payment `9091`, metrics `9095`,
risk `9096`, settlement `9097` (loopback only). Management ports are app port
+ 10000 (BFF `18089` … notification `19098`). Keycloak `8180`, Jaeger `16686`,
Prometheus `9099`, Grafana `3000`, nginx edge `8080`, Vite dev `5173`.

## 0. Pre-flight

| # | Step | Expected |
|---|------|----------|
| 0.1 | `gradle build` | All modules + Testcontainers ITs pass |
| 0.2 | `cd storefront-web && npm ci && npm run typecheck && npm run lint && npm test && npm run build` | Clean; includes the bundle-boundary check |
| 0.3 | `docker-compose up -d` | Postgres, Redis, Kafka, Keycloak, Jaeger (:16686), Prometheus (:9099), Grafana (:3000) all healthy |
| 0.4 | Stop, rebuild bootJars, restart the six JVM services | All respond on their ports. **Never overwrite a running service's bootJar** — Boot's nested-JAR classloader can fail lazy loads |
| 0.5 | Record commit (`git rev-parse HEAD`), dirty-tree status, host/Compose/kind mode, JVM options | Logged in the results table before any measurement |

## 1. Security — OIDC & RBAC

| # | Test | Steps | Expected |
|---|------|-------|----------|
| 1.1 | Admin login (finance) | Open `/admin`, log in as `admin` | Redirected to Keycloak and back; dashboard loads; redirect uses the configured public origin (`http://127.0.0.1:5173`), not the upstream Host |
| 1.2 | Finance is not superuser | As `admin`, try to resolve a risk review | Denied — `admin` is the finance role, not a superuser |
| 1.3 | Viewer role | Log in as the viewer account | Overview/timeseries/integrity readable; mutating actions (refund, risk resolution) denied at the BFF — hidden buttons are cosmetic only |
| 1.4 | Analyst role | Log in as the analyst account | Access matches the assigned role only |
| 1.5 | Unauthenticated API | `curl` every `/v1/admin/**` route with no token (overview, timeseries, integrity, settlement, risk queue) | 401 on all |
| 1.6 | Logout | Log out from `/admin`, then `curl /v1/admin/overview` | Session cleared; 401; logout redirect uses public base URL |
| 1.7 | No tokens in localStorage | DevTools → Application → Local Storage after login | No access/refresh tokens; session is a `SameSite=Lax` httpOnly cookie |
| 1.8 | X-Admin-Token gone | `curl -H "X-Admin-Token: <old-stub>" /v1/admin/overview` | 401 — stub header auth no longer works |
| 1.9 | Audit intent vs. outage | Make `checkout_bff.audit_events` unwritable, then attempt a refund as admin | 503 and the refund is NOT executed — unavailable intent storage blocks the action |
| 1.10 | Audit contents | Perform a refund and a risk resolution, then `SELECT * FROM checkout_bff.audit_events` | Intent + outcome rows per action; actor is the authenticated subject (never a client field); no bodies, query strings, display names, or arbitrary paths in rows |
| 1.11 | Actor headers at services | Trigger a refund; check settlement `*_audit_events`; then call settlement/payment directly without headers | Actor propagated via `X-Fincore-Actor-{Subject,Name,Roles}`; unauthenticated direct calls record [REDACTED_CVV_CVC_1] |
| 1.12 | PAN masking | Checkout with `[REDACTED_CREDIT_CARD_1]`; grep BFF + payment-service logs | No PAN or CVV anywhere; Luhn-valid 13–19 digit candidates are masked in messages |
| 1.13 | Risk pseudonym keys | With `FINCORE_RISK_PSEUDONYM_KEY` set, inspect Redis keys | Namespaced HMAC-SHA256 tokens (first 16 digest bytes); no raw IPs/device IDs |
| 1.14 | Non-local profile guard | Start BFF on a non-local profile with HTTP URLs and the demo secret | Startup refuses: non-local profiles require HTTPS public/issuer URLs, secure cookies and a non-demo secret (`FINCORE_PUBLIC_BASE_URL`, `FINCORE_OIDC_CLIENT_SECRET`) |
| 1.15 | Security headers (prod build) | `curl -I` the nginx-served storefront (:8080) | Enforced CSP `default-src 'self'` (self-only script/style, no `unsafe-inline`), `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy`, `Permissions-Policy`, `Cross-Origin-Opener-Policy` |
| 1.16 | CSP, no console violations | Browse shopper checkout + admin in a real browser against the nginx build | No CSP violations in console (zod runs `jitless`; a probe-eval violation is a regression) |
| 1.17 | Vite dev CSP | Load the Vite dev server | Works with nonced injected scripts; no violations |

## 2. Observability — metrics, traces, alerts

| # | Test | Steps | Expected |
|---|------|-------|----------|
| 2.1 | Prometheus endpoints | `curl localhost:18089/actuator/prometheus` … for each service's management port | Metrics exposed on the loopback management port only; `/actuator/prometheus` NOT reachable on the public app port |
| 2.2 | Prometheus scrape | Prometheus :9099 → Status → Targets | All 7 `fincore` targets UP via `host.docker.internal:<mgmt-port>` |
| 2.3 | Grafana dashboards | Open :3000, `fincore-services` dashboard | Panels populate; provisioned as code from `infra/grafana` |
| 2.4 | Custom metrics | Do a checkout, then query `fincore_payments_outcome`, `fincore_outbox_pending`, `fincore_outbox_oldest_age_seconds` | Outcome counter increments after commit only; outbox gauges exist per outbox table |
| 2.5 | End-to-end trace | Checkout in browser with `FINCORE_TRACING_EXPORT_ENABLED=true`; find the trace in Jaeger :16686 | One span tree: browser → BFF → payment → ledger; outbox publish resumes the request trace (`OutboxTrace`), not a fresh one |
| 2.6 | Poller span exclusion | Browse Jaeger service operations | No `tasks.scheduled.execution` spans flooding traces from the 500 ms pollers |
| 2.7 | Support reference | Force a checkout failure | Failure screen shows a 12-char support reference equal to the trace ID; `ApiError` carries it |
| 2.8 | Edge sampling | Send a traceparent with `sampled=0` from the browser | BFF ignores the client sample flag (`EdgeSamplingConfig`) |
| 2.9 | Alert: ServiceDown | Stop one JVM service ≥2m | `ServiceDown` fires in Prometheus alerts (`up == 0` for 2m) |
| 2.10 | Alert: OutboxStuck | Pause Kafka >60s continuously for 5m with pending events | `OutboxStuck` fires (`fincore_outbox_oldest_age_seconds > 60` for 5m); a short pause must NOT fire it |
| 2.11 | Alert: HighServerErrorRate | Force >5% 5xx for 5m (e.g. stop payment-service and drive checkouts) | Alert fires; recovers after the service returns |
| 2.12 | Alert: CheckoutP99Slow | Drive checkout traffic until p99 > 1s for 10m, or inject latency | `CheckoutP99Slow` fires as ticket severity |
| 2.13 | Latency reconciliation | Compare Grafana Micrometer p99 vs `/admin` custom-bucket p95/p99 on the same window | Numbers roughly agree within bucket resolution; a large disagreement is a bug in one of them |

## 3. Containers (Compose apps profile)

| # | Test | Steps | Expected |
|---|------|-------|----------|
| 3.1 | Build | `docker-compose --profile apps build` | All images build (Buildx/BuildKit required); on Apple Silicon/Colima `.env` has `FINCORE_JVM_EXTRA=-XX:UseSVE=0` |
| 3.2 | Up | `docker-compose --profile apps up -d` | 7 JVM services + nginx at localhost:8080 healthy; every published port bound to loopback |
| 3.3 | Full flow via nginx | Checkout `4242…` through :8080 | SUCCEEDED; admin login works via the nginx origin |
| 3.4 | Non-root | `docker exec <svc> id` | uid 10001 |
| 3.5 | Keycloak preservation | Before any container recreation | Back up Keycloak state first — data is container-local and imports do not update an existing realm; do not recreate it blindly |
| 3.6 | Data-preserving recreation | Apply the loopback-binding change to an existing stack | Recreate containers preserving volumes/data |

## 4. Kubernetes (kind)

Prereqs: `kind create --config infra/kind-cluster.yaml`, install **Calico
first** (kindnet does not enforce NetworkPolicies), populate the gitignored
`infra/k8s/secrets.env` from `secrets.env.example` (DB passwords must agree;
the demo OIDC secret must match the imported realm), load the eight dev
images, then `kubectl apply -k infra/`. Compose and kind cannot both own host
ports 8080/8180. On Apple Silicon apply the SVE JVM option via a local
Kustomize override (including Kafka and Keycloak).

| # | Test | Steps | Expected |
|---|------|-------|----------|
| 4.1 | Deploy | `kubectl --context kind-fincore -n fincore get pods` | All pods Ready; Postgres + Kafka on PVCs; Redis, Keycloak, Jaeger, settlement inbox ephemeral |
| 4.2 | Smoke | Reach the storefront via the kind stack and run a checkout | Full stub payment completes |
| 4.3 | NetworkPolicy deny | Ledger-labelled curl probe → `http://settlement-service:9097/` (3s timeout): `kubectl --context kind-fincore -n fincore run policy-ledger-probe --rm -i --restart=Never --image=curlimages/curl:8.12.1 --labels=app.kubernetes.io/name=ledger-service -- --connect-timeout 3 --max-time 3 http://settlement-service:9097/` | Connection times out under Calico |
| 4.4 | NetworkPolicy allow | Same probe with `--labels=app.kubernetes.io/name=checkout-bff` | Any HTTP response proves connectivity — run both probes; a timeout alone is ambiguous |
| 4.5 | Management port isolation | Probe a management path (port 8081) from a non-monitoring pod | Denied by default NetworkPolicies; needs an explicit monitoring-namespace allow rule to scrape |
| 4.6 | Rollout | `kubectl rollout restart` a service, wait on `rollout status` | Clean restart; checkout works after recovery |

## 5. Load tests (local only)

| # | Test | Steps | Expected |
|---|------|-------|----------|
| 5.1 | API comparison | `k6 run --summary-export=/tmp/fincore-dashboard-summary.json loadtest/dashboard-vs-checkout.js` | Baseline vs contended checkout p95 both <1s; 50 dashboard pollers do not degrade checkout; checks >99%. Defaults BFF `:8089`, Keycloak `:8180`; use `BFF=http://localhost:8080` for the nginx edge |
| 5.2 | Token lifetime | Setup phase only | `fincore-loadtest` client-credentials token ≥150s or the test aborts — never log or save access tokens; `LOADTEST_CLIENT_SECRET` overrides the demo secret |
| 5.3 | Browser vitals | `WEB=http://localhost:8080 k6 run --summary-export=/tmp/fincore-browser-summary.json loadtest/browser-checkout.js` (recent k6 + local Chromium; `K6_BROWSER_EXECUTABLE_PATH` if needed; never disable the sandbox) | LCP, CLS and `checkout_terminal_duration` recorded; REVIEW/FAILED are valid handoffs, not errors; exceptions/timeouts fail thresholds |
| 5.4 | Record results | Fill the results table + a findings paragraph in `docs/performance/README.md` | Env, commit, request rate, dataset, risk state and outcome mix recorded; no invented numbers |

## 6. Chaos scenarios (kind; explicit operator approval each run)

Run scenarios separately, save and restore replica counts, and record fault
start/end, observed statuses, metric snapshots and trace IDs. Wait for
`kubectl rollout status` and repeat a checkout after recovery. The canonical
runbook is `docs/performance/README.md` — this is the acceptance checklist.

| # | Scenario | Fault | Acceptance |
|---|----------|-------|------------|
| 6.1 | Keycloak down | `kubectl --context kind-fincore -n fincore scale deployment/keycloak --replicas=0` | Anonymous checkout still creates and completes a stub payment; a fresh anonymous admin browser cannot log in and sees a clean failure, not a redirect loop; existing sessions may remain valid (not a login-outage test); restore replicas and retry login |
| 6.2 | Payment pod killed mid-load | `kubectl --context kind-fincore -n fincore delete pod <payment-pod> --wait=false` | Deployment replaces the pod; retrying the same checkout session/Idempotency-Key proves at most one capture and one journal transaction (a fresh session does not prove idempotency); record restart-window errors and recovery time |
| 6.3 | Kafka paused | `kubectl --context kind-fincore -n fincore scale statefulset/kafka --replicas=0`, then restore | Keep submitting stub payments; record outbox pending count and `fincore_outbox_oldest_age_seconds`; backlog drains after recovery with no duplicate postings; a short pause must not fire `OutboxStuck` (>60s for 5m) |
| 6.4 | Network isolation | Ledger-labelled curl probe → `http://settlement-service:9097/` vs BFF-labelled probe (see 4.3/4.4) | Ledger probe times out under Calico; BFF probe gets an HTTP response |
| 6.5 | Broker pause mid-checkout (Compose) | `docker pause fincore-kafka-1` mid-checkout, then unpause | UI never claims success unless the session is truly `SUCCEEDED`; session reaches a terminal state after resume |

## 7. Frontend & CI checks

| # | Test | Steps | Expected |
|---|------|-------|----------|
| 7.1 | Bundle budgets | `cd storefront-web && npm run build && npm run check:bundle` | Gzip static-import budgets: ≤145 KB shopper / ≤241 KB admin (initially ~131.8 / ~218.7); shared JS counted once per entry; lazy JS/CSS excluded |
| 7.2 | Shopper/admin boundary | `npm test` + CI source check | Shopper entry contains no admin chunk or dev-harness code, including shared chunks; budget-checker regression tests pass |
| 7.3 | Lighthouse | `npm run lighthouse` with Node ≥22.19 and Chrome (production preview at 127.0.0.1:4173, 3 runs) | All assertions pass; reports stay local under `.lighthouseci/`; do not lower thresholds to hide regressions |
| 7.4 | Cost-safe CI | Trigger CI on this repo | Image/Lighthouse/budget jobs run only when `repository.private == false` on standard Ubuntu runners; no pushes, remote caches, or service uploads; private repos skip them |
| 7.5 | Playwright suite | `npx playwright test` against the full local stack | Checkout + settlement + security specs pass; saved sessions cover finance, analyst and viewer; anonymous contexts pass an empty `storageState` explicitly |

## 8. Deferred deployment verification (do not claim as passed)

These remain open on this workstation — see AGENTS.md "Deployment
verification — deferred (2026-11-25)":

- Public Docker image pulls fail certificate validation → Jaeger trace
  verification, full Compose apps-profile acceptance, and kind
  NetworkPolicy testing are blocked until registry access works.
- Buildx needs Docker plugin discovery configured before `docker buildx`
  is usable.
- `infra/k8s/secrets.env` must be populated locally before applying manifests.
- Resume on a personal PC with standard Docker; keep TLS verification
  enabled and back up Keycloak before recreating containers. Never add
  company CA/proxy settings or disable TLS checks in this repo.
