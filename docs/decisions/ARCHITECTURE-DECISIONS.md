# FinCore — Architecture Decisions (Visual Guide)

Every major design decision made in the project, why we chose it,
and what the alternative was.

---

## Decision 1: Monorepo (all services in one repo)

```
  OPTION A: Separate repos (rejected)       OPTION B: Monorepo (chosen)
  ┌──────────────┐ ┌──────────────┐         ┌──────────────────────────────┐
  │ fincore-ledger│ │fincore-payment│         │ fincore/                     │
  │ repo          │ │ repo          │         │ ├── ledger-service/          │
  │ own CI        │ │ own CI        │         │ ├── payment-service/         │
  │ own versions  │ │ own versions  │         │ ├── checkout-bff/            │
  └──────────────┘ └──────────────┘         │ ├── storefront-web/          │
  ┌──────────────┐ ┌──────────────┐         │ ├── build.gradle             │
  │ fincore-bff  │ │ storefront   │         │ └── docker-compose.yml       │
  │ repo          │ │ repo          │         └──────────────────────────────┘
  └──────────────┘ └──────────────┘

  WHY MONOREPO?
  ├── One PR for a feature that touches backend + frontend
  ├── Shared build config (Java version, test setup, Docker)
  ├── Easier to keep API contracts in sync
  ├── One CI pipeline tests everything together
  └── Appropriate for a portfolio project (not 50-person team)

  WHY NOT SEPARATE?
  ├── Overkill for a learning project
  ├── Separate CI for each = more infra to maintain
  └── API drift is hard to catch across repos
```

---

## Decision 2: Double-Entry Bookkeeping (not single-entry)

```
  SINGLE-ENTRY (how most apps do it):
  ┌────────────────────────────────────┐
  │ payments table                      │
  │ id | merchant | amount | status     │
  │ 1  | Acme     | 50.00  | CAPTURED   │
  └────────────────────────────────────┘
  "We got $50 from Acme." That's it.
  Where did it come from? Where did it go? Who knows.

  DOUBLE-ENTRY (what we built):
  ┌────────────────────────────────────────────────────┐
  │ ledger_entries                                      │
  │ transaction | account                  | type   | $ │
  │ TXN-001     | ASSET:PROCESSOR_CLEARING | DEBIT  | 50│
  │ TXN-001     | LIAB:MERCHANT_RECEIVABLE | CREDIT | 50│
  └────────────────────────────────────────────────────┘
  Every dollar has a FROM and a TO.
  Debits ALWAYS equal Credits. If they don't → rejected.

  WHY?
  ├── Can't lose money silently (debits must = credits)
  ├── Full audit trail (every cent is traceable)
  ├── Industry standard for fintech (Stripe, Adyen all use this)
  ├── Balance is a projection: SUM(debits) - SUM(credits) = balance
  └── Enables reconciliation: rebuild balances from entries anytime
```

---

## Decision 3: Append-Only Ledger (never UPDATE or DELETE)

```
  MUTABLE APPROACH (rejected):
  ┌──────────────────────────────┐
  │ UPDATE ledger SET amount=60  │  ← what happened to the old 50?
  │ WHERE id = 1                 │    gone. no trace. no audit.
  └──────────────────────────────┘

  APPEND-ONLY (chosen):
  ┌──────────────────────────────────────────────┐
  │ Original:  TXN-001  DEBIT  50  (stays)       │
  │ Reversal:  TXN-002  CREDIT 50  (undo)        │
  │ Corrected: TXN-003  DEBIT  60  (new amount)  │
  └──────────────────────────────────────────────┘
  Every change is a NEW transaction. History is never rewritten.

  WHY?
  ├── Auditors can see every change ever made
  ├── No accidental data loss (can't overwrite)
  ├── Enables time-travel queries (balance at any point in time)
  ├── Required by financial regulations
  └── Simpler concurrency (no UPDATE conflicts)
```

