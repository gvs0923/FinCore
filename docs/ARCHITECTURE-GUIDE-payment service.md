# FinCore Payment Service — Complete Architecture Guide

Everything we built, why we built it, and what to remember.

---

## THE BIG PICTURE

```
    YOU (Postman / curl)
         |
         | HTTP requests
         v
  +------------------+
  |   Spring Boot    |      <-- PaymentServiceApplication.java (the entry point)
  |   (port 9091)    |
  +------------------+
         |
         |  Layers inside the app:
         |
         v
  +------------------+
  |   API Layer      |      <-- Controller + DTOs + Exception Handler
  |   (api/ package) |          "Talks to the outside world"
  +------------------+
         |
         | calls
         v
  +------------------+
  |  Service Layer   |      <-- PaymentService (the orchestrator)
  |  (service/ pkg)  |          "The brain — decides what happens next"
  +------------------+
         |
         | calls (down)                    | calls (out)
         v                                 v
  +------------------+           +------------------+
  |  Repository Layer|           |  Client Layer    |
  |  (repository/)   |           |  (client/ pkg)   |
  |  "Talks to DB"   |           |  "Talks to other |
  +------------------+           |   services"      |
         |                       +------------------+
         | SQL via Hibernate           |              |
         v                            v              v
  +------------------+    +------------------+  +------------------+
  |   PostgreSQL     |    |  Ledger Service  |  | Mock Processor   |
  |   (fincore DB)   |    |  (port 9090)     |  | (in-process stub)|
  +------------------+    +------------------+  +------------------+
```

**How this differs from ledger-service:**
- Ledger-service is **self-contained** — it only talks to its own DB.
- Payment-service **orchestrates** — it talks to its DB, to ledger-service
  (HTTP), and to a payment processor (currently a stub). This makes it
  more complex: it has a `client/` package that ledger-service doesn't have.

---

## THE FOLDER STRUCTURE — WHAT LIVES WHERE

```
fincore/                              <-- Root project
├── build.gradle                      <-- PARENT build file (shared config)
├── settings.gradle                   <-- Declares: include 'payment-service'
├── docker-compose.yml                <-- Postgres + Redis containers
│
├── ledger-service/                   <-- The service we built in Phase 1
│
└── payment-service/                  <-- THIS MODULE (Phase 2)
    ├── build.gradle                  <-- Module-specific dependencies
    └── src/
        ├── main/
        │   ├── java/com/fincore/payment/
        │   │   ├── PaymentServiceApplication.java    -- ENTRY POINT
        │   │   ├── api/                              -- LAYER 1: HTTP
        │   │   │   ├── PaymentController.java
        │   │   │   ├── PaymentExceptionHandler.java
        │   │   │   ├── CreatePaymentRequest.java     -- Request DTO
        │   │   │   └── PaymentResponse.java          -- Response DTO
        │   │   ├── domain/                           -- LAYER 2: ENTITIES
        │   │   │   ├── Payment.java                  -- The core entity
        │   │   │   ├── PaymentAttempt.java            -- Attempt audit trail
        │   │   │   ├── PaymentStatus.java             -- State machine enum
        │   │   │   └── IdempotencyKey.java            -- Dedup entity
        │   │   ├── repository/                       -- LAYER 3: DATA ACCESS
        │   │   │   ├── PaymentRepository.java
        │   │   │   ├── PaymentAttemptRepository.java
        │   │   │   └── IdempotencyKeyRepository.java
        │   │   ├── client/                           -- LAYER 4: EXTERNAL CALLS
        │   │   │   ├── PaymentProcessor.java          -- Interface
        │   │   │   ├── StubPaymentProcessor.java      -- Fake implementation
        │   │   │   ├── ProcessorResult.java           -- Value object
        │   │   │   └── LedgerClient.java              -- HTTP client to ledger
        │   │   └── service/                          -- LAYER 5: ORCHESTRATION
        │   │       ├── PaymentService.java            -- THE ORCHESTRATOR
        │   │       └── PaymentNotFoundException.java
        │   └── resources/
        │       ├── application.properties            -- DB, port, Flyway, ledger URL
        │       └── db/migration/
        │           └── V3__create_payment_schema.sql  -- 3 tables
        └── test/
            └── java/com/fincore/payment/
                ├── TestcontainersConfiguration.java
                └── service/PaymentServiceIT.java      -- Integration tests
```

**Notice the new `client/` package.** Ledger-service didn't have this because
it doesn't call anyone. Payment-service has two external dependencies:
1. A payment processor (Stripe/Adyen in production, a stub for now)
2. Ledger-service (to record the financial event after capture)

---

## FILE-BY-FILE EXPLANATION

---

### 1. BUILD & CONFIG FILES

#### `settings.gradle` — "What modules does this project have?"

```groovy
rootProject.name = 'fincore'
include 'ledger-service'
include 'payment-service'     // <-- Added in Phase 2
include 'checkout-bff'        // <-- Added in Phase 2.5
```

**Why:** Each `include` tells Gradle "there's a subfolder with its own
`build.gradle`, treat it as a separate module." When you run
`gradle :payment-service:bootRun`, Gradle knows exactly which module to build.

---

#### `payment-service/build.gradle` — "What this module needs"

```groovy
plugins { id 'org.springframework.boot' }  // Applied here (not "apply false")

dependencies {
    // RUNTIME (same as ledger-service — same layered architecture):
    starter-actuator     → health checks (/actuator/health)
    starter-data-jpa     → Hibernate + Spring Data (talk to DB)
    starter-flyway       → auto-run SQL migrations on startup
    starter-validation   → @NotBlank, @Positive on DTOs
    starter-webmvc       → REST controllers, HTTP handling
    flyway-database-postgresql → Flyway Postgres dialect
    postgresql           → JDBC driver (runtimeOnly)

    // TEST (same as ledger-service):
    boot-testcontainers  → spin up real Postgres for tests
    testcontainers-postgresql → the Postgres container image
}
```

**Why is this identical to ledger-service's `build.gradle`?**
Both services follow the same architecture pattern: Spring Boot + JPA +
Flyway + REST. The difference isn't in the dependencies — it's in what
code uses them. Payment-service also uses `RestClient` (from `starter-webmvc`)
to call ledger-service over HTTP.

---

#### `application.properties` — "App configuration"

```properties
spring.application.name=payment-service

spring.datasource.url=jdbc:postgresql://localhost:5432/fincore
spring.datasource.username=fincore
spring.datasource.password=fincore

spring.jpa.hibernate.ddl-auto=validate
spring.jpa.open-in-view=false

spring.flyway.enabled=true
spring.flyway.table=payment_schema_history        # <-- NEW (see below)
spring.flyway.baseline-on-migrate=true            # <-- NEW (see below)

server.port=9091                                  # Different from ledger (9090)

fincore.ledger.base-url=http://localhost:9090      # Where ledger-service lives
```

