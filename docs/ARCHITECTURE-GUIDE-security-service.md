# FinCore Security Integration — Phase 6 Architecture Guide

Implementation reference for the `security-service` branch, reviewed on
2026-11-24. This guide explains the code, the request flows, the configuration,
the tests, and the boundaries of what was actually implemented.

## 1. Scope and revision history

The implementation is the diff from `4e3c190` (development after settlement)
to `765b6e0` (security-service tip): 66 changed files, 1,576 insertions and
162 deletions. The two implementation commits are:

- `3d48f9f`: added security layer for the app.
- `765b6e0`: changed and added the OIDC callback to all the files.

Merge `13e516a` brought this work into development. The documentation was
written on `observability-metrics` at that merge, without switching branches.

Despite the branch name, there is **no new Spring Boot security-service
module**. Keycloak is the identity provider; the enforcement code lives in
checkout-bff. The branch also includes the first distributed-tracing plumbing.
It is not a complete observability/cloud rollout or a production security
sign-off.

### Before and after

| Concern | Before | After |
|---|---|---|
| Admin authentication | Shared `X-Admin-Token` | OIDC browser login or validated bearer JWT |
| Browser credential | Shared token in localStorage | HttpOnly BFF session cookie |
| Authorization | Anyone with the shared token could use admin operations | Explicit viewer, risk analyst, and finance operations roles |
| Admin mutations | Shared-header authentication | Role check plus CSRF for cookie-authenticated calls |
| Refund actor | Constant `local-admin` | Authenticated stable subject |
| Cross-cutting audit | No BFF durable intent/outcome journal | PostgreSQL `checkout_bff.audit_events` |
| Redirect origin | Not applicable to shared-token login | Explicit configured public origin |
| Browser policy | No branch-added CSP | BFF and Vite CSP headers |
| Local exposure | Compose published on all interfaces | Published ports bound to loopback in Compose source |
| Tracing | No branch-added browser/outbox propagation | W3C traceparent through HTTP and the payment outbox |

Older architecture guides describe the old token contract. For current admin
authentication, this guide supersedes their `X-Admin-Token` and `local-admin`
examples; their payment/settlement business rules still apply.

## 2. Architecture and trust boundaries

```text
Admin browser, public origin http://127.0.0.1:5173
  | /admin -> separate admin HTML/bundle (existing boundary)
  | /oauth2/authorization/keycloak
  v
Vite dev/preview proxy -> checkout-bff :8089
  |                         |
  |                         +-> Keycloak token/JWKS/userinfo backchannel
  | browser redirect
  v
Keycloak :8180, realm fincore
  | authorization code + state
  v
Public /login/oauth2/code/keycloak -> BFF
  | BFF exchanges code using client secret + PKCE verifier
  | browser gets FINCORE_SESSION, not a JS-managed bearer token
  v
GET /v1/admin/me -> mapped roles -> admin UI
POST /v1/admin/... -> CSRF + RBAC + audit -> internal core client

Machine client -> Keycloak client credentials -> bearer JWT -> BFF admin API
BFF -> PostgreSQL checkout_bff.audit_events
BFF -> payment / risk / settlement / ledger / metrics internal services
```

The browser still never calls a core service. Keycloak owns users and issued
tokens. Spring Security owns BFF authentication and authorization. UI role
checks are usability controls, not the security boundary.

This branch does not add bearer validation, mTLS, or actor-header verification
to every core service. Their internal endpoints rely on network isolation.
Loopback binding is a local boundary, not service-to-service cryptographic
identity.

## 3. Keycloak realm and clients

Source: `infra/keycloak/fincore-realm.json`.

The imported `fincore` realm is enabled and uses `sslRequired=external`.
The Compose instance runs Keycloak in development mode; this is local demo
infrastructure, not a hardened identity-provider deployment.

### Roles

| Realm role | Composite membership | BFF authority |
|---|---|---|
| `fincore-viewer` | None | `ROLE_VIEWER` |
| `fincore-risk-analyst` | Includes `fincore-viewer` | `ROLE_RISK_ANALYST` plus viewer via token claims |
| `fincore-finance-ops` | Includes `fincore-viewer` | `ROLE_FINANCE_OPS` plus viewer via token claims |

The hierarchy is implemented by Keycloak composites, **not** a Spring role
hierarchy. A token containing only the finance role does not gain viewer access
through Java code. Keycloak must emit the inherited viewer role too.

### Browser client: fincore-bff

- Confidential OpenID Connect client; authorization-code flow enabled.
- Direct password grants, implicit flow, and service accounts disabled.
- PKCE challenge method required: `S256`.
- Redirect allowlist contains the public Vite callbacks on 127.0.0.1 and
  localhost port 5173, and the localhost port 8089 callback.
- Post-logout allowlist contains the corresponding `/admin` destinations.
- Realm-role mapper emits a multivalued top-level `roles` claim into ID and
  access tokens, not userinfo.
- Audience mapper adds `fincore-bff` to access tokens, not ID tokens.