---

## Decision 4: DB Trigger for Balance Enforcement (defense in depth)

```
  APPLICATION-ONLY CHECK:
  ┌─────────────────────────────────────────────────┐
  │ LedgerService.java:                              │
  │   if (debits != credits) throw Exception;        │
  │                                                   │
  │ Problem: someone runs manual SQL?                │
  │   INSERT INTO ledger_entries (debit, 100)...     │
  │   No credit. Application didn't check.           │
  │   MONEY IS NOW UNBALANCED. 💀                    │
  └─────────────────────────────────────────────────┘

  APPLICATION + DB TRIGGER (what we built):
  ┌─────────────────────────────────────────────────┐
  │ Layer 1: LedgerService.java checks first         │
  │ Layer 2: Postgres trigger checks at COMMIT        │
  │                                                   │
  │   Manual SQL → trigger fires → REJECTED           │
  │   Bug in code → trigger fires → REJECTED          │
  │   Migration script → trigger fires → REJECTED     │
  │                                                   │
  │   NOTHING can create unbalanced entries.          │
  └─────────────────────────────────────────────────┘

  The trigger is DEFERRABLE INITIALLY DEFERRED:
  ┌─────────────────────────────────────────────────┐
  │ BEGIN;                                           │
  │   INSERT debit  50  ← trigger doesn't fire yet   │
  │   INSERT credit 50  ← trigger doesn't fire yet   │
  │ COMMIT; ← NOW trigger fires, checks sum, passes  │
  └─────────────────────────────────────────────────┘
  It waits until ALL entries are inserted before checking.
```

---

## Decision 5: Eager Balance Provisioning (ADR-001)

```
  LAZY CREATION (rejected):
  ┌─────────────────────────────────────────────────┐
  │ First posting to new account:                    │
  │                                                   │
  │ Thread A: balance row exists? NO → create it     │
  │ Thread B: balance row exists? NO → create it     │
  │                                                   │
  │ RACE CONDITION! Both try to INSERT same row.     │
  │ SELECT FOR UPDATE can't lock a row that           │
  │ doesn't exist yet.                                │
  └─────────────────────────────────────────────────┘

  EAGER CREATION (chosen):
  ┌─────────────────────────────────────────────────┐
  │ When account is created:                          │
  │   INSERT account        ─┐ same transaction      │
  │   INSERT balance (0.00) ─┘                        │
  │                                                   │
  │ First posting arrives:                            │
  │   SELECT FOR UPDATE → row EXISTS → locks it ✓     │
  │   No race condition.                              │
  └─────────────────────────────────────────────────┘

  See: docs/decisions/ADR-001-eager-balance-provisioning.md
```

---

## Decision 6: Payment State Machine (not just a status string)

```
  PLAIN STRING (rejected):
  ┌───────────────────────────────────────┐
  │ payment.setStatus("CAPTURED");        │
  │ payment.setStatus("CREATED");  // ??? │
  │ Going BACKWARDS. No guard. No error.  │
  └───────────────────────────────────────┘

  STATE MACHINE WITH GUARDS (chosen):
  ┌───────────────────────────────────────────────────┐
  │ CREATED ──→ AUTHORIZED ──→ CAPTURED ──→ SETTLED   │
  │    │             │              │                   │
  │    ▼             ▼              ╳ (can't go back)  │
  │  FAILED      DECLINED     CAPTURE_FAILED           │
  │  (terminal)  (terminal)   (terminal)               │
  └───────────────────────────────────────────────────┘

  │ payment.transitionTo(CAPTURED)                     │
  │ → checks: is CREATED→CAPTURED allowed? NO.         │
  │ → throws IllegalStateException                     │
  │                                                     │
  │ payment.transitionTo(AUTHORIZED)                   │
  │ → checks: is CREATED→AUTHORIZED allowed? YES.      │
  │ → returns AUTHORIZED                               │

  WHY?
  ├── Can't skip steps (CREATED → CAPTURED is blocked)
  ├── Can't go backwards (CAPTURED → CREATED is blocked)
  ├── Terminal states are enforced (DECLINED → anything = error)
  ├── Transition rules live in ONE place (PaymentStatus enum)
  └── Every invalid state change throws an exception immediately
```