**Three things that differ from ledger-service:**

1. **`server.port=9091`** — Two services can't share the same port. Ledger
   is on 9090, payment on 9091.

2. **`spring.flyway.table=payment_schema_history`** — Both services share
   the same Postgres database (`fincore`), but each manages different tables.
   Without this, Flyway would use the default `flyway_schema_history` table
   for both, and payment-service would see V1 + V2 (ledger's migrations)
   that it doesn't own, and refuse to start.

   ```
   Without separate tables:
     payment-service starts → checks flyway_schema_history
     → sees V1 (ledger's migration), V2 (ledger's migration)
     → "Detected applied migration not resolved locally!" → CRASH

   With separate tables:
     ledger-service  uses ledger_schema_history  → tracks V1, V2
     payment-service uses payment_schema_history → tracks V3
     Each service only sees its own migrations → no conflict
   ```

3. **`spring.flyway.baseline-on-migrate=true`** — When payment-service
   first creates `payment_schema_history`, the database already has tables
   (from ledger's V1/V2). Flyway refuses to migrate a "non-empty schema"
   without a history table. `baselineOnMigrate=true` tells it: "It's OK,
   those tables aren't mine. Create a baseline entry and proceed to run V3."

4. **`fincore.ledger.base-url`** — A custom property (not a Spring one).
   We read it with `@Value("${fincore.ledger.base-url}")` in `LedgerClient`
   to know where to send HTTP requests. This is how services discover each
   other without hardcoding URLs in Java code.

---

### 2. SQL MIGRATION — "The Database Blueprint"

#### `V3__create_payment_schema.sql` — The 3 tables

```
  +---------------------+
  |  idempotency_keys   |          "Have I seen this request before?"
  |---------------------|
  | key_value      (PK) |  ← The client-supplied key string
  | payment_id     (FK) |  ← NULL until payment created, then linked
  | response_body       |  ← Cached JSON response for replay
  | created_at          |
  | expires_at          |  ← Auto-set to 24 hours from creation
  +---------------------+
         |
         |  FK (payment references its key)
         v
  +---------------------+
  |     payments        |          "The core payment record"
  |---------------------|
  | id             (PK) |  ← UUID, auto-generated
  | idempotency_key(UQ) |  ← FK → idempotency_keys + UNIQUE
  | merchant_ref        |  ← The merchant's order ID
  | amount     (BIGINT) |  ← Minor units (cents): 5000 = $50.00
  | currency    (3 chr) |  ← "USD", "EUR", etc.
  | status     (32 chr) |  ← CREATED, AUTHORIZED, CAPTURED, etc.
  | decline_reason      |  ← NULL on success, reason string on decline
  | card_brand          |  ← "VISA", "MASTERCARD" (display only)
  | card_last4          |  ← "4242" (display only — NEVER full PAN)
  | ledger_ref          |  ← Reference to the ledger transaction
  | created_at          |
  | updated_at          |
  +---------------------+
         |
         |  FK (attempts reference a payment)
         v
  +---------------------+
  |  payment_attempts   |          "Audit trail of processor calls"
  |---------------------|
  | id             (PK) |
  | payment_id     (FK) |  ← Which payment this attempt belongs to
  | attempt_number      |  ← 1 = authorize, 2 = capture, etc.
  | status              |  ← AUTHORIZED, DECLINED, CAPTURED, etc.
  | processor_ref       |  ← External reference from the processor
  | decline_reason      |  ← Why it was declined (if it was)
  | created_at          |
  +---------------------+
```

**Key design decisions:**

1. **`amount` is BIGINT, not DECIMAL** — Money is stored in minor units
   (cents). `5000` means $50.00. This avoids floating-point rounding errors
   in application code. The ledger uses `NUMERIC(19,4)` because it's the
   accounting source of truth; payments use integers because they're the
   API/business layer.

   ```
   Why minor units?
     float:   0.1 + 0.2 = 0.30000000000000004   ← WRONG
     integer: 10 + 20 = 30                       ← CORRECT (just divide by 100 for display)
   ```

2. **`card_last4` and `card_brand` only** — We NEVER store full card numbers
   (PANs). Not in the DB, not in logs, not in error messages. This is a
   fundamental PCI compliance rule. We only store enough for display:
   "VISA ending in 4242."

3. **`idempotency_keys` is a SEPARATE table** — Not a column on `payments`.
   This is because the key is created BEFORE the payment exists (step 1 of
   processing). `payment_id` starts as NULL and gets filled in once the
   payment is created.

4. **`payment_attempts` as an audit trail** — Every call to the processor
   gets recorded. If authorize succeeds but capture fails, you can see both
   attempts. This is essential for debugging production payment issues:
   "Why was this customer charged?" → "Here's the full attempt history."

---

### 3. DOMAIN ENTITIES — "Java classes that map to DB tables"

---

#### `PaymentStatus.java` — The State Machine

This is the most important concept in payment-service that didn't exist
in ledger-service.

```
What is a state machine?
┌──────────────────────────────────────────────────────────────┐
│ A set of STATES (statuses) and RULES about which state      │
│ can move to which other state (transitions). A payment      │
│ can't jump from CREATED directly to SETTLED — it must       │
│ go through AUTHORIZED and CAPTURED first.                   │
│                                                              │
│ This prevents impossible situations like:                    │
│   - Settling a payment that was never captured               │
│   - Capturing a payment that was declined                    │
│   - Declining a payment that's already settled               │
└──────────────────────────────────────────────────────────────┘

The happy path:

    CREATED ──→ AUTHORIZED ──→ CAPTURED ──→ SETTLED
       │              │             │
       │              │             └── (capture fails) → CAPTURE_FAILED ⊗
       │              │
       │              └── (card declined) → DECLINED ⊗
       │
       └── (validation fails, e.g. invalid card) → FAILED ⊗

    ⊗ = terminal state (no more transitions allowed)
```

**How it works in code:**

```java
public enum PaymentStatus {
    CREATED,
    AUTHORIZED,
    DECLINED,
    CAPTURED,
    CAPTURE_FAILED,
    SETTLED,
    FAILED;

    // This map IS the state machine. It defines every legal transition.
    private static final Map<PaymentStatus, Set<PaymentStatus>> TRANSITIONS = Map.of(
        CREATED,        Set.of(AUTHORIZED, DECLINED, FAILED),
        AUTHORIZED,     Set.of(CAPTURED, CAPTURE_FAILED),
        CAPTURED,       Set.of(SETTLED),
        DECLINED,       Set.of(),       // terminal — empty set
        CAPTURE_FAILED, Set.of(),       // terminal
        SETTLED,        Set.of(),       // terminal
        FAILED,         Set.of()        // terminal
    );

    public PaymentStatus transitionTo(PaymentStatus target) {
        if (!TRANSITIONS.getOrDefault(this, Set.of()).contains(target)) {
            throw new IllegalStateException(
                "Invalid payment transition: " + this + " → " + target);
        }
        return target;
    }
}
```

**Why an enum-based state machine instead of a library?**
┌──────────────────────────────────────────────────────────────┐
│ State machine libraries (Spring State Machine, etc.) add     │
│ complexity: XML/Java config, listeners, context objects.     │
│ For a simple linear flow with clear failure branches, an     │
│ enum + Map is:                                               │
│   - Easy to read (the TRANSITIONS map IS the diagram)        │
│   - Easy to test (just call transitionTo())                  │
│   - Zero external dependencies                               │
│   - Self-documenting (the code IS the spec)                  │
│                                                              │
│ Use a library when you have parallel states, guards with     │
│ complex conditions, or event-driven async transitions.       │
│ For "CREATED → AUTHORIZED → CAPTURED", an enum is enough.   │
└──────────────────────────────────────────────────────────────┘

**`isTerminal()`** — Returns true if this status has no outgoing transitions.
Used to check: "Is this payment done?" A payment in CAPTURED can still move
to SETTLED. A payment in DECLINED is done forever.

---

#### `Payment.java` — The Core Entity

```
@Entity
@Table(name = "payments")
public class Payment {

    @Id @GeneratedValue
    private UUID id;                    ← Auto-generated primary key

    @Column(unique = true)
    private String idempotencyKey;      ← Links to idempotency_keys table
                                          UNIQUE = one payment per key

    private String merchantRef;         ← "ORDER-001" — the merchant's order ID
    private long amount;                ← 5000 = $50.00 (minor units)
    private String currency;            ← "USD"

    @Enumerated(EnumType.STRING)
    private PaymentStatus status        ← Stored as text: 'CREATED', not 0
            = PaymentStatus.CREATED;      Defaults to CREATED on construction

    private String declineReason;       ← NULL on success
    private String cardBrand;           ← "VISA" (display only)
    private String cardLast4;           ← "4242" (display only)
    private String ledgerRef;           ← "payment:uuid" — links to ledger transaction

    @CreationTimestamp
    private OffsetDateTime createdAt;   ← Auto-set by Hibernate on INSERT

    private OffsetDateTime updatedAt;   ← Manually set on every status change
}
```

**The transition methods — why not just setStatus()?**

```java
// BAD: anyone can set any status, no rules enforced
payment.setStatus(PaymentStatus.SETTLED);  // even if it's CREATED!

// GOOD: transition goes through the state machine guard
payment.transitionTo(PaymentStatus.AUTHORIZED);  // checks TRANSITIONS map
payment.markDeclined("generic_decline");          // sets reason + transitions
payment.markCaptured("payment:abc123");           // sets ledgerRef + transitions
payment.markFailed("invalid_card");               // sets reason + transitions
```

```
transitionTo(newStatus):
    1. Ask the current status: "Can I go to newStatus?"
       → this.status.transitionTo(newStatus) checks the TRANSITIONS map
    2. If not allowed → IllegalStateException (409 Conflict at the API layer)
    3. If allowed → update status AND updatedAt timestamp

markDeclined(reason):
    transitionTo(DECLINED) + set declineReason

markCaptured(ledgerRef):
    transitionTo(CAPTURED) + set ledgerRef

markFailed(reason):
    transitionTo(FAILED) + set declineReason
```

**Why `@CreationTimestamp` for `createdAt` but manual `updatedAt`?**
`createdAt` only needs to be set once (on INSERT). Hibernate's
`@CreationTimestamp` does that automatically. But `updatedAt` should
change on every status transition, not every Hibernate flush, so we
control it explicitly in `transitionTo()`.

---

#### `PaymentAttempt.java` — The Audit Trail

```
@Entity
@Table(name = "payment_attempts")
public class PaymentAttempt {

    @Id @GeneratedValue
    private UUID id;

    @ManyToOne(optional = false)         ← "Many attempts belong to one payment"
    @JoinColumn(name = "payment_id")       Hibernate creates the FK automatically
    private Payment payment;

    private int attemptNumber;           ← 1 = authorize, 2 = capture, etc.
    private String status;               ← "AUTHORIZED", "DECLINED", etc.
    private String processorRef;         ← "proc_auth_abc123" from the processor
    private String declineReason;        ← NULL on success

    @CreationTimestamp
    private OffsetDateTime createdAt;
}
```

**Why is `status` a String, not a PaymentStatus enum?**
This is the processor's response status, not the payment's lifecycle
status. The processor might return values like "AUTHORIZED", "DECLINED",
"ERROR", "TIMEOUT" — which don't all map to `PaymentStatus`. Using a
String keeps this flexible.

**Why record attempts at all?**
```
Scenario: Customer says "I was charged but didn't get my order"

Without attempts:
    You see: payment status = DECLINED. That's all you know.

With attempts:
    Attempt 1: AUTHORIZED (proc_auth_abc) → card was valid
    Attempt 2: CAPTURED (proc_cap_xyz)    → money was taken
    → You can trace exactly what happened, when, and what the
      processor said. Essential for customer support and debugging.
```

---

#### `IdempotencyKey.java` — Preventing Double Charges

```
@Entity
@Table(name = "idempotency_keys")
public class IdempotencyKey {

    @Id
    @Column(name = "key_value")
    private String keyValue;            ← The string the client sends as a header

    private UUID paymentId;             ← NULL at first, set when payment is created
    private String responseBody;        ← Cached response for replay (reserved)

    @CreationTimestamp
    private OffsetDateTime createdAt;
    private OffsetDateTime expiresAt;   ← 24 hours from creation

    public IdempotencyKey(String keyValue) {
        this.keyValue = keyValue;
        this.expiresAt = OffsetDateTime.now().plusHours(24);
    }

    public void linkPayment(UUID paymentId, String responseBody) {
        this.paymentId = paymentId;
        this.responseBody = responseBody;
    }

    public boolean hasPayment() {
        return paymentId != null;
    }
}
```

**What is idempotency and why does it matter?**

```
┌──────────────────────────────────────────────────────────────┐
│ IDEMPOTENCY: "Doing the same thing twice has the same       │
│ result as doing it once."                                    │
│                                                              │
│ Problem without idempotency:                                 │
│   User clicks "Pay" → network timeout → user clicks again   │
│   → TWO payments created → customer charged TWICE           │
│                                                              │
│ Solution with idempotency:                                   │
│   User clicks "Pay" → client sends Idempotency-Key: "abc"   │
│   → network timeout → user clicks again → same key "abc"    │
│   → server sees "abc" already exists with a payment          │
│   → returns the EXISTING payment, doesn't create a new one   │
│   → customer charged ONCE                                    │
└──────────────────────────────────────────────────────────────┘

How the key lifecycle works:

    Request 1: Idempotency-Key: "abc"
        → key "abc" doesn't exist → create IdempotencyKey(paymentId=NULL)
        → create Payment → link key to payment → return response

    Request 2: Idempotency-Key: "abc" (retry)
        → key "abc" exists AND hasPayment() == true
        → look up the existing payment by paymentId
        → return the same response → NO second charge

    Request 3: Idempotency-Key: "xyz" (different key)
        → key "xyz" doesn't exist → NEW payment created
```

**Why `@Id` on `keyValue` instead of auto-generated UUID?**
The key IS the identifier. It's a natural key chosen by the client
(e.g., the checkout session ID). There's no need for a surrogate UUID.

**Why `expiresAt`?** Idempotency keys don't need to live forever.
After 24 hours, the same key value can be reused. (Cleanup not yet
implemented — that's a Phase 3+ concern.)

---

### 4. REPOSITORIES — "Talk to the database"

Same pattern as ledger-service: declare interfaces, Spring generates
the implementation at runtime.

#### `PaymentRepository`

```java
public interface PaymentRepository extends JpaRepository<Payment, UUID> {
    Optional<Payment> findByIdempotencyKey(String idempotencyKey);
}
//                        ↑
//  Spring generates: SELECT * FROM payments WHERE idempotency_key = ?
//  Used by: tests (verify one payment per key)
```

#### `PaymentAttemptRepository`

```java
public interface PaymentAttemptRepository extends JpaRepository<PaymentAttempt, UUID> {
    List<PaymentAttempt> findByPaymentIdOrderByAttemptNumberAsc(UUID paymentId);
}
//                            ↑                    ↑
//  Spring generates: SELECT * FROM payment_attempts
//                    WHERE payment_id = ?
//                    ORDER BY attempt_number ASC
//  Used by: tests (verify the right number and order of attempts)
```

#### `IdempotencyKeyRepository`

```java
public interface IdempotencyKeyRepository extends JpaRepository<IdempotencyKey, String> {
}
//  No custom methods needed.
//  Built-in findById(String) is enough — the key value IS the ID.
//  Used by: PaymentService for idempotency checks
```

**Why no custom locking like ledger-service?**
Ledger-service needs `@Lock(PESSIMISTIC_WRITE)` on balance reads because
multiple transactions can update the same balance row concurrently.
Payment-service doesn't have this problem — each payment is its own row
and only one request processes it at a time (thanks to idempotency).

---

### 5. CLIENT LAYER — "Talking to External Services"

**This entire layer is NEW in Phase 2.** Ledger-service doesn't have it
because it doesn't call anyone. Payment-service calls two things:
1. A payment processor (authorize + capture the card)
2. Ledger-service (record the financial event)

---

#### `PaymentProcessor.java` — The Interface

```java
public interface PaymentProcessor {
    ProcessorResult authorize(String cardNumber, long amount, String currency);
    ProcessorResult capture(String processorRef);
}
```

**Why an interface?**
```
┌──────────────────────────────────────────────────────────────┐
│ DEPENDENCY INVERSION PRINCIPLE                               │
│                                                              │
│ PaymentService depends on the INTERFACE, not the concrete    │
│ implementation. This means:                                  │
│                                                              │
│   Development:  StubPaymentProcessor (fake, in-memory)       │
│   Production:   StripePaymentProcessor (real API calls)      │
│   Testing:      MockPaymentProcessor (Mockito mock)          │
│                                                              │
│ You can swap implementations WITHOUT changing PaymentService │
│ AT ALL. Spring injects whatever @Component implements the    │
│ interface.                                                   │
│                                                              │
│ This is the SAME pattern as JpaRepository — you declare an   │
│ interface, something else provides the implementation.       │
└──────────────────────────────────────────────────────────────┘
```

---

#### `ProcessorResult.java` — The Return Value

```java
public record ProcessorResult(
    boolean success,
    String processorRef,        // e.g. "proc_auth_abc123"
    String declineReason        // e.g. "generic_decline" or null
) {
    // Factory methods for readability:
    public static ProcessorResult approved(String processorRef) {
        return new ProcessorResult(true, processorRef, null);
    }

    public static ProcessorResult declined(String reason) {
        return new ProcessorResult(false, null, reason);
    }
}
```

**Why a record?** Same as DTOs — immutable data carrier. `record` gives
you constructor, getters, `equals()`, `hashCode()`, and `toString()` for free.

**Why factory methods (`approved()`, `declined()`) instead of constructors?**
Readability:
```java
// Hard to read — what do true, "ref123", null mean?
new ProcessorResult(true, "ref123", null)

// Easy to read — obviously an approval
ProcessorResult.approved("ref123")
```

---

#### `StubPaymentProcessor.java` — The Fake Implementation

```java
@Component      // ← Spring picks this up as the PaymentProcessor implementation
public class StubPaymentProcessor implements PaymentProcessor {

    private static final String APPROVE_PAN = "4242424242424242";
    private static final String DECLINE_PAN = "4000000000000002";

    @Override
    public ProcessorResult authorize(String cardNumber, long amount, String currency) {
        String stripped = cardNumber.replaceAll("\\s+", "");  // Remove spaces

        if (APPROVE_PAN.equals(stripped)) {
            return ProcessorResult.approved("proc_auth_" + UUID.randomUUID());
        }
        if (DECLINE_PAN.equals(stripped)) {
            return ProcessorResult.declined("generic_decline");
        }
        return ProcessorResult.declined("invalid_card");  // Anything else = invalid
    }

    @Override
    public ProcessorResult capture(String processorRef) {
        return ProcessorResult.approved("proc_cap_" + UUID.randomUUID());
        // Capture always succeeds in the stub (real processors can fail here too)
    }
}
```

**The test card numbers (industry standard):**
```
    Card Number            | Behavior
    ───────────────────────┼──────────────────
    4242 4242 4242 4242    | Always approved
    4000 0000 0000 0002    | Always declined ("generic_decline")
    anything else          | Declined ("invalid_card")

    These are the same test PANs that Stripe uses.
    No real card data is ever processed — zero PCI scope.
```

**Why `UUID.randomUUID()` in the processorRef?**
Real processors return unique reference IDs (like Stripe's `ch_abc123`).
The stub simulates this with a UUID so the rest of the code can treat
it like a real reference.

---

#### `LedgerClient.java` — Calling Ledger-Service over HTTP

```java
@Component
public class LedgerClient {

    private final RestClient restClient;

    // @Value reads from application.properties:
    //   fincore.ledger.base-url=http://localhost:9090
    public LedgerClient(@Value("${fincore.ledger.base-url}") String baseUrl) {
        this.restClient = RestClient.builder()
                .baseUrl(baseUrl)
                .build();
    }

    public void postCapture(String paymentId, long amountMinorUnits, String currency) {
        // Convert cents to decimal: 5000 → 50.00
        BigDecimal amount = BigDecimal.valueOf(amountMinorUnits, 2);

        Map<String, Object> body = Map.of(
            "reference", "payment:" + paymentId,
            "description", "Payment capture " + paymentId,
            "lines", List.of(
                Map.of("accountRef", "ASSET:PROCESSOR_CLEARING",
                       "entryType", "DEBIT",
                       "amount", amount),
                Map.of("accountRef", "LIABILITY:MERCHANT_RECEIVABLE",
                       "entryType", "CREDIT",
                       "amount", amount)
            )
        );

        restClient.post()
                .uri("/v1/transactions")
                .contentType(MediaType.APPLICATION_JSON)
                .body(body)
                .retrieve()
                .toBodilessEntity();
    }
}
```

**This is SERVICE-TO-SERVICE communication.** Here's what's happening:

```
┌──────────────────────────────────────────────────────────────┐
│                                                              │
│  payment-service                   ledger-service            │
│  (port 9091)                       (port 9090)               │
│                                                              │
│  LedgerClient.postCapture()                                  │
│       │                                                      │
│       │  POST http://localhost:9090/v1/transactions           │
│       │  {                                                   │
│       │    "reference": "payment:uuid",                      │
│       │    "lines": [                                        │
│       │      { "accountRef": "ASSET:PROCESSOR_CLEARING",     │
│       │        "entryType": "DEBIT", "amount": 50.00 },     │
│       │      { "accountRef": "LIABILITY:MERCHANT_RECEIVABLE",│
│       │        "entryType": "CREDIT", "amount": 50.00 }     │
│       │    ]                                                 │
│       │  }                                                   │
│       │                                                      │
│       └──────────────→ LedgerController receives it          │
│                        LedgerService posts the transaction   │
│                        Both account balances update           │
│                                                              │
└──────────────────────────────────────────────────────────────┘
```

**The accounting entry — what does it mean?**

```
When a card payment is captured, money flows from the processor to the
merchant. In double-entry terms:

    DEBIT  ASSET:PROCESSOR_CLEARING     ← Money coming IN from the processor
    CREDIT LIABILITY:MERCHANT_RECEIVABLE ← Money we OWE to the merchant

    Remember from ledger-service:
        ASSET accounts:     DEBIT = increase balance
        LIABILITY accounts: CREDIT = increase balance

    So both balances go UP by the payment amount — money arrived from
    the processor, and we owe it to the merchant.
```

**Why `BigDecimal.valueOf(amountMinorUnits, 2)`?**
This converts cents to dollars with exact decimal precision:
```java
BigDecimal.valueOf(5000, 2)  →  50.00  (not 50.0000000001)
//                      ↑ scale of 2 = two decimal places
```
The `2` is the scale — number of digits after the decimal point.
`valueOf(long, int)` creates the BigDecimal as `5000 / 10^2 = 50.00`.

**Why `"reference": "payment:" + paymentId`?**
The ledger's `reference` field is unique. Using the payment ID as the
reference means:
1. The same payment can't post twice (ledger returns 409)
2. You can trace from ledger transaction back to the payment that caused it
3. The idempotency chain is: `Idempotency-Key → Payment → Ledger Reference`

**Why `RestClient` (not `RestTemplate` or `WebClient`)?**
`RestClient` is Spring's modern HTTP client (Spring 6.1+). It has a
fluent builder API, is synchronous (unlike `WebClient` which is reactive),
and is the recommended replacement for `RestTemplate`.

---

### 6. THE SERVICE LAYER — "The Orchestrator"

#### `PaymentService.java` — THE CORE

This is the most complex class in the project. It orchestrates a five-step
payment flow:

```
processPayment(idempotencyKey, merchantRef, amount, currency,
               cardNumber, cardBrand, cardLast4):

    ┌─────────────────────────────────────────────┐
    │  STEP 1: IDEMPOTENCY CHECK                  │
    │                                              │
    │  Look up the key in idempotency_keys table:  │
    │                                              │
    │  Key exists AND has a payment?               │
    │    YES → return existing payment (DONE)       │
    │    NO  → continue to step 2                  │
    │                                              │
    │  Key doesn't exist?                          │
    │    → Create new IdempotencyKey(paymentId=NULL)│
    │    → Continue to step 2                      │
    └─────────────────────────────────────────────┘
               │
               v
    ┌─────────────────────────────────────────────┐
    │  STEP 2: CREATE PAYMENT                     │
    │                                              │
    │  Save new Payment entity to DB               │
    │  (status starts as CREATED)                  │
    │                                              │
    │  Link the IdempotencyKey to this payment:    │
    │  iKey.linkPayment(payment.getId(), null)      │
    │                                              │
    │  NOW the key has a paymentId, so any retry   │
    │  will hit the "return existing" path above    │
    └─────────────────────────────────────────────┘
               │
               v
    ┌─────────────────────────────────────────────┐
    │  STEP 3: AUTHORIZE                          │
    │                                              │
    │  Call paymentProcessor.authorize(card, amt)   │
    │  Record a PaymentAttempt (attempt #1)         │
    │                                              │
    │  Processor approved?                         │
    │    YES → payment.transitionTo(AUTHORIZED)     │
    │    NO  → payment.markDeclined(reason)         │
    │         → return payment (DONE — declined)    │
    └─────────────────────────────────────────────┘
               │ (approved)
               v
    ┌─────────────────────────────────────────────┐
    │  STEP 4: CAPTURE                            │
    │                                              │
    │  Call paymentProcessor.capture(processorRef)  │
    │  Record a PaymentAttempt (attempt #2)         │
    │                                              │
    │  Capture succeeded?                          │
    │    YES → continue to step 5                  │
    │    NO  → transitionTo(CAPTURE_FAILED)         │
    │         → return payment (DONE — failed)      │
    └─────────────────────────────────────────────┘
               │ (captured)
               v
    ┌─────────────────────────────────────────────┐
    │  STEP 5: POST TO LEDGER                     │
    │                                              │
    │  ledgerClient.postCapture(paymentId, amount)  │
    │    → HTTP POST to ledger-service              │
    │    → Creates balanced journal entries:         │
    │      DEBIT  ASSET:PROCESSOR_CLEARING          │
    │      CREDIT LIABILITY:MERCHANT_RECEIVABLE     │
    │                                              │
    │  payment.markCaptured("payment:" + id)        │
    │  return payment (DONE — success!)             │
    │                                              │
    │  If ledger call FAILS:                        │
    │    → Log error for reconciliation             │
    │    → Still mark CAPTURED (money was taken)     │
    │    → Ledger posting retried later (Phase 3)   │
    └─────────────────────────────────────────────┘
```

**The `@Transactional` annotation:**

```
┌──────────────────────────────────────────────────────────────┐
│ Everything in processPayment() runs in ONE database          │
│ transaction. If the DB save fails at any point, EVERYTHING   │
│ rolls back: the payment, the idempotency key link, and       │
│ the attempt records.                                         │
│                                                              │
│ BUT WAIT — the processor call is NOT in the DB transaction!  │
│ HTTP calls can't be rolled back. If the processor takes the  │
│ money but our DB commit fails, we have a problem.            │
│                                                              │
│ This is the classic "dual write" problem. Right now it's a   │
│ known limitation. Phase 3 solves it with the outbox pattern: │
│   1. Save payment + outbox event in ONE DB transaction       │
│   2. A separate process reads the outbox and calls the       │
│      processor/ledger                                        │
│   3. If the process crashes, it retries from the outbox      │
│                                                              │
│ For now, the risk is accepted: the stub processor never      │
│ fails, and ledger posting failures are logged for manual     │
│ reconciliation.                                              │
└──────────────────────────────────────────────────────────────┘
```

**Why does ledger failure NOT stop the payment?**

```java
try {
    ledgerClient.postCapture(payment.getId().toString(), amount, currency);
    payment.markCaptured(ledgerRef);
} catch (Exception e) {
    log.error("Ledger posting failed for payment {} — needs reconciliation",
              payment.getId(), e);
    payment.markCaptured(ledgerRef);   // Still CAPTURED — the money was taken!
}
```

```
┌──────────────────────────────────────────────────────────────┐
│ The processor already captured the money. The customer has    │
│ been charged. If the ledger is down, we can't UN-charge      │
│ them. So we:                                                 │
│                                                              │
│   1. Mark the payment as CAPTURED (truth: money was taken)   │
│   2. Log the error (so operations can investigate)           │
│   3. Retry the ledger posting later (Phase 3 outbox)         │
│                                                              │
│ The WRONG thing would be to mark it as FAILED — the          │
│ customer WAS charged, the merchant IS owed money. The        │
│ ledger just doesn't know about it yet.                       │
│                                                              │
│ In accounting: the PAYMENT is the source of truth here.      │
│ The ledger is the JOURNAL. If the journal is behind, you     │
│ reconcile — you don't pretend the payment didn't happen.     │
└──────────────────────────────────────────────────────────────┘
```

---

#### `PaymentNotFoundException.java` — Custom Exception

```java
public class PaymentNotFoundException extends RuntimeException {
    public PaymentNotFoundException(UUID paymentId) {
        super("Payment not found: " + paymentId);
    }
}
```

Same pattern as ledger-service's `AccountNotFoundException`. Thrown by
`getPayment()` when a UUID doesn't match any payment. The exception
handler translates it to HTTP 404.

---

### 7. API LAYER — "The HTTP Surface"

#### `PaymentController.java` — The Entry Point

```java
@RestController
@RequestMapping("/v1/payments")
public class PaymentController {

    private final PaymentService paymentService;

    // --- POST /v1/payments ---
    // Creates (and processes) a new payment
    @PostMapping
    @ResponseStatus(HttpStatus.CREATED)    // Returns 201, not 200
    public PaymentResponse createPayment(
            @RequestHeader("Idempotency-Key") String idempotencyKey,    // FROM HEADER
            @Valid @RequestBody CreatePaymentRequest request) {         // FROM BODY

        Payment payment = paymentService.processPayment(
                idempotencyKey,
                request.merchantRef(),
                request.amount(),
                request.currency(),
                request.cardNumber(),
                request.cardBrand(),
                request.cardLast4()
        );

        return PaymentResponse.from(payment);
    }

    // --- GET /v1/payments/{paymentId} ---
    // Look up a payment by ID
    @GetMapping("/{paymentId}")
    public PaymentResponse getPayment(@PathVariable UUID paymentId) {
        return PaymentResponse.from(paymentService.getPayment(paymentId));
    }
}
```

**Why is `Idempotency-Key` a HEADER, not in the body?**

```
┌──────────────────────────────────────────────────────────────┐
│ The idempotency key is METADATA about the request, not       │
│ business data. It's like saying "treat this as the same      │
│ request as before."                                          │
│                                                              │
│ HTTP convention:                                             │
│   Body   = WHAT you want to do ("charge $50 to this card")   │
│   Headers = HOW to process it ("this is a retry, key=abc")   │
│                                                              │
│ This is the same pattern as:                                 │
│   Content-Type header (not in body)                          │
│   Authorization header (not in body)                         │
│   If-None-Match header for caching (not in body)             │
│                                                              │
│ Stripe, PayPal, and every major payment API uses headers     │
│ for idempotency keys.                                        │
└──────────────────────────────────────────────────────────────┘
```

---

#### `CreatePaymentRequest.java` — The Request DTO

```java
public record CreatePaymentRequest(
    @NotBlank String merchantRef,                      // "ORDER-001"
    @Positive long amount,                             // 5000 (cents)
    @NotBlank @Size(min = 3, max = 3) String currency, // "USD"
    @NotBlank String cardNumber,                       // "4242424242424242"
    @NotBlank String cardBrand,                        // "VISA"
    @NotBlank @Size(min = 4, max = 4) String cardLast4 // "4242"
) {}
```

**Validation annotations:**
```
@NotBlank        → can't be null, empty, or whitespace
@Positive        → must be > 0 (no zero or negative payments)
@Size(min=3,max=3) → exactly 3 characters (ISO currency code)
@Size(min=4,max=4) → exactly 4 characters (last 4 digits)

If any validation fails → Spring returns 400 Bad Request BEFORE
your controller code even runs. You don't need to check manually.
```

**Why does the request include `cardNumber` AND `cardLast4`?**
```
┌──────────────────────────────────────────────────────────────┐
│ cardNumber is used ONLY for the processor call (authorize).  │
│ It is NEVER saved to the database.                           │
│                                                              │
│ cardLast4 is saved for display purposes ("VISA ending 4242") │
│                                                              │
│ The full card number exists only in memory, for the duration │
│ of the request, and is garbage collected. It never hits the  │
│ DB, logs, or error messages.                                 │
│                                                              │
│ In Phase 2.5, the BFF will extract last4 from the card       │
│ number so the frontend doesn't even need to send it          │
│ separately. For now, the caller provides both.               │
└──────────────────────────────────────────────────────────────┘
```

---

#### `PaymentResponse.java` — The Response DTO

```java
public record PaymentResponse(
    UUID id,
    String merchantRef,
    long amount,
    String currency,
    String status,          // "CREATED", "CAPTURED", "DECLINED", etc.
    String declineReason,   // null on success
    String cardBrand,       // "VISA"
    String cardLast4,       // "4242"
    OffsetDateTime createdAt
) {
    public static PaymentResponse from(Payment p) {
        return new PaymentResponse(
            p.getId(), p.getMerchantRef(), p.getAmount(),
            p.getCurrency(), p.getStatus().name(),
            p.getDeclineReason(), p.getCardBrand(),
            p.getCardLast4(), p.getCreatedAt()
        );
    }
}
```

**What's NOT in the response:**
- `cardNumber` — NEVER exposed
- `idempotencyKey` — internal, not useful to the caller
- `ledgerRef` — internal cross-reference, not for external consumers
- `updatedAt` — internal bookkeeping

**The `from()` factory method** converts a domain entity to a DTO. This
is the same pattern as ledger-service. The entity never leaks through
the API boundary.

---

#### `PaymentExceptionHandler.java` — Error Translation

```java
@RestControllerAdvice
public class PaymentExceptionHandler {

    @ExceptionHandler(PaymentNotFoundException.class)
    public ProblemDetail handleNotFound(PaymentNotFoundException ex) {
        return ProblemDetail.forStatusAndDetail(HttpStatus.NOT_FOUND, ex.getMessage());
    }
    // → 404: {"status":404, "detail":"Payment not found: abc-123"}

    @ExceptionHandler(IllegalStateException.class)
    public ProblemDetail handleConflict(IllegalStateException ex) {
        return ProblemDetail.forStatusAndDetail(HttpStatus.CONFLICT, ex.getMessage());
    }
    // → 409: {"status":409, "detail":"Invalid payment transition: DECLINED → CAPTURED"}

    @ExceptionHandler(IllegalArgumentException.class)
    public ProblemDetail handleBadRequest(IllegalArgumentException ex) {
        return ProblemDetail.forStatusAndDetail(HttpStatus.BAD_REQUEST, ex.getMessage());
    }
    // → 400: {"status":400, "detail":"..."}
}
```

Same pattern as ledger-service's `LedgerExceptionHandler`. Uses RFC 9457
`ProblemDetail` for standardized error responses.

---

### 8. TESTS — "Proving It Works"

#### `TestcontainersConfiguration.java` — Real Database for Tests

```java
@TestConfiguration(proxyBeanMethods = false)
public class TestcontainersConfiguration {

    @Bean
    @ServiceConnection
    PostgreSQLContainer postgresContainer() {
        PostgreSQLContainer container = new PostgreSQLContainer("postgres:15-alpine")
            .waitingFor(Wait.forLogMessage(".*ready to accept connections.*", 2))
            .withStartupTimeout(Duration.ofSeconds(120));
        container.start();
        // Colima workaround: wait for the port to be reachable on the host
        waitForPort("localhost", container.getFirstMappedPort(), Duration.ofSeconds(30));
        return container;
    }
}
```

Same pattern as ledger-service. Spins up a real Postgres in Docker for
tests. `@ServiceConnection` auto-configures the datasource URL — no need
to set `spring.datasource.url` in test properties.

The `waitForPort()` workaround is for Colima (the Docker runtime we use
on macOS). Sometimes the container is "running" but the port isn't
forwarded yet. This polls until the port is reachable.

---

#### `PaymentServiceIT.java` — Integration Tests

```
@Import(TestcontainersConfiguration.class)
@SpringBootTest
class PaymentServiceIT {

    @MockitoBean
    private LedgerClient ledgerClient;      ← Mocked! (see below)

    Test 1: successfulPayment_isCaptured
        Card: 4242... → approved → CAPTURED
        Verify: status, amount, currency, brand, last4, ledgerRef
        Verify: 2 attempts recorded (authorize + capture)
        Verify: attempts have correct processorRef prefixes

    Test 2: declinedCard_isDeclined
        Card: 4000...0002 → declined → DECLINED
        Verify: status=DECLINED, declineReason="generic_decline"
        Verify: ledgerRef is null (no ledger entry for declined payments)
        Verify: 1 attempt recorded (only the declined auth)

    Test 3: invalidCard_isDeclined
        Card: 1111...1111 → invalid → DECLINED
        Verify: status=DECLINED, declineReason="invalid_card"

    Test 4: sameIdempotencyKey_returnsSamePayment
        Send key "abc" twice → both return the SAME payment ID
        Verify: only one payment exists for that key
        THIS IS THE IDEMPOTENCY TEST — the most important one!

    Test 5: getPayment_returnsExistingPayment
        Create a payment → getPayment(id) → same payment returned

    Test 6: getPayment_nonExistent_throws
        getPayment(random UUID) → PaymentNotFoundException
}
```

**Why is `LedgerClient` mocked (`@MockitoBean`)?**

```
┌──────────────────────────────────────────────────────────────┐
│ LedgerClient makes HTTP calls to ledger-service.             │
│ Ledger-service is NOT running during tests.                  │
│                                                              │
│ @MockitoBean replaces the real LedgerClient with a mock:     │
│   - void methods (like postCapture) do nothing by default    │
│   - No HTTP calls are made                                   │
│   - The test focuses ONLY on payment-service logic           │
│                                                              │
│ This is intentional — we test service boundaries separately: │
│   - PaymentServiceIT: tests payment logic (mock the ledger)  │
│   - LedgerServiceIT:  tests ledger logic (mock nothing)      │
│   - End-to-end tests: test both together (Phase 2.5)         │
│                                                              │
│ Compare: StubPaymentProcessor is NOT mocked because it's     │
│ an in-process @Component, not an HTTP call. It runs fine in  │
│ tests and its behavior IS part of what we're testing.         │
└──────────────────────────────────────────────────────────────┘
```

---

## THE COMPLETE REQUEST FLOW

Here's what happens when you hit "Send" on the "Create Payment" request in Postman:

```
  1. YOUR REQUEST
     POST http://localhost:9091/v1/payments
     Header: Idempotency-Key: pay_abc123
     Body: {"merchantRef":"ORDER-001", "amount":5000, "currency":"USD",
            "cardNumber":"4242424242424242", "cardBrand":"VISA", "cardLast4":"4242"}
         |
  2. SPRING MVC receives it
     Extracts Idempotency-Key from headers
     Deserializes JSON → CreatePaymentRequest object
     Runs @Valid → checks @NotBlank, @Positive, @Size
     If invalid → 400 Bad Request (stops here)
         |
  3. CONTROLLER (PaymentController.createPayment)
     Passes everything to PaymentService.processPayment(...)
         |
  4. SERVICE (PaymentService.processPayment) — @Transactional starts
     a. Check idempotency_keys table for "pay_abc123"
        → New? Create IdempotencyKey → continue
        → Exists with payment? Return existing payment → DONE
     b. Save new Payment (status=CREATED)
     c. Link idempotency key to payment
     d. Call StubPaymentProcessor.authorize("4242...")
        → Returns ProcessorResult.approved("proc_auth_uuid")
     e. Save PaymentAttempt #1 (AUTHORIZED)
     f. Payment transitions: CREATED → AUTHORIZED
     g. Call StubPaymentProcessor.capture("proc_auth_uuid")
        → Returns ProcessorResult.approved("proc_cap_uuid")
     h. Save PaymentAttempt #2 (CAPTURED)
     i. Call LedgerClient.postCapture()
        → HTTP POST to http://localhost:9090/v1/transactions
        → Creates balanced entries in the ledger
     j. Payment transitions: AUTHORIZED → CAPTURED
     → @Transactional commits (all DB changes saved atomically)
         |
  5. RESPONSE
     PaymentResponse → JSON → HTTP 201 Created
     {"id":"uuid", "merchantRef":"ORDER-001", "amount":5000,
      "currency":"USD", "status":"CAPTURED", "cardBrand":"VISA",
      "cardLast4":"4242", "createdAt":"..."}
```

---

## HOW PAYMENT-SERVICE AND LEDGER-SERVICE WORK TOGETHER

```
  payment-service                          ledger-service
  (port 9091)                              (port 9090)
  ─────────────                            ─────────────
  1. Receives POST /v1/payments
  2. Creates payment record
  3. Authorizes card (stub)
  4. Captures card (stub)
  5. Calls LedgerClient.postCapture() ──→  6. Receives POST /v1/transactions
                                           7. Validates balanced entries
                                           8. Creates LedgerTransaction
                                           9. Creates LedgerEntries:
                                              DEBIT  PROCESSOR_CLEARING  $50
                                              CREDIT MERCHANT_RECEIVABLE $50
                                          10. Updates both AccountBalances
                                          11. Returns 201 ──────────────────→
  12. Marks payment as CAPTURED
  13. Returns 201 to caller

  The data in each database after a $50 payment:

  PAYMENT-SERVICE TABLES:
  ┌─────────────────────────────────────┐
  │ idempotency_keys                    │
  │   key_value="pay_abc" paymentId=X   │
  ├─────────────────────────────────────┤
  │ payments                            │
  │   id=X  amount=5000 status=CAPTURED │
  │   ledgerRef="payment:X"            │
  ├─────────────────────────────────────┤
  │ payment_attempts                    │
  │   #1 AUTHORIZED proc_auth_...       │
  │   #2 CAPTURED   proc_cap_...        │
  └─────────────────────────────────────┘

  LEDGER-SERVICE TABLES:
  ┌─────────────────────────────────────┐
  │ ledger_transactions                 │
  │   reference="payment:X"            │
  ├─────────────────────────────────────┤
  │ ledger_entries                      │
  │   DEBIT  PROCESSOR_CLEARING  50.00  │
  │   CREDIT MERCHANT_RECEIVABLE 50.00  │
  ├─────────────────────────────────────┤
  │ account_balances                    │
  │   PROCESSOR_CLEARING:  +50.00       │
  │   MERCHANT_RECEIVABLE: +50.00       │
  └─────────────────────────────────────┘
```

---

## KEY CONCEPTS TO REMEMBER

### 1. State Machine
Payments have a lifecycle (CREATED → AUTHORIZED → CAPTURED → SETTLED) with
explicit transition rules. Invalid transitions throw exceptions. This
prevents impossible states like "settled but never captured."

### 2. Idempotency
The `Idempotency-Key` header prevents double charges. Same key = same
payment returned, no matter how many times you retry. This is critical
for any payment system — network failures are common and users click
buttons twice.

### 3. Service-to-Service Communication
Payment-service calls ledger-service over HTTP using `RestClient`. This
is the microservice pattern: each service owns its domain, and they
communicate through well-defined APIs. Payment-service doesn't access
ledger tables directly.

### 4. Interface-Based Abstractions (Dependency Inversion)
`PaymentProcessor` is an interface. The stub is the current implementation.
In production, you'd swap it with a `StripePaymentProcessor` — no changes
to `PaymentService`. This is the D in SOLID.

### 5. Money in Minor Units
Amounts are stored as `long` (cents) in payment-service, not as decimals.
`5000` = $50.00. This avoids floating-point rounding errors that cause
real financial bugs. Conversion to `BigDecimal` happens only at the boundary
(when calling the ledger).

### 6. Audit Trail
Every processor call is recorded as a `PaymentAttempt`. Even failed
attempts are saved. This gives you a complete history of what happened
to every payment — essential for debugging and customer support.

### 7. Separation of Concerns
- `StubPaymentProcessor` knows about cards (test PANs, authorize/capture)
- `LedgerClient` knows about accounting (debits, credits, references)
- `PaymentService` knows about orchestration (what order to do things)
- `PaymentController` knows about HTTP (headers, status codes)
- Each class has ONE job and delegates the rest.

### 8. Flyway Table Isolation
When multiple services share one database, each gets its own Flyway
history table (`ledger_schema_history`, `payment_schema_history`). Without
this, services would conflict on migration versions.

### 9. The Dual-Write Problem (Known Limitation)
Right now, we make an HTTP call to the processor AND write to the DB in
the same method. If the DB commit fails after the processor captured the
money, we have inconsistency. Phase 3's outbox pattern fixes this by
making the DB write the ONLY write, and processing external calls
asynchronously from an outbox table.

### 10. PCI Compliance (by Avoidance)
We NEVER store, log, or expose full card numbers. The `cardNumber` field
exists only in the `CreatePaymentRequest` (in-memory), is passed to the
stub processor, and is then garbage collected. Only `brand` + `last4` are
persisted. Zero PCI scope.

---

## WHAT'S NEXT (Phase 2.5)

```
  ┌─────────────────┐     ┌─────────────────┐     ┌─────────────────┐
  │  storefront-web  │     │  checkout-bff    │     │ payment-service  │
  │  (React + Vite)  │────→│  (port 8080)     │────→│  (port 9091)     │
  │                  │     │                  │     │                  │
  │  Product catalog │     │ POST /v1/checkout│     │ POST /v1/payments│
  │  Cart + Checkout │     │ /sessions        │     │                  │
  │  Payment form    │     │ Polling endpoint │     │                  │
  │  Result screen   │     │ CORS + rate limit│     │                  │
  └─────────────────┘     └─────────────────┘     └─────────────────┘
                                   │
                                   │ also calls
                                   v
                          ┌─────────────────┐
                          │  ledger-service  │
                          │  (port 9090)     │
                          └─────────────────┘

  The BFF (Backend For Frontend) is the ONLY service the browser talks to.
  It creates checkout sessions, mints idempotency keys, and forwards
  payment requests to payment-service. The browser never sees the internal
  services directly.
```
