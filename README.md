# FinCore

An event-driven payment and ledger platform built with Java, Spring Boot, Kafka,
PostgreSQL, Redis, React, and Python.

FinCore handles checkout, risk checks, ledger postings, refunds, and settlement.
It includes an admin dashboard for monitoring payments and reconciliation,
with AI-assisted explanations and an operations copilot.

## What it does

- Checkout with idempotent payment requests and live status updates.
- An append-only, double-entry ledger with balance projections.
- Rules-based risk checks, manual review, and ML scoring that can escalate a
  payment to review but cannot override rules or block it on its own.
- Settlement batches, full refunds, and processor reconciliation.
- An admin dashboard with role-based access through Keycloak.
- Kafka outbox workflows, metrics, distributed tracing, and audit logging.
- AI-assisted risk explanations, reconciliation summaries, and a read-only
  operations copilot. LLM features have deterministic fallbacks when no provider
  is configured.

## Project structure

| Directory | Purpose |
| --- | --- |
| `checkout-bff` | Public API, authentication, and access to backend services |
| `payment-service` | Payment lifecycle and idempotency |
| `ledger-service` | Journal entries and account balances |
| `risk-service` | Risk rules, velocity checks, and ML scoring integration |
| `settlement-service` | Settlement, refunds, and reconciliation |
| `storefront-web` | React storefront and separate admin build entry |
| `ai-service` | FastAPI service for scoring, explanations, and the copilot |


The browser talks only to the BFF. Core services are not public browser APIs.

## Run locally

For the containerized demo, install Docker (Docker Desktop or Colima),
Docker Compose v2, and Docker Buildx:

```bash
docker compose --profile apps up -d --build
```

Open `http://localhost:8080` for the storefront and `/admin` for the admin UI.
Local demo logins include `charan` / `12345678` (viewer), `admin` / `admin`
(finance), and `analyst` / `analyst`. These are test accounts only.

The AI service runs separately on the host and is not included in Compose.
See the [AI service guide](docs/ARCHITECTURE-GUIDE-ai-service.md) for setup
and integration configuration. An LLM provider is optional.

### Development and tests

Host development requires Java 21, Gradle 9.7.1 (no wrapper is committed),
Node.js 22 LTS, and Python 3.12 for the AI service.

```bash
# Start infrastructure and build/test the JVM services.
docker compose up -d
gradle build
```


Frontend:

```bash
cd storefront-web
npm ci
npm run dev
```

The dev server runs on port 5173 and proxies API requests to the BFF on 8089.
To run frontend checks:

```bash
npm run typecheck && npm run lint && npm test && npm run build && npm run check:bundle
```

Run `npm run test:e2e` with the backend and infrastructure running. These tests
append demo financial history; do not run manual checkouts concurrently.

### Local environment notes

- On affected Apple Silicon / Colima VMs, set
  `FINCORE_JVM_EXTRA=-XX:UseSVE=0` in your untracked `.env`.
- Gradle detects the local Colima socket for Testcontainers when `DOCKER_HOST`
  is unset. Other environments use standard Docker discovery.
- Back up Keycloak state before recreating its container: its database is
  container-local, and realm imports do not update existing realms.
- Do not use `docker compose down -v` to upgrade the stack; it removes volumes.