---

## Decision 7: Idempotency Key (prevent double-charges)

```
  WITHOUT IDEMPOTENCY:
  ┌─────────────────────────────────────────────────┐
  │ User clicks "Pay" → network timeout              │
  │ User clicks "Pay" again → SECOND charge! 💀      │
  │                                                   │
  │ Or: server processes payment, response lost,      │
  │ client retries → SECOND charge! 💀                │
  └─────────────────────────────────────────────────┘

  WITH IDEMPOTENCY KEY (what we built):
  ┌─────────────────────────────────────────────────┐
  │ First request:         │  Retry (same key):      │
  │ Key: "pay-abc-123"     │  Key: "pay-abc-123"     │
  │ → key exists? NO       │  → key exists? YES      │
  │ → create payment       │  → has payment? YES     │
  │ → process it           │  → return SAME payment  │
  │ → link key to payment  │  → NO new charge!       │
  └─────────────────────────────────────────────────┘

  WHERE IS THE KEY GENERATED?
  ┌─────────────────────────────────────────────────┐
  │ Browser generates key? NO. BAD.                  │
  │ → buggy JS could generate new key on every retry │
  │ → defeats the whole purpose                      │
  │                                                   │
  │ BFF generates key? YES. GOOD.                    │
  │ → key = "checkout:" + sessionId                   │
  │ → created once when session starts                │
  │ → reused on every retry                           │
  │ → browser can't mess it up                        │
  └─────────────────────────────────────────────────┘
```

---

## Decision 8: Strategy Pattern for Payment Processor

```
  HARDCODED (rejected):
  ┌───────────────────────────────────────┐
  │ PaymentService.java:                   │
  │   if (card == "4242") approve();       │
  │   else decline();                      │
  │                                        │
  │ To switch to Stripe? Rewrite service.  │
  └───────────────────────────────────────┘

  STRATEGY PATTERN (chosen):
  ┌───────────────────────────────────────────────────────┐
  │ interface PaymentProcessor {                           │
  │     authorize(card, amount, currency) → result         │
  │     capture(processorRef) → result                     │
  │ }                                                      │
  │                                                        │
  │ StubPaymentProcessor implements PaymentProcessor       │
  │   → 4242 = approved, 4000 = declined                   │
  │                                                        │
  │ StripePaymentProcessor implements PaymentProcessor     │
  │   → calls real Stripe API (future)                     │
  │                                                        │
  │ PaymentService only knows the INTERFACE.               │
  │ Swap implementations without changing a single line     │
  │ in PaymentService.                                      │
  └───────────────────────────────────────────────────────┘

  WHY?
  ├── PaymentService doesn't know or care what processor it uses
  ├── Tests use StubPaymentProcessor (predictable)
  ├── Production uses real processor (Stripe, Adyen, etc.)
  ├── Switch by changing ONE Spring bean, not rewriting logic
  └── This is the Dependency Inversion Principle (SOLID)
```

---

## Decision 9: BFF Pattern (Browser → BFF → Services)