These mapper choices match the code: browser authority mapping reads the ID
token; resource-server authority mapping reads the access token.

### Machine client: fincore-loadtest

A separate confidential client supports service accounts, with browser and
password flows disabled. Its service account has the viewer realm role. Its
access tokens carry `roles` and the `fincore-bff` audience. It is read-only
under the seeded configuration, not a machine finance administrator.

### Demo users

| User | Assigned realm role | Expected capability |
|---|---|---|
| `charan` | Viewer | Read admin screens and APIs |
| `analyst` | Risk analyst | Read plus resolve risk reviews |
| `admin` | Finance operations | Read plus settlement/refund mutations |
| `nobody` | No FinCore role | Authenticate with Keycloak but get admin 403 |

The `admin` realm user is **not a FinCore superuser** and cannot resolve risk
reviews. Keycloak's bootstrap administration account is a separate concept.
Local-only demo credentials are seeded in the realm file; do not reuse them
outside development or put real deployment credentials into that file.

## 4. Browser login, callbacks, sessions, and logout

### OidcClientConfig.java

`checkout-bff/.../security/OidcClientConfig.java` builds an
`InMemoryClientRegistrationRepository` with registration ID `keycloak`, client
ID/secret from properties, authorization-code grant, and `openid profile`
scopes.

Endpoints are explicit rather than discovered at BFF startup:

| Endpoint | Base |
|---|---|
| Authorization | browser base + `/protocol/openid-connect/auth` |
| Issuer | browser base |
| Token | backchannel base + `/protocol/openid-connect/token` |
| JWKS | backchannel base + `/protocol/openid-connect/certs` |
| Userinfo | backchannel base + `/protocol/openid-connect/userinfo` |
| End session | browser base + `/protocol/openid-connect/logout` |

The BFF can boot and anonymous shoppers can check out without fetching IdP
discovery metadata. This does not make new admin login work during an IdP
outage; token exchange and uncached key retrieval still need Keycloak.

Browser and backchannel bases are separate because a container may reach the
IdP by an internal hostname while the browser and `iss` claim use a public
hostname. Defaults are suitable for host-run services. Containerizing the BFF
requires overriding the backchannel address rather than using its own
localhost.

The callback is built from `fincore.oidc.public-base`:

```text
{public-base}/login/oauth2/code/{registrationId}
```

It is not derived from the incoming `Host` header. The same public base controls
successful-login and post-logout destinations. Reverse-proxy upstream hosts
therefore cannot accidentally become browser callback destinations.

### SecurityConfig.java: browser flow

1. AdminGate requests `/v1/admin/me`.
2. A 401 starts browser navigation to `/oauth2/authorization/keycloak`.
3. `DefaultOAuth2AuthorizationRequestResolver` plus `withPkce()` adds PKCE.
4. Keycloak authenticates the user and redirects to the configured callback.
5. Spring handles the code exchange and OIDC login; `FincoreRoles` maps roles.
6. Login always redirects to `{public-base}/admin`.
7. The UI consumes its saved admin return path, if valid.

Spring manages protocol state and the authenticated session; the SPA does not
exchange codes or retain access tokens in localStorage.

### Session cookie

| Setting | Value |
|---|---|
| Cookie name | `FINCORE_SESSION` |
| HttpOnly | true |
| SameSite | lax |
| Secure | true normally; false in local profile |
| Session timeout | 30 minutes |

The timeout is the configured servlet session timeout, not a promise of a
30-minute absolute token lifetime. No shared Spring Session store is added by
this branch, so a multi-instance BFF deployment needs an explicit session
strategy.

### Logout

The frontend posts `/logout` with CSRF. Spring clears its local authenticated
session and `OidcClientInitiatedLogoutSuccessHandler` constructs the Keycloak
end-session destination, returning to `{public-base}/admin` afterward.

Because this begins with fetch, `ApiSecurityErrors.logoutRedirectAsJson`
returns HTTP 200 with `{ "redirectUrl": "..." }` instead of sending fetch
through a cross-origin 302. The frontend then performs top-level navigation
to that URL. Revisiting `/admin` while logged out triggers login again.

## 5. Bearer JWT validation and role mapping

The same BFF filter chain enables `oauth2ResourceServer().jwt(...)` for machine
calls. Properties configure an issuer URI, an explicit JWKS URI, and required
audience `fincore-bff`. Framework JWT validation checks the signature, issuer,
audience and token time validity.

`FincoreRoles.java` uses an exact allowlist for both login mechanisms:

```text
fincore-viewer       -> VIEWER
fincore-risk-analyst -> RISK_ANALYST
fincore-finance-ops  -> FINANCE_OPS
```

Authorities get the Spring `ROLE_` prefix. Missing and unknown roles grant
nothing; an arbitrary `admin` or `superuser` claim is not accepted. OIDC mapping
reads `OidcUserAuthority.getIdToken().roles`; JWT mapping reads `jwt.roles`.
JWT authentication is named `token:{sub}`.

