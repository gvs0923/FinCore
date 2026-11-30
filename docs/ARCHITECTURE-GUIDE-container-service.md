# Architecture guide — `container-service` branch

> **Phase 6, slices 7–9 and 11–12.**
> Branch `container-service`, created from `development` at `0606753`
> (right after the `security-service` and `observability-metrics` PRs were
> merged). At the time of writing nothing on this branch is committed yet.
>
> Scope: PII masking, Docker images, nginx edge, Compose `apps` profile,
> Kubernetes on kind, local load/chaos tooling, frontend budgets, cost-safe CI.
>
> **Everything here runs locally for free.** The AWS/EKS/Terraform slice
> (slice 10) was dropped on purpose — nothing in this branch creates or
> calls a paid service.

---

## Table of contents

1. [Summary](#1-summary)
2. [File map — what changed](#2-file-map--what-changed)
3. [How to run it](#3-how-to-run-it)
4. [Deep dives](#4-deep-dives)
   - 4.1 [Card-number masking in logs](#41-card-number-masking-in-logs-bff--payment-service)
   - 4.2 [Pseudonymised Redis keys](#42-pseudonymised-redis-keys-risk-service)
   - 4.3 [The JVM image](#43-the-jvm-image-dockerjvmdockerfile)
   - 4.4 [`.dockerignore`](#44-dockerignore-root-and-storefront)
   - 4.5 [Kafka listeners](#45-kafka-one-listener-per-audience)
   - 4.6 [Compose `apps` profile](#46-compose-apps-profile)
   - 4.7 [Loopback-only published ports](#47-loopback-only-published-ports)
   - 4.8 [The web image and nginx edge](#48-the-web-image-and-nginx-edge)
   - 4.9 [Security headers and CSP](#49-security-headers-and-csp)
   - 4.10 [Keycloak realm change](#410-keycloak-realm-change)
   - 4.11 [kind cluster](#411-kind-cluster)
   - 4.12 [Kustomize layout, config and secrets](#412-kustomize-layout-config-and-secrets)
   - 4.13 [Workload manifests](#413-workload-manifests)
   - 4.14 [Infrastructure in the cluster](#414-infrastructure-in-the-cluster)
   - 4.15 [NetworkPolicies](#415-networkpolicies)
   - 4.16 [Load tests](#416-load-tests-k6)
   - 4.17 [Chaos runbook](#417-chaos-runbook)
   - 4.18 [Frontend budgets and Lighthouse](#418-frontend-bundle-budget-and-lighthouse)
   - 4.19 [Cost-safe CI](#419-cost-safe-ci)
5. [Request flow end to end](#5-request-flow-end-to-end)
6. [Verification status](#6-verification-status)
7. [Known gaps and next steps](#7-known-gaps-and-next-steps)
8. [Gotchas cheat-sheet](#8-gotchas-cheat-sheet)
9. [Key lessons](#9-key-lessons)

---

## 1. Summary

Before this branch FinCore ran only as seven JVM processes started by hand on
the laptop, with Postgres/Kafka/Redis/Keycloak/observability in Docker. This
branch makes the platform **packageable and deployable**:

- every JVM service builds into the **same hardened container image recipe**;
- the storefront is a static build served by an **unprivileged nginx edge**
  that also reverse-proxies the BFF and adds security headers;
- `docker-compose --profile apps up -d --build` runs **the whole system in
  containers**, exposing only `localhost:8080`;
- the same images run on a **local Kubernetes cluster (kind)** with probes,
  non-root/read-only containers and **default-deny NetworkPolicies**.

On the way it closes two data-protection gaps (**PAN masking in logs**,
**HMAC-pseudonymised IP/device keys in Redis**) and adds repeatable **load,
chaos and frontend-performance** checks, guarded so they cost nothing.

---

## 2. File map — what changed

### New files

| Area | Files |
|------|-------|
| PII — logs | `checkout-bff/src/main/java/com/fincore/checkout/logging/PanMaskingConverter.java`, `checkout-bff/src/main/resources/logback-spring.xml`, `checkout-bff/src/test/.../logging/PanMaskingConverterTest.java` (and the same three under `payment-service`) |
| PII — Redis | `risk-service/src/main/java/com/fincore/risk/engine/Pseudonymizer.java`, `risk-service/src/test/.../PseudonymizerTest.java` |
| JVM image | `docker/jvm.Dockerfile`, `.dockerignore` |
| Web image | `storefront-web/Dockerfile`, `storefront-web/.dockerignore`, `storefront-web/nginx/default.conf`, `storefront-web/nginx/security-headers.conf` |
| Kubernetes | `infra/kind-cluster.yaml`, `infra/kustomization.yaml`, `infra/k8s/{namespace,infra,ledger-service,payment-service,risk-service,metrics-projection,notification-service,settlement-service,checkout-bff,web,network-policies}.yaml`, `infra/k8s/secrets.env.example` |
| Load test | `loadtest/browser-checkout.js` |
| Perf docs | `docs/performance/README.md` |
| Frontend budgets | `storefront-web/scripts/check-bundle-budget.mjs`, `storefront-web/scripts/test-bundle-budget.mjs`, `storefront-web/lighthouserc.json` |

### Modified files

| File | Change |
|------|--------|
| `docker-compose.yml` | Loopback-only ports, Postgres healthcheck, Kafka `INTERNAL` listener, JVM option passthrough, `apps` profile with 7 JVM services + `web` |
| `infra/keycloak/fincore-realm.json` | Adds `http://localhost:8080` redirect + post-logout URIs (nginx edge) |
| `risk-service/.../RiskEngine.java`, `DeviceRegistry.java`, `application.properties` (+ tests) | Redis keys use `Pseudonymizer`; new `fincore.risk.pseudonym-key` |
| `storefront-web/e2e/checkout.spec.ts`, `settlement.spec.ts` | Compute the HMAC Redis key names to read velocity TTLs |
| `loadtest/dashboard-vs-checkout.js` | Admin polling uses a Keycloak client-credentials token instead of `X-Admin-Token` |
| `storefront-web/vite.config.ts` | `build.manifest: true` (needed by the bundle budget) |
| `storefront-web/package.json` (+ lock) | `check:bundle`, `lighthouse` scripts; `test` also runs budget-checker tests; `@lhci/cli` pinned `0.16.1` |
| `storefront-web/src/components/Footer.tsx`, `ProductCard.tsx`, `CataloguePage.test.tsx` | Accessibility fixes found by Lighthouse: footer contrast, product heading `h3 → h2` |
| `.github/workflows/ci.yml` | `images`, `web-image` jobs; bundle budget + Lighthouse steps — public repos only |
| `.gitignore` | `infra/k8s/secrets.env`, `.lighthouseci/`, docs allow-list for `docs/performance/README.md` |
| `storefront-web/test-results/.last-run.json` | Deleted (generated Playwright artifact that should not be tracked) |

---

## 3. How to run it

### 3.1 Host mode — unchanged daily workflow

```sh
docker-compose up -d     # postgres, redis, kafka, kafka-ui, keycloak, jaeger, prometheus, grafana
# start each service with Java 21 as before; storefront with `npm run dev` (127.0.0.1:5173)
```

Prometheus in this mode scrapes `host.docker.internal:<management-port>`
(app port + 10000) because the services run on the host.

| UI | URL |
|----|-----|
| Storefront (Vite) | http://127.0.0.1:5173 |
| Keycloak | http://localhost:8180 |
| Jaeger | http://localhost:16686 |
| Prometheus | http://localhost:9099 |
| Grafana | http://localhost:3000 |
| Kafka UI | http://localhost:8088 |

### 3.2 Everything in containers — Compose `apps` profile

```sh
# Apple Silicon + Colima only (gitignored .env):
echo 'FINCORE_JVM_EXTRA=-XX:UseSVE=0' > .env

docker-compose --profile apps up -d --build
open http://localhost:8080      # nginx: shopper, /admin, and proxied /v1 /oauth2 /login /logout
```

Needs Docker Buildx/BuildKit (the Dockerfile uses `RUN --mount=type=cache`).

> **Careful with Keycloak.** Realm import never updates an existing realm, and
> Keycloak's dev data lives inside its container. Recreating that container
> resets the realm; an old container keeps old client settings. Reconcile the
> `fincore-bff` client explicitly instead of blindly recreating.

### 3.3 Kubernetes on kind

```sh
kind create cluster --config infra/kind-cluster.yaml
# Install Calico (its kind quickstart) BEFORE workloads — see 4.11.

cp infra/k8s/secrets.env.example infra/k8s/secrets.env   # edit; file is gitignored
docker-compose --profile apps build                       # builds fincore/*:dev

for m in ledger-service payment-service checkout-bff metrics-projection \
         notification-service risk-service settlement-service web; do
  kind load docker-image fincore/$m:dev --name fincore
done

kubectl apply -k infra/
kubectl --context kind-fincore -n fincore get pods
open http://localhost:8080
```

> Compose `apps` and kind both bind host ports **8080** and **8180** — run one
> at a time. On affected Apple Silicon VMs apply the SVE JVM option through a
> local Kustomize overlay (JVM services, Kafka and Keycloak).

---

## 4. Deep dives

Each section follows **What → Why → How → Lesson**.

### 4.1 Card-number masking in logs (BFF + payment-service)

**What.** `PanMaskingConverter` extends Logback's `MessageConverter`. Every
log message is scanned with:

```
\b(?:\d[ -]?){12,18}\d\b
```

A match is replaced by `[PAN ****1234]` only if, after stripping separators,
it has 13–19 digits **and** passes the Luhn checksum. `logback-spring.xml`
registers the converter for `%m`, `%msg` and `%message` *before* including
Spring Boot's `base.xml`:

```xml
<conversionRule conversionWord="m"       class="com.fincore.checkout.logging.PanMaskingConverter"/>
<conversionRule conversionWord="msg"     class="com.fincore.checkout.logging.PanMaskingConverter"/>
<conversionRule conversionWord="message" class="com.fincore.checkout.logging.PanMaskingConverter"/>
<include resource="org/springframework/boot/logging/logback/base.xml"/>
```

**Why.** These are the only two services that receive a PAN (the shopper pay
request). The primary rule stays "never log a PAN"; this is the backstop for
the day someone logs a request body.

**How.** Logback lets context-level conversion rules override its built-in
converter map. Overriding the message converters means Boot's default console
and file patterns need no change and every appender is covered.

**Lesson.**
- Defence in depth, not a licence to log bodies. **Throwable messages and
  stack traces are not masked.**
- The Luhn check is what keeps false positives (13-digit millisecond
  timestamps, order numbers) low.
- The unit tests build the test PAN from parts so secret scanners don't flag
  the source.

### 4.2 Pseudonymised Redis keys (risk-service)

**What.**

```
token = hex( HMAC-SHA256(key, namespace ‖ 0x00 ‖ value) [0..16) )   // 32 hex chars
```

`Pseudonymizer.of("ip", ip)` / `of("device", deviceId)` feed:

| Before | After |
|--------|-------|
| `risk:ip:127.0.0.1` | `risk:ip:<token>` |
| `risk:device:known:<deviceId>` | `risk:device:known:<token>` |
| `risk:device:context:<deviceId>:<dim>` | `risk:device:context:<token>:<dim>` |

The key comes from `fincore.risk.pseudonym-key` /
`FINCORE_RISK_PSEUDONYM_KEY` (dev default `dev-only-pseudonym-key`). A blank
key fails fast at startup. Card keys were already a fingerprint.

**Why.** Raw IPs and device IDs in key names are personal data, visible to
anyone who can run `KEYS *` or read a dump. The rules only need "same as
before?", not the original value.

**How.** HMAC is deterministic, so velocity counters and first-seen checks
behave exactly as before. The namespace plus zero-byte separator stops an IP
and a device ID with the same text from producing the same token.

**Lesson.**
- `sha256(ip)` is **not** anonymous: IPv4 has only 2³² values, so it can be
  brute-forced in minutes. A keyed HMAC can't be reversed without the key.
- This is **pseudonymisation**, so the data is still personal data under
  GDPR; it reduces exposure, not obligations.
- Rotating the key resets velocity and device recognition. Old raw keys
  simply expire on their TTLs.
- Playwright (`checkout.spec.ts`, `settlement.spec.ts`) computes the same
  HMAC with the same env var to read TTLs. Keep the risk service and the test
  environment on one key.

### 4.3 The JVM image (`docker/jvm.Dockerfile`)

**What.** One Dockerfile for all seven services, selected with
`--build-arg MODULE=<name>`:

| Stage | Base | Does |
|-------|------|------|
| `build` | `gradle:9.7.1-jdk21` (matches local Gradle) | `gradle :$MODULE:bootJar -x test` with a BuildKit cache mount on `~/.gradle` |
| `layers` | `eclipse-temurin:21-jre` | `java -Djarmode=tools -jar app.jar extract --layers --launcher` |
| runtime | `eclipse-temurin:21-jre` | user `fincore` uid **10001**; copy `dependencies → spring-boot-loader → snapshot-dependencies → application`; create `/data/processor-reports` owned by 10001; `JarLauncher` entrypoint |

Defaults: `JAVA_TOOL_OPTIONS="-XX:MaxRAMPercentage=75 -XX:+ExitOnOutOfMemoryError"`.

**Why.**
- **Layer order (least → most frequently changed):** a code change ships only
  the small `application` layer, not ~100 MB of dependencies.
- **Non-root:** a compromised app runs as an unprivileged user.
- **`MaxRAMPercentage`:** the heap follows the container memory limit instead
  of a hard-coded `-Xmx` that drifts out of sync with it.
- **`ExitOnOutOfMemoryError`:** a JVM after OOM is unreliable; die and let
  the orchestrator restart it.
- **JRE runtime image:** no Gradle, no JDK tools, no build cache — smaller
  image and attack surface.

**How.** The jar is copied by its explicit name
`${MODULE}-0.0.1-SNAPSHOT.jar` because `build/libs` also contains a
`-plain.jar`; a wildcard would match two files. The inbox directory is created
in the image because a system user has no writable home, and settlement's
default inbox is `~/.fincore/processor-reports`.

**Lesson.** Every service gets the same recipe, so hardening is done once.

### 4.4 `.dockerignore` (root and storefront)

**What.** Excludes `.git`, `build/`, `.gradle/`, `node_modules/`, `dist/`,
`test-results/`, `playwright-report/`, `.lighthouseci/`, `e2e/.auth/`, and
all `.env`, `.env.*`, `*.env`, `*.pem`, `*.key`. The storefront context also
excludes `e2e/`.

**Why.** `COPY . .` sends the whole directory to the daemon. Without these
rules, local secrets and **live Playwright session cookies** would be baked
into image layers, where they persist even if a later layer deletes them.

**Lesson.** `.dockerignore` is a security control, not just a speed-up.

### 4.5 Kafka: one listener per audience

**What (Compose).**

```yaml
KAFKA_LISTENERS:            PLAINTEXT://0.0.0.0:9092,INTERNAL://0.0.0.0:19092,CONTROLLER://0.0.0.0:29093
KAFKA_ADVERTISED_LISTENERS: PLAINTEXT://localhost:9092,INTERNAL://kafka:19092
KAFKA_INTER_BROKER_LISTENER_NAME: INTERNAL
```

Host processes keep `localhost:9092`; containers (`apps`, Kafka UI) use
`kafka:19092`.

**Why.** A client uses the bootstrap address only for its first connection;
after that it connects to whatever the broker **advertises**. Previously the
broker advertised only `localhost:9092`, so a container connecting to
`kafka:9092` was told to reconnect to its own loopback and failed. Kafka UI
was quietly affected by the same bug.

**Lesson.** Nearly every "Kafka in Docker doesn't connect" issue is an
advertised-listener issue.

### 4.6 Compose `apps` profile

**What.**

- `x-jvm-env` anchor (shared env for all JVM containers):
  - `SERVER_ADDRESS=0.0.0.0`, `MANAGEMENT_SERVER_PORT=8081`,
    `MANAGEMENT_SERVER_ADDRESS=0.0.0.0`
  - `SPRING_DATASOURCE_URL=jdbc:postgresql://postgres:5432/fincore`
  - `SPRING_KAFKA_BOOTSTRAPSERVERS=kafka:19092`, `SPRING_DATA_REDIS_HOST=redis`
  - `MANAGEMENT_OPENTELEMETRY_TRACING_EXPORT_OTLP_ENDPOINT=http://jaeger:4318/v1/traces`,
    `FINCORE_TRACING_EXPORT_ENABLED=true`
  - `JAVA_TOOL_OPTIONS="-XX:MaxRAMPercentage=75 -XX:+ExitOnOutOfMemoryError ${FINCORE_JVM_EXTRA:-}"`
- `x-jvm` anchor: `profiles: [apps]`, `restart: unless-stopped`,
  `mem_limit: 768m`, `depends_on` (Postgres must be **healthy** via
  `pg_isready`).
- Each service: `image: fincore/<name>:dev` + `build` with the module arg.
- **checkout-bff:** downstream base URLs, `SPRING_PROFILES_ACTIVE=local`,
  `FINCORE_PUBLIC_BASE_URL=http://localhost:8080`, CORS origin,
  `FINCORE_OIDC_BACKCHANNELBASE=http://keycloak:8080/realms/fincore`, and its
  own `depends_on` that adds Keycloak.
- **payment-service:** `FINCORE_RISK_BASEURL=http://risk-service:9096`.
- **risk-service:** `FINCORE_RISK_PSEUDONYM_KEY`.
- **settlement-service:** `FINCORE_SETTLEMENT_REPORT_INBOX=/data/processor-reports`
  on the named volume `settlement-inbox`.
- **web:** built from `storefront-web/`; the **only** app container that
  publishes a port (`127.0.0.1:8080`).

**Why.** The same system as host mode, but reproducible with one command,
and shaped like production: only the edge is reachable, everything else
talks over the Compose network by service name.

**How — the important tricks.**
- **Spring relaxed binding means zero code changes.** Environment variables
  override `application.properties`, so `server.address=127.0.0.1` stays
  safe on the laptop while `SERVER_ADDRESS=0.0.0.0` fixes containers.
- Env-var names drop dashes: `fincore.payment.base-url` →
  `FINCORE_PAYMENT_BASEURL`, `fincore.oidc.backchannel-base` →
  `FINCORE_OIDC_BACKCHANNELBASE`.
- **Split-horizon OIDC:** the browser sees Keycloak at `localhost:8180` (that
  is also the token `iss`), but the BFF container calls `keycloak:8080` for
  token/JWKS/userinfo. Keycloak allows this with
  `KC_HOSTNAME=http://localhost:8180` +
  `KC_HOSTNAME_BACKCHANNEL_DYNAMIC=true`; the BFF already separates browser
  and back-channel URLs (`OidcClientConfig`).
- **`-XX:UseSVE=0` only via `.env`.** It's an AArch64-only flag; hard-coding
  it would make the JVM refuse to start on x86.
- Overriding `depends_on` in the BFF **replaces** the anchor's list, which is
  why Postgres/Kafka are repeated there.

**Lesson.** Containerising a well-configured Spring app is mostly
configuration: bind addresses, service names and one listener fix.

### 4.7 Loopback-only published ports

**What.** Every published port in Compose is now `127.0.0.1:<host>:<ctr>`
(Postgres, Redis, Kafka, Kafka UI, Jaeger, Prometheus, Grafana, Keycloak,
web).

**Why.** `"5432:5432"` binds `0.0.0.0` — anyone on the same Wi-Fi could reach
Postgres with the default `fincore/fincore` password, or the Keycloak admin
console.

**Lesson.** Dev credentials are fine **only** when the service is unreachable
from other machines.

> Applying this to an existing stack recreates containers. Keycloak's local
> realm state lives in its container — see the warning in 3.2.

### 4.8 The web image and nginx edge

**What.** `storefront-web/Dockerfile`:

1. `node:22-alpine` → `npm ci` (lockfile only, cached layer) → `npm run build`.
2. `nginxinc/nginx-unprivileged:1.27-alpine` (runs as uid 101, listens on
   8080) with `default.conf`, `security-headers.conf` and `dist/`.

`nginx/default.conf` routes:

| Location | Behaviour |
|----------|-----------|
| `~ ^/(v1\|oauth2\|login/oauth2\|logout)(/\|$)` | `proxy_pass http://checkout-bff:8089`; forwards `Host`, `X-Forwarded-Proto/For`; `proxy_buffering off` (SSE); 60 s read timeout |
| `/assets/` | `Cache-Control: public, max-age=31536000, immutable`; `try_files $uri =404` |
| `= /admin.html` | `302 /admin` (legacy links) |
| `= /admin`, `/admin/` | Serve **`admin.html`** (separate admin entry), `no-cache` |
| `/` | Serve `index.html` (shopper SPA fallback), `no-cache` |

Also `server_tokens off` (no version banner) and `absolute_redirect off`
(redirects stay relative, so they never leak the internal `:8080`
host/port).

**Why.**
- **One public origin.** Browser → nginx → BFF. Cookies, CSRF and OAuth
  callbacks all stay same-origin, exactly like the Vite proxy in dev.
- **Separate admin fallback.** Phase 3.5's rule: admin code is a separate
  HTML entry and is never served as the shopper fallback.
- **Cache split.** Hashed assets can be cached forever; HTML is always
  revalidated, so a deploy is visible immediately and never mixes old and new
  chunks.
- **`proxy_buffering off`** so checkout SSE events reach the browser
  immediately.

**How — two nginx traps avoided.**
1. **`add_header` in a `location` replaces inherited headers.** That's why
   the headers snippet is included at server level *and* in every location;
   otherwise adding `Cache-Control` under `/assets/` would silently drop the
   CSP there.
2. **`try_files $uri /admin.html =404`.** If `/admin.html` were the *last*
   argument, nginx would do an internal redirect to it, match
   `location = /admin.html`, and 302 back to `/admin` — an infinite loop.
   With `=404` last, `/admin.html` is served directly as a file.

**Lesson.** The edge is where caching, headers and routing policy live; the
SPA and BFF stay unaware of them.

### 4.9 Security headers and CSP

**What.** `nginx/security-headers.conf`:

| Header | Value / purpose |
|--------|-----------------|
| `Content-Security-Policy-Report-Only` | `default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'` |
| `X-Frame-Options: DENY` | Clickjacking protection, **enforced** now |
| `X-Content-Type-Options: nosniff` | No MIME sniffing |
| `Referrer-Policy: strict-origin-when-cross-origin` | Don't leak paths cross-site |
| `Permissions-Policy` | Disable camera, microphone, geolocation, payment APIs |
| `Cross-Origin-Opener-Policy: same-origin` | Isolate the browsing context |

**Why report-only first.** A strict CSP with no `'unsafe-inline'` can break
the app in ways tests don't catch. Report-only lets you click through every
page, read console violations, then switch the header name to
`Content-Security-Policy`. Frame denial is enforced separately via
`X-Frame-Options` so clickjacking protection doesn't wait for that pass.

**How it fits this stack.** Vite emits external scripts and Tailwind a CSS
file; React's `style={{…}}` uses the CSSOM, which CSP doesn't block. The Vite
dev server and the BFF already had their own CSPs from the security slice.

**Lesson.** Ship CSP in report-only, observe, then enforce. HSTS is
intentionally absent: it only belongs behind real TLS.

### 4.10 Keycloak realm change

**What.** `fincore-bff` now also allows
`http://localhost:8080/login/oauth2/code/keycloak` and the post-logout URI
`http://localhost:8080/admin`.

**Why.** Through nginx the public origin is `localhost:8080`, so the OIDC
callback and logout return there. Keycloak rejects any redirect URI not on
the allow-list.

**Lesson.** Redirect URIs are an exact allow-list per public origin. A new
edge means a new entry. Remember: import doesn't update an existing realm.

### 4.11 kind cluster

**What.** `infra/kind-cluster.yaml`:

```yaml
networking:
  disableDefaultCNI: true        # kindnet ignores NetworkPolicy
  podSubnet: 192.168.0.0/16      # Calico's default pool
nodes:
  - role: control-plane
    extraPortMappings:
      - { containerPort: 30080, hostPort: 8080, listenAddress: "127.0.0.1" }   # web
      - { containerPort: 30180, hostPort: 8180, listenAddress: "127.0.0.1" }   # keycloak
```

**Why.**
- **kind** = real Kubernetes inside Docker, free on the laptop.
- **Calico instead of kindnet:** kind's default CNI silently ignores
  NetworkPolicies. Without an enforcing CNI, every policy in 4.15 is
  decoration.
- **NodePort + `extraPortMappings` instead of an Ingress controller:** nginx
  is already the edge. This also avoids ingress-nginx, which is retired
  upstream.
- **`listenAddress: 127.0.0.1`:** same loopback rule as Compose.

**Lesson.** A NetworkPolicy object proves nothing; a **blocked connection**
does (see 4.17).

### 4.12 Kustomize layout, config and secrets

**What.** `infra/kustomization.yaml` sits at `infra/` (not `infra/k8s/`)
because kustomize refuses files outside its root, and the realm JSON lives in
`infra/keycloak/`. It:

- sets `namespace: fincore` and lists every manifest;
- generates ConfigMap **`fincore-jvm-env`** with the same container env as
  Compose (`kafka:9092` here — there's no host listener in the cluster);
- generates ConfigMap **`keycloak-realm`** from
  `keycloak/fincore-realm.json`;
- generates Secret **`fincore-secrets`** from the gitignored
  `k8s/secrets.env` (template: `secrets.env.example`):

```
SPRING_DATASOURCE_USERNAME=fincore
SPRING_DATASOURCE_PASSWORD=change-me
POSTGRES_PASSWORD=change-me          # must equal SPRING_DATASOURCE_PASSWORD
FINCORE_OIDC_CLIENT_SECRET=dev-bff-secret   # must match the imported realm
FINCORE_RISK_PSEUDONYM_KEY=change-me
```

**Why.** Generators append a content hash to ConfigMap/Secret names and
rewrite references, so **changing config automatically rolls the pods**. The
real secrets file never enters git.

**Lesson.** Kubernetes Secrets are only base64-encoded, not encrypted. Fine
for kind; for anything real use External Secrets / a secret manager.

### 4.13 Workload manifests

Every JVM service follows the same template (`payment-service.yaml` is
representative):

```yaml
replicas: 2
template:
  metadata:
    labels: { app.kubernetes.io/name: payment-service,
              app.kubernetes.io/part-of: fincore, fincore/tier: core }
  spec:
    automountServiceAccountToken: false
    securityContext: { runAsNonRoot: true, runAsUser: 10001,
                       seccompProfile: { type: RuntimeDefault } }
    containers:
      - image: fincore/payment-service:dev
        imagePullPolicy: Never
        ports: [ { name: http, containerPort: 9091 }, { name: management, containerPort: 8081 } ]
        envFrom: [ configMapRef: fincore-jvm-env, secretRef: fincore-secrets ]
        startupProbe:   /actuator/health/liveness  on management (5 s × 36 = 3 min budget)
        livenessProbe:  /actuator/health/liveness  on management
        readinessProbe: /actuator/health/readiness on management
        resources: { requests: { cpu: 250m, memory: 512Mi }, limits: { memory: 768Mi } }
        securityContext: { allowPrivilegeEscalation: false,
                           readOnlyRootFilesystem: true, capabilities: { drop: [ALL] } }
        volumeMounts: [ /tmp ← emptyDir ]
```

| Workload | Port | Replicas | Notes |
|----------|------|----------|-------|
| ledger-service | 9090 | 2 | outbox uses `SKIP LOCKED` |
| payment-service | 9091 | 2 | idempotency via `ON CONFLICT` + row lock |
| risk-service | 9096 | 2 | stateless; Redis holds counters |
| notification-service | 8080 | 2 | Kafka consumer group splits partitions |
| metrics-projection | 9095 | 1 | rebuild/retention jobs |
| settlement-service | 9097 | **1**, `strategy: Recreate` | inbox is a per-pod `emptyDir`; `fsGroup: 10001` |
| checkout-bff | 8089 | **1** | `fincore/tier: edge`; base URLs, `SPRING_PROFILES_ACTIVE=local`, public base `http://localhost:8080` |
| web | 8080 | 1 | uid 101; NodePort 30080; probes on `/` |

**Why each setting.**
- **Startup probe** gives the JVM up to 3 minutes before liveness can kill it;
  without it, slow cold starts get killed and restart in a loop.
- **Liveness ≠ readiness.** Liveness means "restart me", readiness means
  "send me traffic". The DB check is only in readiness, so a Postgres blip
  doesn't restart every pod at once.
- **Probes on the management port (8081)**, which is never exposed publicly.
- **Memory limit but no CPU limit.** CPU limits throttle JIT/GC threads and
  cause latency spikes; the memory limit is what `MaxRAMPercentage` reads.
- **`readOnlyRootFilesystem` + `/tmp` emptyDir:** an attacker can't modify
  the image; Tomcat still gets its temp dir.
- **`automountServiceAccountToken: false`:** no app needs the Kubernetes
  API, so don't hand it a token.
- **`imagePullPolicy: Never` + `:dev` tag:** use the image loaded with
  `kind load`. `:latest` would default to `Always` and fail with
  `ErrImagePull`.

**Why some services stay at one replica.**
- **checkout-bff:** checkout sessions are in an in-memory `ConcurrentHashMap`,
  the login session is in Tomcat memory, and the SSE Kafka consumer group
  would split partitions across pods (a pod would miss events for sessions it
  holds).
- **settlement-service:** the processor-report inbox is a per-pod volume.
  `Recreate` guarantees two pods never run during a rollout.
- **What can scale (payment, ledger, risk, notification)** does so because
  coordination happens in Postgres (`SKIP LOCKED`, `ON CONFLICT`, advisory
  locks) or Kafka consumer groups — designed in Phases 2–5.

### 4.14 Infrastructure in the cluster

`infra/k8s/infra.yaml` — dev-grade, single node each:

| Component | Kind | Storage | Notes |
|-----------|------|---------|-------|
| PostgreSQL 15 | StatefulSet | 2 Gi PVC | password from `fincore-secrets`; `pg_isready` readiness |
| Kafka 3.8.1 (KRaft) | StatefulSet | 2 Gi PVC | voter `1@127.0.0.1:9093`, advertised `kafka:9092`, RF 1, `fsGroup: 1000`, TCP readiness |
| Redis 7 | Deployment | ephemeral | `redis-cli ping` readiness |
| Keycloak 26.1 | Deployment, NodePort 30180 | ephemeral | realm from ConfigMap; same split-horizon hostname as Compose |
| Jaeger 2.5 | Deployment | ephemeral | OTLP 4318, UI 16686 |

**Lesson.** StatefulSet + `volumeClaimTemplates` gives each stateful pod a
stable identity and its own disk; a Deployment doesn't. Losing Redis or
Keycloak data on restart is acceptable for local demos, not production.

### 4.15 NetworkPolicies

`infra/k8s/network-policies.yaml`:

| Policy | Selects | Allows ingress from |
|--------|---------|---------------------|
| `default-deny-ingress` | every pod | nothing |
| `public-entry` | `web`, `keycloak` | anyone, TCP 8080 |
| `bff-from-web` | `checkout-bff` | `web` pods, TCP 8089 |
| `core-from-bff` | `fincore/tier: core` | `checkout-bff` pods, named port `http` |
| `risk-from-payment` | `risk-service` | `payment-service` pods, TCP 9096 |
| `postgres-from-apps` | `postgres` | `part-of: fincore`, 5432 |
| `kafka-from-apps` | `kafka` | `part-of: fincore`, 9092 |
| `redis-from-apps` | `redis` | `part-of: fincore`, 6379 |
| `jaeger-from-apps` | `jaeger` | `part-of: fincore`, 4318 |

**Why.**
- **Default-deny** turns "everything can talk to everything" into an explicit
  allow-list.
- **`core-from-bff` is what makes the actor headers trustworthy.** Internal
  services trust `X-Fincore-Actor-*` from the observability/audit slice;
  only the BFF can reach their app port, so forging those headers requires
  compromising the BFF first.
- **Management 8081 is denied by default.** A future in-cluster Prometheus
  needs an explicit allow rule from its namespace.

**Lesson.** NetworkPolicies are only real if the CNI enforces them — prove it
with the probe in 4.17.

### 4.16 Load tests (k6)

**`loadtest/dashboard-vs-checkout.js` (updated).** `setup()` gets a
client-credentials token for the `fincore-loadtest` client (viewer role) from
Keycloak; admin polling sends `Authorization: Bearer …`. `X-Admin-Token` is
gone. Defaults: `BFF=http://localhost:8089`,
`KEYCLOAK=http://localhost:8180`; `BFF=http://localhost:8080` targets the
nginx edge. The token must last the two-minute run (≥150 s); longer runs need
a refresh.

**`loadtest/browser-checkout.js` (new).** k6 browser, 2 VUs × 1 min against
`WEB` (default `http://localhost:8080`): add to cart → cart → checkout → fill
a test card → Pay → wait for one of the real result headings
(`Payment succeeded | Payment failed | Order pending review`).
Thresholds: LCP p75 < 2.5 s, CLS p75 < 0.1, checks > 95 %. A custom Trend
`checkout_terminal_duration` measures Pay click → result heading.

**Why REVIEW/FAILED count as success here.** Repeating one test PAN and IP
trips the velocity rules by design. The test measures **time to a terminal
UX state**, not approval rate; exceptions and timeouts still fail the check.

**Lesson.** Load tests interact with fraud rules — the same reason Playwright
waits for velocity TTLs. Record the outcome mix separately.

### 4.17 Chaos runbook

`docs/performance/README.md` holds the method, a results table, and a
**manual** chaos runbook for `kind-fincore` only (operator approval required,
never in CI):

| Scenario | Fault | Acceptance evidence |
|----------|-------|---------------------|
| Keycloak down | scale `deployment/keycloak` to 0 | Anonymous checkout still completes; fresh admin login fails cleanly (no redirect loop) |
| Payment pod killed | delete one payment pod mid-load | Retry the **same** session/Idempotency-Key → at most one capture and one journal transaction |
| Kafka paused | scale `statefulset/kafka` to 0, restore | Outbox pending/age rise, then drain with no duplicate postings |
| Network isolation | `curlimages/curl` probe labelled as ledger → `settlement-service:9097` | Times out; the same probe labelled as BFF connects |

```sh
kubectl --context kind-fincore -n fincore run policy-ledger-probe --rm -i --restart=Never \
  --image=curlimages/curl:8.12.1 --labels=app.kubernetes.io/name=ledger-service \
  -- --connect-timeout 3 --max-time 3 http://settlement-service:9097/
```

**Why a disposable probe pod.** The JVM image deliberately ships without curl.
Borrowing a label tests the policy exactly as the real pod would see it.

**Lesson.** A timeout alone could mean "target is down"; the paired positive
probe (BFF label succeeds) is what proves the policy is the cause.

> No load or chaos results have been recorded yet. The runbook is a
> procedure, not evidence.

### 4.18 Frontend bundle budget and Lighthouse

**Bundle budget.** `vite.config.ts` now emits `dist/.vite/manifest.json`.
`scripts/check-bundle-budget.mjs` walks each HTML entry's **static** import
closure, counts every shared file once, gzips it, and compares:

| Entry | Measured initially | Budget |
|-------|--------------------|--------|
| `index.html` (shopper) | 131.8 KB | **145 KB** |
| `admin.html` | 218.7 KB | **241 KB** |

Dynamic imports and CSS are excluded (they aren't on the initial load path).
`scripts/test-bundle-budget.mjs` adds four Node tests for the checker itself,
run by `npm test`.

**Lighthouse.** `lighthouserc.json` serves the production preview on
`127.0.0.1:4173`, runs three times, and asserts performance ≥ 0.9,
accessibility ≥ 0.95, LCP ≤ 2500 ms, warns on total bytes > 400 KB. Reports
go to the **filesystem** (`.lighthouseci/`, gitignored and docker-ignored),
not to temporary public storage.

**What Lighthouse found and we fixed.**
- Footer text contrast too low → `text-slate-400` → `text-slate-600`
  (dark: `500 → 400`).
- Heading order skipped a level → product name `h3` → `h2`
  (`CataloguePage.test.tsx` updated).

Three local runs then passed with performance and accessibility both 100.

**Requirements.** `npm run lighthouse` needs Node ≥ 22.19 and Chrome. The
default terminal has Node 20; a newer Homebrew Node was used for Lighthouse
only (newer Node globals can break the jsdom tests, which pass on Node 20).
CI uses Node 22.

**Lesson.** Budgets stop slow regressions: set them slightly above today's
size and only ever lower them deliberately. Never relax a threshold to make a
regression pass.

### 4.19 Cost-safe CI

**What.** `.github/workflows/ci.yml` adds:

- **`images`:** matrix build of all 7 JVM images from `docker/jvm.Dockerfile`.
- **`web-image`:** build of the storefront image.
- **Storefront steps:** `npm run check:bundle` and `npm run lighthouse`.

All new jobs/steps run only when
`github.event.repository.private == false`, on standard Ubuntu runners, with
`permissions: contents: read`, `push: false`, no registry, no remote build
cache, `DOCKER_BUILD_RECORD_UPLOAD=false`, and no Lighthouse server upload.

**Why.** Public-repo Actions are free; private repos have a minute quota.
The image matrix is the most expensive job, so it's skipped on private repos
— run the same commands locally instead. The existing JVM/storefront jobs are
unchanged.

**Lesson.** "Doesn't cost money" has to be designed in, including CI and
artifact uploads, not just "no cloud cluster".

---

## 5. Request flow end to end

```
Browser (http://localhost:8080)
   │  static: /, /assets/*, /admin*            ← nginx (security headers, cache rules)
   │  /v1 /oauth2 /login/oauth2 /logout        ← nginx proxy_pass
   ▼
checkout-bff :8089   (session cookie, CSRF, RBAC, actor headers, traceparent)
   │  HTTP by service name (core-from-bff policy)
   ├──► payment-service :9091 ──► risk-service :9096 (risk-from-payment)
   ├──► ledger-service :9090
   ├──► settlement-service :9097
   └──► metrics-projection :9095
           │
           ├── Postgres :5432 / Kafka :9092 (kind) or :19092 (Compose) / Redis :6379
           └── Jaeger OTLP :4318

Browser ──► Keycloak (localhost:8180)   front channel: login page, iss
checkout-bff ──► keycloak:8080          back channel: token, JWKS, userinfo
```

---

## 6. Verification status

**Passed in this branch**
- Full `gradle build` (all modules + Testcontainers ITs) and risk unit tests.
- Frontend typecheck, lint, build, **67 tests** (63 Vitest + 4 budget
  checker), bundle budgets.
- Three local Lighthouse runs (performance 100, accessibility 100).
- `docker-compose config` validation.
- Schema validation of all 36 Kubernetes resources.
- Real nginx HTTP checks: SPA/admin fallbacks, cache headers, security
  headers.
- `k6 inspect` for both load scripts; CI cost guards reviewed.

**Pending**
- Full image build and container/cluster smoke test: Docker Buildx, kind and
  kubectl were not available, and Node in Docker could not trust the npm
  registry's intercepted certificate (`SELF_SIGNED_CERT_IN_CHAIN`). Fix by
  configuring the approved CA/proxy chain — **never** disable TLS
  verification.
- CSP is report-only until a full browser acceptance pass.
- No load or chaos results recorded yet.

---

## 7. Known gaps and next steps

1. **Run the container smoke test** once Buildx/kind/kubectl and the CA chain
   are available: `apps` profile up → checkout → admin login as each role →
   trace visible in Jaeger.
2. **Promote CSP** from report-only to enforced after clicking through every
   shopper and admin page with zero violations.
3. **Container metrics.** Compose Prometheus still scrapes host-run
   management ports; container mode needs targets `<service>:8081`. In kind,
   install monitoring separately and add a NetworkPolicy allowing its
   namespace to reach port 8081.
4. **Make the BFF scalable:** checkout sessions in Redis, Spring Session for
   the login session, SSE fan-out via Redis pub/sub.
5. **Settlement inbox** on a shared volume (or object storage) before more
   than one replica.
6. **Persistent Keycloak** (database-backed) so container recreation doesn't
   lose realm state.
7. **Execute the chaos runbook** and fill in `docs/performance/README.md`
   with real numbers.
8. `npm audit` still reports pre-existing packages (undici, Vite, Zod,
   fast-uri at their current lockfile versions); upgrade deliberately, not
   with `--force`.

---

## 8. Gotchas cheat-sheet

| Symptom | Cause | Fix |
|---------|-------|-----|
| JVM exits immediately with "Unrecognized VM option UseSVE" | Flag on x86 | Only set `FINCORE_JVM_EXTRA` on Apple Silicon |
| JVM/Keycloak/Kafka SIGILL under Colima vz | SVE on Apple Silicon | `FINCORE_JVM_EXTRA=-XX:UseSVE=0` in `.env` (Kustomize overlay in kind) |
| Container can't reach Kafka | Advertised listener = `localhost` | Use `kafka:19092` (Compose) / `kafka:9092` (kind) |
| Env var override ignored | Dash kept in name | `base-url` → `BASEURL` |
| OIDC "invalid redirect_uri" via nginx | Realm lacks `localhost:8080` | Realm change in 4.10; reconcile existing realm |
| Realm edits have no effect | Import skips an existing realm | Reconcile the client in Keycloak, don't recreate blindly |
| `ErrImagePull` in kind | Image not loaded or `:latest` tag | `kind load docker-image …:dev`; `imagePullPolicy: Never` |
| NetworkPolicies "don't work" | kindnet doesn't enforce | Install Calico before workloads |
| Port 8080/8180 in use | Compose `apps` and kind both running | Run one at a time |
| CSP header lost on one path | `add_header` in location replaced inherited ones | Include the headers snippet in every location |
| `/admin` redirect loop | `/admin.html` as last `try_files` argument | Keep `=404` last |
| Settlement inbox not writable | System user has no home | Explicit `/data/processor-reports` mount owned by 10001 |
| Lighthouse crashes locally | Node < 22.19 | Use newer Node just for Lighthouse |

---

## 9. Key lessons

1. **Containers are mostly configuration.** Bind addresses, service names,
   advertised listeners and relaxed binding did almost all the work; no Java
   code changed for containerisation.
2. **One public origin.** nginx → BFF keeps cookies, CSRF and OAuth
   same-origin in every environment (Vite proxy, Compose, kind).
3. **Least privilege everywhere:** non-root users, read-only root FS, dropped
   capabilities, no service-account tokens, loopback-only ports,
   default-deny network.
4. **Prove controls, don't assume them:** an unenforced NetworkPolicy, a
   report-only CSP and an untested chaos scenario are all intentions, not
   guarantees.
5. **Know your scaling blockers.** Statelessness was designed into payment
   and ledger; the BFF and settlement inbox are explicitly not there yet.
6. **Free by design.** Local kind instead of EKS, filesystem Lighthouse
   reports, no registry pushes, public-repo-only CI jobs.
7. **Data protection is layered:** never log PANs → mask them if you do;
   never store raw identifiers → HMAC them when you must key on them.