```
  DIRECT ACCESS (rejected):
  ┌──────────┐     ┌──────────────────┐
  │ Browser  │────→│ payment:9091     │  Browser knows about
  │          │────→│ ledger:9090      │  internal services.
  └──────────┘     └──────────────────┘
  Problems:
  ├── CORS on every service
  ├── Internal APIs exposed to public internet
  ├── Browser manages idempotency key (unsafe)
  ├── Add a service? Change frontend code.
  └── No single place for rate limiting / auth

  BFF PATTERN (chosen):
  ┌──────────┐     ┌──────────┐     ┌──────────────────┐
  │ Browser  │────→│ BFF:8080 │────→│ payment:9091     │
  │ :5173    │     │          │────→│ ledger:9090      │
  └──────────┘     └──────────┘     └──────────────────┘
  Benefits:
  ├── Browser talks to ONE URL
  ├── CORS in one place
  ├── BFF generates idempotency key (server-side, safe)
  ├── Internal services stay on private network
  ├── BFF owns the public API contract
  ├── Add services without touching frontend
  └── Single place for auth, rate limiting, error shaping
```

---

## Decision 10: Polling (not WebSockets, not long-polling)

```
  WEBSOCKET (rejected for now):
  ┌──────────┐  persistent connection  ┌──────┐
  │ Browser  │◄════════════════════════│ BFF  │
  └──────────┘  server pushes updates  └──────┘
  Complex. Needs connection management. Overkill for Phase 2.

  LONG-POLLING (rejected):
  ┌──────────┐  request hangs until  ┌──────┐
  │ Browser  │─────────────────────→│ BFF  │
  │ waiting  │  response comes       │ wait │
  └──────────┘                       └──────┘
  Ties up server threads. Not great with Spring MVC.

  SIMPLE POLLING (chosen):
  ┌──────────┐                      ┌──────┐
  │ Browser  │─── GET /session ───→│ BFF  │
  │          │←── PROCESSING ──────│      │
  │ (1 sec)  │                      │      │
  │          │─── GET /session ───→│      │
  │          │←── PROCESSING ──────│      │
  │ (1 sec)  │                      │      │
  │          │─── GET /session ───→│      │
  │          │←── SUCCEEDED ───────│      │
  │ done! ✓  │                      │      │
  └──────────┘                      └──────┘

  WHY POLLING?
  ├── Simplest to implement
  ├── Works everywhere (no special server setup)
  ├── Good enough for Phase 2.5 (payment takes <1 second)
  ├── Phase 3 upgrades to SSE (Server-Sent Events) — easy swap
  └── The UI already handles PROCESSING state, so Phase 3
      just makes that state last longer — no rewrite needed
```

---

## Decision 11: Money as Integer Minor Units (not decimals)

```
  FLOATING POINT (dangerous):
  ┌─────────────────────────────────────────────┐
  │ JavaScript: 0.1 + 0.2 = 0.30000000000000004│
  │                                              │
  │ Someone pays $19.99 + $0.01 tax              │
  │ JS calculates: 19.990000000000002            │
  │ Display shows: $19.99                        │
  │ Ledger records: 19.990000000000002            │
  │ OFF BY A FRACTION OF A CENT.                 │
  │ Scale that to millions of transactions... 💀  │
  └─────────────────────────────────────────────┘

  INTEGER MINOR UNITS (chosen):
  ┌─────────────────────────────────────────────┐
  │ $19.99 = 1999 cents (integer, no decimals)   │
  │ $0.01  = 1 cent                               │
  │ 1999 + 1 = 2000 cents = $20.00               │
  │ EXACT. No floating point. No rounding errors. │
  │                                                │
  │ API sends:  { "amount": 1999, "currency": "USD" }│
  │ Display:    Intl.NumberFormat → "$19.99"       │
  │ DB stores:  NUMERIC(19,4) → 19.9900           │
  └─────────────────────────────────────────────┘

  WHERE THE CONVERSION HAPPENS:
  ┌──────────┐ 5000 cents ┌──────┐ 50.00 ┌────────┐
  │ Browser  │───────────→│ BFF  │──────→│ Ledger │
  │ integer  │            │      │ BigDec│ NUMERIC│
  └──────────┘            └──────┘       └────────┘
  Conversion happens ONCE: at the service boundary.
  Never in the browser. Never with floating point.
```

---

## Decision 12: Services Share a Database (for now)