A valid JWT establishes identity, not unrestricted access. It must also carry
the role required by the endpoint. Browser session calls need CSRF for unsafe
methods; bearer requests receive the resource server's CSRF exemption.

## 6. Exact authorization policy

`SecurityConfig.java` orders specific mutations before the generic admin
matcher:

| Method | Route | Required role |
|---|---|---|
| POST | `/v1/admin/risk/*/resolve` | RISK_ANALYST |
| POST | `/v1/admin/settlement/batches` | FINANCE_OPS |
| POST | `/v1/admin/settlement/batches/*/payout` | FINANCE_OPS |
| POST | `/v1/admin/settlement/batches/*/reconciliation` | FINANCE_OPS |
| POST | `/v1/admin/settlement/refunds` | FINANCE_OPS |
| GET | `/v1/admin/**` | VIEWER |
| Any remaining method | `/v1/admin/**` | Denied |
| Other requests | Outside admin prefix | Permitted by this authorization rule |

A new admin mutation stays denied until it is explicitly assigned a role.
Finance and risk privileges do not imply each other. Even a finance principal
cannot call a newly invented settlement POST.

The final `permitAll` is an authorization decision, not a blanket CSRF bypass.
All future privileged public APIs must stay under the protected admin prefix
or receive an equally explicit security rule.

`AdminAuthInterceptor.java` was deleted. `AdminWebConfig.java` no longer
registers token authentication; it still registers request metrics for
`/v1/**`. Supplying the old `X-Admin-Token` no longer authenticates a request.

## 7. CSRF and API errors

Spring's SPA CSRF configuration is enabled. The admin client reads the
`XSRF-TOKEN` cookie and sends it as `X-XSRF-TOKEN`. This readable CSRF cookie is
separate from the HttpOnly authentication cookie.

`/v1/checkout/**` is explicitly ignored by CSRF because checkout does not rely
on ambient admin credentials. The branch does not disable CSRF globally.

`ApiSecurityErrors.java` renders application security errors as JSON:

| Status | Code | Meaning |
|---|---|---|
| 401 | UNAUTHORIZED | Admin authentication required |
| 403 | FORBIDDEN | Authenticated role cannot perform the action |
| 403 | CSRF_TOKEN_INVALID | Missing/stale CSRF; reload the page |
| 503 | AUDIT_UNAVAILABLE | Audit intent storage unavailable; mutation not executed |

The first three have `type: about:blank`, `code`, and `message`. The audit
filter's 503 has `code` and `message` only. Do not assume every JWT decoder or
protocol failure uses exactly the same application JSON envelope; resource
server filters also have their own error handling.

Filter order matters: an anonymous POST without CSRF can return 403 before
request authorization produces 401. Authentication-only POST tests therefore
supply a valid CSRF token. A 403 is not automatically a role problem.

## 8. Actor identity and refund attribution

`Actor.java` exposes `current()` and `from(Authentication)` and builds:

| Principal | Stable subject | Display name |
|---|---|---|
| OIDC user | `user:{cleaned sub}` | Cleaned preferred_username |
| JWT | `token:{cleaned sub}` | Cleaned azp |

Anonymous or unauthenticated contexts return an empty Optional. Unsupported
principal types fail explicitly. Roles come from `ROLE_` authorities, have
the prefix removed, and are sorted.

Cleaning replaces characters outside `[A-Za-z0-9._@:-]` with `_`, substitutes
`unknown` for missing/blank fields, and truncates each cleaned value to 120
characters. Subjects are stable identifiers; display names are not audit keys.

The class declares `X-Fincore-Actor-Subject`, `X-Fincore-Actor-Name`, and
`X-Fincore-Actor-Roles` constants. Their existence does **not** mean this branch
implements a trusted actor-header transport to all downstream services.

The concrete downstream attribution change is `SettlementClient.refund()`:
it sets the internal refund payload's `actor` from
`Actor.current().orElseThrow().subject()`, replacing `local-admin`. The public
`RefundRequest` does not give the caller authority to choose this identity.
Settlement's existing refund audit now records the authenticated subject.

## 9. Durable admin audit

### Storage and migration

The BFF now depends on JDBC, Flyway, PostgreSQL runtime support, and H2 for
tests. It owns its own `checkout_bff` schema and Flyway history in the shared
local database; it does not reuse a core service's migration sequence.

Migration: `checkout-bff/src/main/resources/db/migration/V1__create_audit_events.sql`.

| Column | Type | Purpose |
|---|---|---|
| id | UUID primary key | Unique audit row |
| request_id | UUID, not null | Correlates attempt and outcome |
| occurred_at | Timestamp with time zone, default current timestamp | DB-recorded time |
| actor_subject | VARCHAR(160), not null | Stable sanitized subject |
| actor_roles | VARCHAR(160), not null | Comma-separated mapped roles |
| action | VARCHAR(80), not null | Allowlisted action label |
| resource_id | Nullable UUID | First UUID-shaped path component |
| outcome | VARCHAR(20), not null | ATTEMPT, SUCCESS, or REJECTED |
| http_status | Integer, not null | Zero for intent; response status for outcome |

Indexes cover request ID and occurrence time. `AdminAuditStore.append()` uses
parameterized `JdbcClient` INSERTs and a fresh row UUID. Application code only
appends; there is no DB trigger or separate append-only database privilege
model added here.

### AdminAuditFilter.java

The filter is manually inserted before `CsrfFilter` and applies to request URIs
starting `/v1/admin/`. It generates its own request UUID, not a client-provided
correlation value.

1. Classify any method other than GET/HEAD/OPTIONS as a mutation.
2. Extract a UUID resource from the URL if present; no body parsing.
3. Map the request to a bounded action label.
4. For a mutation, INSERT `ATTEMPT`, status 0, before the rest of the chain.
5. If that INSERT throws `DataAccessException`, return 503 and do not execute
   the remaining chain or upstream action.
6. Execute CSRF, authorization, controller, and upstream work.
7. In finally, append an outcome for every mutation and for reads returning
   status >= 400. A normally returned status below 400 maps to SUCCESS;
   otherwise REJECTED. An escaping exception is represented as status 500.
8. If outcome storage fails, log `admin_audit_outcome_unavailable` with request
   ID and status. Do not turn an already-executed action into a retryable 503.

Action labels are `RISK_APPROVE`, `RISK_REJECT`, `RISK_RESOLVE_INVALID`,
`REFUND`, `SETTLEMENT_BATCH`, `SETTLEMENT_PAYOUT`, `RECONCILIATION`, and fallback
`ADMIN_REQUEST`. Risk classification reads the `action` request parameter only
to select one of those fixed labels; it does not store the query string.

Important limits:

- Successful reads are not persisted by this filter.
- Missing identity is represented as `anonymous`; early filter position means
  actor availability depends on authentication already present at that point.
  In particular, do not claim the pre-CSRF attempt always contains a bearer
  identity before bearer authentication has executed.
- Refund payment IDs are in the body, so this generic filter's `resource_id`
  can be null; the separate settlement refund audit has business detail.
- This is an HTTP intent/outcome journal, not an atomic distributed transaction
  with the financial mutation. A crash after intent or an outcome write failure
  can leave only ATTEMPT. HTTP failure does not prove upstream rollback.
- The BFF now needs its audit database at startup; checkout's lack of Keycloak
  discovery dependency does not remove that database dependency.

### Privacy and denied-access logging

Stored audit rows exclude request bodies, raw query strings, display names,
arbitrary URL paths, PAN and CVV. Resource paths are reduced to a UUID; action
names are bounded.

`AdminAccessDeniedAudit.java` listens for `AuthorizationDeniedEvent` via the
configured `SpringAuthorizationEventPublisher`. For admin paths it logs a
warning to `fincore.audit` with actor, method, and constant path
`/v1/admin/**`. It does not log the concrete URL. This listener covers
published authorization denials, not every possible authentication failure.

## 10. Frontend implementation

### adminClient.ts

The old localStorage token getters/setters and `X-Admin-Token` header are gone.
The shared admin fetch helper sends JSON content type, CSRF header, and a fresh
trace header. Same-origin browser fetch carries the session cookie normally.

- 401 dispatches `fincore-admin-session-expired` and throws AdminAuthError.
- Non-CSRF 403 throws AdminForbiddenError.
- CSRF 403 preserves the backend reload guidance instead of mislabeling it as
  insufficient permissions.
- Other errors use message/detail or a status fallback.
- `fetchMe()` reads the new `/v1/admin/me` contract.
- `login()` stores pathname + search under `fincore-admin-return` in
  sessionStorage, then navigates to the BFF login endpoint.
- `takeReturnPath()` consumes the value once and accepts only `/admin`, its
  query form, or paths beneath `/admin/`; external and lookalike paths fail.
- `logout()` posts `/logout`, then navigates to the returned redirect URL.

### AdminGate.tsx and adminUser.ts

AdminGate's states are loading, ready, forbidden, expired, and error. Initial
401 triggers login. A valid session installs AdminUserContext around children.
A forbidden account gets an explanatory message and sign-out button instead
of a redirect loop. A later session-expired event clears React Query's cache,
unmounts protected content, and asks the user to sign in again. Generic API
unavailability is displayed as an error.

A saved return path is restored using `window.history.replaceState` after the
successful session check. It is not an arbitrary server-side redirect.

`useAdminUser()` requires the provider; `hasRole()` checks membership in the
returned role array. The generated `AdminMe` schema supplies the session type.
`schema.d.ts` adds `/v1/admin/me`, its operation, and the name/roles schema.
This addition does not mean all older admin interfaces were regenerated into
new types; existing handwritten interfaces remain unchanged by this branch.

### Component changes

| File under src/admin | Change |
|---|---|
| components/AdminLayout.tsx | Show operator name/roles, sign-out progress and errors |
| pages/OrderDetailPage.tsx | Render refund controls only for FINANCE_OPS |
| pages/ReviewQueuePage.tsx | Disable approve/reject unless RISK_ANALYST |
| pages/SettlementPage.tsx | Disable create batch unless FINANCE_OPS |
| pages/SettlementDetailPage.tsx | Disable report import and payout/recovery unless FINANCE_OPS |