```
  CURRENT (Phase 2):                    FUTURE (Phase 3+):
  ┌──────────────┐ ┌──────────────┐    ┌──────────────┐ ┌──────────────┐
  │ payment-svc  │ │ ledger-svc   │    │ payment-svc  │ │ ledger-svc   │
  └──────┬───────┘ └──────┬───────┘    └──────┬───────┘ └──────┬───────┘
         │                │                    │                │
         ▼                ▼                    ▼                ▼
  ┌──────────────────────────────┐    ┌──────────────┐ ┌──────────────┐
  │     PostgreSQL (fincore)      │    │ payment-db   │ │ ledger-db    │
  │  payments | ledger tables     │    └──────────────┘ └──────────────┘
  └──────────────────────────────┘

  WHY SHARED FOR NOW?
  ├── Simpler to set up (one Docker container)
  ├── No distributed transaction headaches yet
  ├── Services already use separate tables (no conflicts)
  ├── They talk via HTTP, not direct SQL across schemas
  └── The CODE doesn't assume shared DB — it uses HTTP

  WHY SEPARATE LATER?
  ├── Independent scaling (ledger writes more than payments)
  ├── Independent deployments
  ├── Failure isolation (payment DB down ≠ ledger down)
  └── Phase 3 (Kafka) enables eventual consistency between them
```

---

## Decision 13: Testcontainers + Colima Workaround

```
  THE PROBLEM:
  ┌─────────────────────────────────────────────────┐
  │ Testcontainers starts Postgres inside Docker.    │
  │ Docker on this machine runs via Colima (not      │
  │ Docker Desktop).                                  │
  │                                                   │
  │ Colima runs a Linux VM. Port forwarding from      │
  │ the VM to macOS has a brief delay.                │
  │                                                   │
  │ Testcontainers: "container started!" (inside VM)  │
  │ Spring Boot: connects to localhost:32770           │
  │ macOS: "port not forwarded yet" → REFUSED 💀      │
  └─────────────────────────────────────────────────┘

  THE FIX:
  ┌─────────────────────────────────────────────────┐
  │ After Testcontainers says "started", we add:     │
  │                                                   │
  │ waitForPort("localhost", port, 30 seconds)        │
  │   → try Socket connect                           │
  │   → failed? sleep 200ms, retry                   │
  │   → success? continue to Spring Boot              │
  │                                                   │
  │ Also:                                             │
  │ DOCKER_HOST=~/.colima/default/docker.sock         │
  │ TESTCONTAINERS_RYUK_DISABLED=true                 │
  │ (Ryuk doesn't work reliably under Colima)         │
  └─────────────────────────────────────────────────┘
```

---

## Summary Table

| # | Decision | What we chose | Why |
|---|----------|--------------|-----|
| 1 | Repo structure | Monorepo | One PR, shared config, portfolio-appropriate |
| 2 | Accounting model | Double-entry | Can't lose money, audit trail, industry standard |
| 3 | Ledger mutability | Append-only | Full history, no accidental data loss, regulation |
| 4 | Balance check | App + DB trigger | Defense in depth, nothing bypasses the check |
| 5 | Balance creation | Eager (ADR-001) | Eliminates race condition on first posting |
| 6 | Payment status | State machine enum | Enforces valid transitions, prevents skipping steps |
| 7 | Retry safety | Idempotency key | Prevents double-charges, server-generated |
| 8 | Processor coupling | Strategy pattern | Swap implementations without changing service |
| 9 | API gateway | BFF pattern | One public endpoint, internal services stay private |
| 10 | Async UI | Polling | Simple, works everywhere, Phase 3-ready |
| 11 | Money format | Integer minor units | No floating point bugs, exact arithmetic |
| 12 | Database | Shared (for now) | Simple, code is already HTTP-separated |
| 13 | Test infra | Testcontainers + Colima fix | Real Postgres in tests, macOS compatible |