Read-only users still navigate the admin screens. Disabled/hidden controls do
not replace backend enforcement. The pre-existing separate admin Vite entry
and shopper bundle checks remain; this branch does not merge the bundles.

## 11. CSP, proxy routing, and local network exposure

### Content Security Policy

The BFF sets:

```text
default-src 'self'; script-src 'self'; style-src 'self';
img-src 'self' data:; connect-src 'self'; object-src 'none';
base-uri 'none'; frame-ancestors 'none'; form-action 'self'
```

Vite serves HTML separately, so `vite.config.ts` sets its own policy rather
than relying on an API response's header to protect an HTML document.
Development generates an 18-byte random base64 nonce at config evaluation,
passes it through `html.cspNonce`, and permits that nonce for scripts/styles.
The development connection policy also permits localhost/127.0.0.1 port 5173
WebSockets for HMR. The nonce is generated per config/server evaluation, not
per HTTP response.

Preview uses strict self-only script/style policy without the development
nonce allowances. Neither policy adds `unsafe-inline`. A real static hosting
server must provide equivalent headers itself; `vite build` does not configure
a remote web server.

### Proxy

Both dev and preview proxy `/v1`, `/oauth2`, `/login/oauth2`, and `/logout` to
BFF port 8089. Proxying only `/v1` would leave login, callback, or logout at the
wrong server. Public origin configuration must match how the browser enters
these routes and Keycloak's allowlists. Vite's `/admin` HTML fallback remains
separate from the shopper fallback.

### Local binding

The BFF, payment, ledger, risk, notification, and metrics service configurations
now explicitly bind to `127.0.0.1`; settlement was already loopback-bound.
Compose changes PostgreSQL 5432, Redis 6379, Kafka 9092, Kafka UI 8088, and
Keycloak 8180 published ports to `127.0.0.1:hostPort:containerPort`.

These are source configuration changes. An already-running container retains
its previous published bindings until recreated. This review did not recreate
containers. Do not blindly recreate Keycloak: it has no persistent data volume
in this Compose configuration, and its database is container-local.

## 12. Distributed tracing included in this branch

### Browser entry point

`storefront-web/src/lib/tracing.ts` uses `crypto.getRandomValues` to generate
16-byte trace IDs and 8-byte parent IDs and emits:

```text
traceparent: 00-{32 hex trace ID}-{16 hex parent ID}-01
```

Both shopper `src/api/client.ts` and adminClient attach it to their shared
fetch calls. Each call receives a new trace; this is not a single trace across
an entire browser session, and no browser OpenTelemetry SDK/exporter is added.

### Instrumented HTTP clients

BFF LedgerAdminClient, MetricsClient, PaymentClient, RiskAdminClient, and
SettlementClient now accept Boot's injected `RestClient.Builder`, rather than
calling the static builder themselves. Payment-service RiskClient does the
same. This preserves Boot's observation customizers and trace propagation.
The risk clients retain their existing one-second connect and two-second
read timeouts.

`spring-boot-starter-restclient` is added to the BFF and payment-service because
Boot 4 needs that starter for builder auto-configuration. Root `build.gradle`
adds `spring-boot-starter-opentelemetry` to checkout-bff, payment-service and
ledger-service only.

### Crossing the scheduled payment outbox boundary

Without persistence, the scheduler would lose the originating HTTP context:

```text
Browser -> BFF -> Payment transaction -> outbox row
                                         |
                              later scheduled publisher
                                         v
                              observed Kafka send -> Ledger listener
```

- Payment migration `V6__persist_outbox_trace_context.sql` adds nullable
  `outbox_events.traceparent VARCHAR(55)`.
- `OutboxEvent` adds that field and a getter. `@PrePersist` injects the current
  OpenTelemetry W3C context and retains only `traceparent`.
- `OutboxPublisher` extracts the stored value from a root context and makes
  it current inside a try-with-resources scope around each event publication.
- Kafka observation can therefore create its producer context under the
  original trace even though publication runs later on a scheduler thread.
- Scope closure prevents the previous event's context leaking into the next.
- Null historical context remains supported; no financial event payload or
  payment schema version changes are required for this DB-only metadata.

Only traceparent is persisted; baggage and tracestate are not. This branch
does not add equivalent persistence to settlement's outbox.

BFF enables Kafka template/listener observation; payment enables template
observation; ledger enables listener observation. Those three services use W3C
propagation and opt-in OTLP export flags. No collector, Prometheus/Grafana
stack, dashboard, or cloud tracing backend is provisioned here.

## 13. Configuration reference

### BFF settings

| Property / environment input | Default / behavior |
|---|---|
| `spring.profiles.default` | local |
| `server.address`, `server.port` | 127.0.0.1, 8089 |
| `fincore.oidc.client-id` | fincore-bff |
| `FINCORE_OIDC_CLIENT_SECRET` | Required outside local; local profile supplies demo fallback |
| `FINCORE_PUBLIC_BASE_URL` | Required outside local; local default http://127.0.0.1:5173 |
| `fincore.oidc.browser-base` | http://localhost:8180/realms/fincore |
| `fincore.oidc.backchannel-base` | Browser base unless overridden |
| `spring.security.oauth2.resourceserver.jwt.audiences` | fincore-bff |
| `FINCORE_DB_URL` | jdbc:postgresql://localhost:5432/fincore |
| `FINCORE_DB_USERNAME`, `FINCORE_DB_PASSWORD` | Local fincore defaults |
| `spring.flyway.schemas`, `spring.flyway.default-schema` | checkout_bff |
| `FINCORE_TRACING_EXPORT_ENABLED` | false |
| `FINCORE_METRICS_EXPORT_ENABLED` | false |

Export flags enable the configured OTLP exporters; endpoint, credentials,
sampling policy and collector deployment remain separate operational choices.
The two flags also appear in payment and ledger properties.

### Deployment checks

`SecurityDeploymentChecks` is active only for `!local & !test`. Construction
fails unless public base and browser issuer use HTTPS with a host and no
userinfo/query/fragment, the session cookie is secure, and the client secret
is nonblank and does not begin `dev-`.

These are guardrails, not full deployment validation: they do not enforce
backchannel TLS, secret entropy, realm persistence, network policy, or correct
reverse-proxy routing. Since the default profile is local, an actual deployment
must explicitly choose a non-local profile; leaving local active intentionally
bypasses these checks and disables secure session cookies.

### Compose Keycloak

Keycloak image is `quay.io/keycloak/keycloak:26.1`, started with
`start-dev --import-realm`. The import directory is read-only. Hostname is
`http://localhost:8180`; dynamic backchannel hostname support is enabled.
`JAVA_OPTS_APPEND` uses `FINCORE_JVM_EXTRA`, default `-XX:UseSVE=0`, to avoid
the documented Apple Silicon/Colima SVE JVM crash. Reassess this option for
other host architectures rather than treating it as an identity requirement.

## 14. Local operation and troubleshooting

Prerequisites remain Java 21, system Gradle, Node/npm and Colima/Docker. Start
the existing infrastructure plus Keycloak, then the existing application
services; there is no additional Java security-service to start.

```bash
docker compose up -d
gradle build
```

On this workstation `docker-compose` is available if the Compose plugin is
missing. Build executable JARs before starting services. Do not overwrite a
running service's bootJar: lazy nested-JAR class loading can fail after the
archive is rebuilt. Stop the affected service, build, then restart it.

Frontend, from `storefront-web/`:

```bash
npm ci
npm run dev
```

Use `http://127.0.0.1:5173/admin` consistently with the default public-base
configuration. Mixed localhost and 127.0.0.1 browsing can produce mismatched
cookies or unexpected return origins. If intentionally changing the public
origin, update the BFF public base, CORS configuration, and Keycloak allowlists
together.

| Symptom | Check |
|---|---|
| Callback hits upstream hostname or wrong port | FINCORE_PUBLIC_BASE_URL and proxy callback routing |
| Keycloak invalid redirect URI | Exact callback in live client's allowlist; file edits alone may not apply |
| Finance user cannot approve review | Expected separation; use analyst role |
| Login succeeds but admin says no role | Top-level ID-token roles mapper and composite viewer membership |
| POST gives CSRF_TOKEN_INVALID | Same browser session's CSRF cookie/header; reload after login |
| Old token scripts return 401 | Shared admin token was removed; use session/CSRF or valid bearer JWT |
| Admin mutation gives AUDIT_UNAVAILABLE | BFF PostgreSQL connectivity/schema/migration; do not bypass auditing |
| API calls work but login/logout routes fail | All four Vite proxy prefixes must be present |
| No spans arrive at collector | Export is disabled by default; check exporter and collector configuration |
| Startup fails to find RestClient.Builder | Boot 4 restclient starter and injected builder wiring |
| Compose source is loopback but live port is public | Existing container has not been recreated |

**Existing Keycloak realms are not updated by startup import.** Reconcile the
live client's redirect URIs, post-logout URIs, PKCE and protocol mappers
explicitly. Do not delete the realm or volume to force an import: that loses
identity state. Container recreation was deferred during the security session.

## 15. Tests and what they establish

### JVM

| Test | Coverage |
|---|---|
| FincoreRolesTest | Exact allowlist; unknown/missing OIDC roles grant nothing |
| AdminControllerIT | Protected reads/mutations; viewer access; RBAC denial matrix; CSRF rejection before upstream; JWT viewer read; existing validation/sanitized upstream errors |
| AdminRiskIT | Authenticated analyst review flow and risk-detail outage behavior under the new security model |
| AdminSecurityIT | Durable mutation attempt/outcome and denied action; fail-closed unknown mutation; CSP; PKCE and callback unaffected by untrusted Host |
| AdminAuditFilterTest | Audit intent failure returns 503 without executing chain |
| JwtSecurityIT | Locally served JWKS and genuinely RSA-signed JWTs; accepted viewer, denied unknown role, rejected issuer/audience/expiry/signature |
| RefundActorTest | Real test HTTP receiver sees authenticated user subject, not local-admin |
| SecurityDeploymentChecksTest | Reject insecure public origin, demo secret, insecure cookie; accept configured HTTPS settings |
| payment OutboxTraceTest | Capture W3C context, restore during mocked Kafka send, close scope, and nullable legacy context |

JWT tests do not merely mock a successful decoder: they generate RSA keys and
serve a public JWKS from an ephemeral loopback HTTP server. Other MockMvc role
tests deliberately supply authorities to isolate route authorization.

BFF tests use H2 in PostgreSQL mode and the test profile, their own schema,
test OIDC endpoints and TestKafkaConfig. They do not require a running Keycloak
login page. H2 coverage is not proof of every PostgreSQL deployment behavior.
The legacy-context outbox test asserts null trace capture without a current
span; it is not a live broker verification for that case.

### Frontend unit tests

- `admin/api/adminClient.test.ts`: 401 session event, CSRF versus role errors,
  safe return-path allowlist and single consumption.
- `admin/components/AdminGate.test.tsx`: session expiration clears the admin
  data cache and protected content.
- `admin/pages/OrderDetailPage.test.tsx`: viewer cannot refund, existing
  confirmation/idempotent retry behavior retained with role context.
- `lib/tracing.test.ts`: correctly shaped, fresh, nonzero trace/parent IDs.

### Playwright

`e2e/auth.setup.ts` logs in through the real Keycloak UI for finance, analyst,
and viewer and saves separate states under `e2e/.auth/`. These contain live
cookies and are ignored by git. Override seeded users via
`FINCORE_E2E_{FINANCE,ANALYST,VIEWER}_{USER,PASSWORD}`.

The setup project is a dependency of the e2e project; finance is the default
saved state, with analyst/viewer overrides where needed.

- `security.spec.ts`: role-specific buttons and direct API denials, CSRF
  rejection, CSP without unsafe-inline, and independent-session logout.
- `checkout.spec.ts`: analyst review uses analyst credentials; anonymous probes
  explicitly use empty storageState; checkout verifies the outgoing browser
  trace ID matches payment.captured's persisted outbox traceparent.
- `settlement.spec.ts`: session + CSRF replaces the shared token and refund
  audit checks authenticated `user:` subjects, not the former stub actor.

An APIRequestContext can inherit project authentication. To test anonymous
behavior use explicit `{ cookies: [], origins: [] }`, not just a new context
with default options.

Run from the repository root:

```bash
gradle :checkout-bff:test
gradle :payment-service:test --tests com.fincore.payment.domain.OutboxTraceTest
```

Run from `storefront-web/`:

```bash
npm run typecheck
npm run lint
npm test
npm run build
npm run test:e2e
```

Live E2E requires Keycloak, current backend services, database, Redis and Kafka;
settlement scenarios require settlement-service too. Existing risk TTL waits,
single-worker execution, and append-only test-history rules still apply. Do
not run competing manual checkouts during the suite or clear counters to speed
it up. The persisted-trace E2E assertion proves browser-to-outbox correlation,
not complete collector-side span-tree correctness.

This documentation task reviewed source and test assertions; it did not rerun
the application test suite or perform live deployment acceptance. Commands above
are the reproducible verification procedure, not a claim of new passing runs.

## 16. Complete branch change map

Paths below are relative to the repository root. This groups every changed
file in the branch diff, including supporting changes outside the security
package.

### Build, infrastructure, and service configuration

- `.gitignore`: excludes saved Playwright identity states.
- `build.gradle`: OpenTelemetry starter for BFF/payment/ledger.
- `checkout-bff/build.gradle`: JDBC/Flyway/Postgres/H2, OAuth2 client/resource
  server/test support, Boot restclient starter.
- `payment-service/build.gradle`: Boot restclient starter.
- `docker-compose.yml`: loopback published ports and local Keycloak service.
- `infra/keycloak/fincore-realm.json`: realm, roles, clients, mappers and users.
- `checkout-bff/src/main/resources/application.properties`: DB/schema,
  OIDC/JWT/session properties, loopback binding, tracing/export settings.
- `checkout-bff/src/main/resources/application-local.properties`: local secret,
  public-base fallbacks and non-secure HTTP cookie override.
- `checkout-bff/src/test/resources/application.properties`: isolated test
  datasource/schema/profile and OIDC/JWT test properties.
- `ledger-service/src/main/resources/application.properties`: loopback, Kafka
  listener observation, W3C and opt-in export.
- `payment-service/src/main/resources/application.properties`: loopback, Kafka
  producer observation, W3C and opt-in export.
- `metrics-projection/src/main/resources/application.properties`,
  `notification-service/src/main/resources/application.properties`,
  `risk-service/src/main/resources/application.properties`: loopback binding.

### BFF Java and SQL

Under `checkout-bff/src/main/java/com/fincore/checkout/`:

- `api/admin/AdminAuthInterceptor.java`: removed shared-secret interceptor.
- `api/admin/AdminWebConfig.java`: remove old auth wiring; retain metrics.
- `client/LedgerAdminClient.java`, `client/MetricsClient.java`,
  `client/PaymentClient.java`, `client/RiskAdminClient.java`,
  `client/SettlementClient.java`: injected observed builder; settlement also
  switches refund attribution to Actor.
- `security/Actor.java`: sanitized user/token identity and mapped roles.
- `security/AdminAccessDeniedAudit.java`: bounded denied-access warning log.
- `security/AdminAuditFilter.java`: request intent/outcome, fail-closed intent.
- `security/AdminAuditStore.java`: parameterized append-only application writes.
- `security/AdminSessionController.java`: GET admin identity contract.
- `security/ApiSecurityErrors.java`: JSON authentication/CSRF/role errors and
  JSON logout navigation target.
- `security/FincoreRoles.java`: OIDC/JWT role allowlist.
- `security/OidcClientConfig.java`: explicit endpoints and public callback.
- `security/SecurityConfig.java`: PKCE, CSP, RBAC, OIDC, JWT, logout and CSRF.
- `security/SecurityDeploymentChecks.java`: non-local startup guardrails.

SQL: `checkout-bff/src/main/resources/db/migration/V1__create_audit_events.sql`.

### Payment Java and SQL

Under `payment-service/src/main/`:

- `java/com/fincore/payment/client/RiskClient.java`: injected observed builder.
- `java/com/fincore/payment/domain/OutboxEvent.java`: persisted trace context.
- `java/com/fincore/payment/outbox/OutboxPublisher.java`: scoped restoration.
- `resources/db/migration/V6__persist_outbox_trace_context.sql`: nullable column.

### Frontend production files

Under `storefront-web/`:

- `vite.config.ts`: development nonce, dev/preview CSP, auth route proxies.
- `src/admin/api/adminClient.ts`: session, CSRF, trace, login/logout and errors.
- `src/admin/auth/adminUser.ts`: context, hook and role membership helper.
- `src/admin/components/AdminGate.tsx`: authenticated gate state machine.
- `src/admin/components/AdminLayout.tsx`: identity and logout controls.
- `src/admin/pages/OrderDetailPage.tsx`, `ReviewQueuePage.tsx`,
  `SettlementDetailPage.tsx`, `SettlementPage.tsx`: role-sensitive mutations.
- `src/api/client.ts`: shopper request trace header.
- `src/api/schema.d.ts`: generated admin identity API addition.
- `src/lib/tracing.ts`: cryptographic W3C header generator.

### Test files

Under `checkout-bff/src/test/java/com/fincore/checkout/`:

- `api/AdminRiskIT.java` and `api/admin/AdminControllerIT.java`.
- `security/AdminAuditFilterTest.java`, `AdminSecurityIT.java`,
  `FincoreRolesTest.java`, `JwtSecurityIT.java`, `RefundActorTest.java`,
  `SecurityDeploymentChecksTest.java` (all in that security package).

Also:

- `payment-service/src/test/java/com/fincore/payment/domain/OutboxTraceTest.java`.
- `storefront-web/src/admin/api/adminClient.test.ts`.
- `storefront-web/src/admin/components/AdminGate.test.tsx`.
- `storefront-web/src/admin/pages/OrderDetailPage.test.tsx`.
- `storefront-web/src/lib/tracing.test.ts`.
- `storefront-web/playwright.config.ts`.
- `storefront-web/e2e/auth.setup.ts`, `checkout.spec.ts`, `security.spec.ts`,
  `settlement.spec.ts`.

## 17. Remaining boundaries and follow-up work

This implementation establishes a local working security slice, not blanket
production readiness. In particular:

1. Replace development Keycloak mode, demo identities/secrets, and
   container-local identity storage for a real deployment.
2. Explicitly select non-local BFF profiles and configure HTTPS, public origin,
   issuer, backchannel and client allowlists together.
3. Plan shared/sticky BFF sessions and availability before scaling instances.
4. Isolate internal core services; this branch does not authenticate every
   service-to-service request or trust actor headers cryptographically.
5. Audit is application-append-only, not tamper-proof/WORM storage. Define
   retention, access controls, backup and investigation procedures separately.
6. Handle unmatched ATTEMPT rows operationally; they are not safe instructions
   to replay a financial action. Business idempotency remains necessary.
7. Verify audit identity behavior for each authentication/filter ordering path,
   especially bearer mutations, before claiming complete machine attribution.
8. Deploy collector/exporter configuration and verify complete trace trees;
   propagation plumbing is not an operational observability stack.
9. Supply CSP and separate admin HTML fallback at the deployed static server;
   development/preview settings alone do not configure hosting.
10. Apply loopback/container changes with a data-preserving migration plan,
    not destructive realm re-import or blind container recreation.

The project remains test-card-only. No real PAN/CVV handling, real processor
integration, or real money movement was introduced by the security branch.
