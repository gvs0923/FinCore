# FinCore Ledger Service — Complete Architecture Guide

Everything we built, why we built it, and what to remember.

---

## THE BIG PICTURE

```
    YOU (Postman / curl)
         |
         | HTTP requests
         v
  +------------------+
  |   Spring Boot    |      <-- LedgerServiceApplication.java (the entry point)
  |   (port 9090)    |
  +------------------+
         |
         |  Layers inside the app:
         |
         v
  +------------------+
  |   API Layer      |      <-- Controllers + DTOs + Exception Handler
  |   (api/ package) |          "Talks to the outside world"
  +------------------+
         |
         | calls
         v
  +------------------+
  |  Service Layer   |      <-- Business logic + rules
  |  (service/ pkg)  |          "The brain — knows what's allowed"
  +------------------+
         |
         | calls
         v
  +------------------+
  |  Repository Layer|      <-- Data access interfaces
  |  (repository/)   |          "Talks to the database"
  +------------------+
         |
         | SQL via Hibernate/JPA
         v
  +------------------+
  |   PostgreSQL     |      <-- Docker container (port 5432)
  |   (fincore DB)   |          Tables created by Flyway migrations
  +------------------+
```

---

## THE FOLDER STRUCTURE — WHAT LIVES WHERE

```
fincore/                              <-- Root project
├── build.gradle                      <-- PARENT build file (shared config)
├── settings.gradle                   <-- Declares which modules exist
├── docker-compose.yml                <-- Postgres + Redis containers
│
└── ledger-service/                   <-- THE MODULE (a sub-project)
    ├── build.gradle                  <-- Module-specific dependencies
    └── src/
        ├── main/
        │   ├── java/com/fincore/ledger/
        │   │   ├── LedgerServiceApplication.java     -- ENTRY POINT
        │   │   ├── api/                              -- LAYER 1: HTTP
        │   │   │   ├── AccountController.java
        │   │   │   ├── LedgerController.java
        │   │   │   ├── LedgerExceptionHandler.java
        │   │   │   ├── CreateAccountRequest.java     -- Request DTO
        │   │   │   ├── PostTransactionRequest.java   -- Request DTO
        │   │   │   ├── JournalLineRequest.java       -- Request DTO
        │   │   │   ├── AccountResponse.java          -- Response DTO
        │   │   │   ├── BalanceResponse.java          -- Response DTO
        │   │   │   └── TransactionResponse.java      -- Response DTO
        │   │   ├── domain/                           -- LAYER 2: ENTITIES
        │   │   │   ├── Account.java
        │   │   │   ├── AccountBalance.java
        │   │   │   ├── LedgerTransaction.java
        │   │   │   ├── LedgerEntry.java
        │   │   │   ├── AccountType.java              -- Enum
        │   │   │   └── EntryType.java                -- Enum
        │   │   ├── repository/                       -- LAYER 3: DATA ACCESS
        │   │   │   ├── AccountRepository.java
        │   │   │   ├── AccountBalanceRepository.java
        │   │   │   ├── LedgerTransactionRepository.java
        │   │   │   └── LedgerEntryRepository.java
        │   │   └── service/                          -- LAYER 4: BUSINESS LOGIC
        │   │       ├── LedgerService.java
        │   │       ├── AccountService.java
        │   │       ├── BalanceProjectionService.java
        │   │       ├── JournalLine.java              -- Value object
        │   │       ├── AccountNotFoundException.java
        │   │       └── UnbalancedTransactionException.java
        │   └── resources/
        │       ├── application.properties            -- DB connection, port
        │       └── db/migration/
        │           ├── V1__create_ledger_schema.sql   -- 4 tables
        │           └── V2__add_balanced_transaction_trigger.sql
        └── test/
            └── java/com/fincore/ledger/
                ├── TestcontainersConfiguration.java
                └── service/LedgerServiceIT.java      -- Integration tests
```

---

## FILE-BY-FILE EXPLANATION

---

### 1. BUILD & CONFIG FILES

#### `settings.gradle` — "What modules does this project have?"

```groovy
rootProject.name = 'fincore'
include 'ledger-service'       // <-- Tells Gradle: there's a subfolder
                                //     called ledger-service, treat it as
                                //     a separate module
```

**Why:** This is a multi-module (monorepo) project. When you add
payment-service later, you just add `include 'payment-service'` here.

---

#### `build.gradle` (root) — "Shared rules for ALL modules"

```groovy
plugins {
    id 'org.springframework.boot' version '4.1.1' apply false  // downloads plugin but doesn't apply to root
    id 'io.spring.dependency-management' version '1.1.7' apply false
    id 'java'
}
```

**`apply false`** — "Download this plugin so submodules can use it, but
don't apply it to the root project itself." The root project has no Java
code — it's just a container.

```groovy
allprojects {
    group = 'com.fincore'
    version = '0.0.1-SNAPSHOT'
    repositories { mavenCentral() }  // Where to download dependencies from
}
```

```groovy
subprojects {
    apply plugin: 'java'
    apply plugin: 'io.spring.dependency-management'

    java {
        toolchain { languageVersion = JavaLanguageVersion.of(21) }  // Use Java 21
    }

    tasks.named('test') {
        useJUnitPlatform()
        // Colima Docker socket path (not Docker Desktop)
        environment 'DOCKER_HOST', ...
        // Ryuk disabled because it doesn't work well with Colima
        environment 'TESTCONTAINERS_RYUK_DISABLED', 'true'
    }
}
```

**Remember:** `allprojects` = root + all children. `subprojects` = only children.

---

#### `ledger-service/build.gradle` — "What this module needs"

```groovy
plugins { id 'org.springframework.boot' }  // Now it IS applied (no "apply false")

dependencies {
    // RUNTIME dependencies:
    starter-actuator     → health checks (/actuator/health)
    starter-data-jpa     → Hibernate + Spring Data (talk to DB with Java objects)
    starter-flyway       → auto-run SQL migrations on startup
    starter-validation   → @NotBlank, @Positive etc. on DTOs
    starter-webmvc       → REST controllers, HTTP handling
    flyway-database-postgresql → Flyway's Postgres-specific dialect
    postgresql           → JDBC driver (runtimeOnly = only needed at runtime)

    // TEST dependencies:
    boot-testcontainers  → spin up real Postgres in Docker for tests
    testcontainers-postgresql → the Postgres container image
}
```

**Key learning:** Each `starter-*` pulls in a whole stack. `starter-data-jpa`
alone gives you: Hibernate, Spring Data JPA, HikariCP connection pool, and
all the auto-configuration to wire them together.

---

#### `docker-compose.yml` — "Infrastructure"

```yaml
services:
  postgres:              # A real Postgres database
    image: postgres:15-alpine
    environment:
      POSTGRES_DB: fincore         # Auto-creates this database
      POSTGRES_USER: fincore       # With this username
      POSTGRES_PASSWORD: fincore   # And this password
    ports: ["5432:5432"]           # Accessible on localhost:5432
    volumes:
      - fincore-postgres-data:/var/lib/postgresql/data  # Data survives restarts

  redis:                 # For future rate limiting (Phase 2.5)
    image: redis:7-alpine
    ports: ["6379:6379"]
```

---

#### `application.properties` — "App configuration"

```properties
spring.datasource.url=jdbc:postgresql://localhost:5432/fincore   # Connect to Docker Postgres
spring.datasource.username=fincore
spring.datasource.password=fincore
spring.jpa.hibernate.ddl-auto=validate   # DON'T create tables — just check they match entities
spring.jpa.open-in-view=false            # Prevent lazy-loading bugs
spring.flyway.enabled=true               # Run SQL migrations on startup
server.port=9090                         # HTTP port
```

**Why `validate` not `update`?** Flyway manages the schema with versioned SQL
files. Letting Hibernate also modify the schema would create conflicts.
`validate` = "just check that my Java entities match the tables Flyway created."

---

### 2. SQL MIGRATIONS — "The Database Blueprint"

#### `V1__create_ledger_schema.sql` — The 4 tables

```
  +------------------+         +------------------+
  |    accounts      |         | ledger_           |
  |------------------|         | transactions     |
  | id          (PK) |         |------------------|
  | account_ref (UQ) |         | id          (PK) |
  | account_type     |         | reference   (UQ) |    <-- idempotency key
  | currency         |         | description      |
  | created_at       |         | created_at       |
  +------------------+         +------------------+
        |                            |
        |  FK                        |  FK
        v                            v
  +-------------------------------------+
  |         ledger_entries              |
  |-------------------------------------|
  | id               (PK)              |
  | transaction_id   (FK → txn)        |     <-- "Which transaction?"
  | account_id       (FK → accounts)   |     <-- "Which account?"
  | entry_type       (DEBIT/CREDIT)    |
  | amount           NUMERIC(19,4)     |     <-- Always positive
  | currency                           |
  | created_at                         |
  +-------------------------------------+
        |
        | "projected from"
        v
  +------------------+
  | account_balances |    <-- ONE row per account, updated in place
  |------------------|
  | account_id  (PK) |    <-- FK → accounts
  | balance          |
  | updated_at       |
  | version          |    <-- Optimistic locking
  +------------------+
```

**Key rules:**
- `accounts`, `ledger_transactions`, `ledger_entries` = **APPEND ONLY** (never update/delete)
- `account_balances` = **PROJECTION** (the only table updated in place)
- `reference` is UNIQUE = same payment can't post twice (idempotency)
- `amount` CHECK > 0 = entries are always positive; DEBIT/CREDIT tells direction

---

#### `V2__add_balanced_transaction_trigger.sql` — Database safety net

```
When you INSERT entries → at COMMIT time, Postgres checks:
    SUM(debits) == SUM(credits) for that transaction?
    NO → RAISE EXCEPTION (transaction rolls back)
    YES → commit succeeds
```

**Why DEFERRABLE INITIALLY DEFERRED?** Normal triggers fire per-row. If
you insert the DEBIT row first, credits are 0 — it would fail immediately.
`DEFERRED` means "wait until COMMIT to check." By then, both debit and
credit rows exist.

**Why do this if the app already checks?** Defense in depth. The app check
catches it early with a nice error. The DB trigger catches anything that
bypasses the app (manual SQL, future bugs, migration scripts).

---

### 3. DOMAIN ENTITIES — "Java classes that map to DB tables"

#### `Account.java` → `accounts` table

```
@Entity                        ← "This class maps to a database table"
@Table(name = "accounts")      ← "Specifically, the 'accounts' table"

@Id @GeneratedValue            ← "id is the primary key, auto-generated UUID"
private UUID id;

@Column(unique = true)         ← "Maps to a column; must be unique"
private String accountRef;

@Enumerated(EnumType.STRING)   ← "Store the enum as text: 'ASSET', not 0"
private AccountType accountType;

protected Account() {}         ← "JPA requires a no-arg constructor"
                                  "protected = only JPA can use it, not your code"
```

---

#### `AccountBalance.java` → `account_balances` table

```
The ONLY entity that gets UPDATED (all others are append-only).

@Version                       ← "Optimistic locking counter"
private long version;             If two threads read version=1, both try to
                                  save version=2 — second one gets an exception.
                                  Prevents lost updates.

apply(entryType, amount, accountType)   ← "Process a debit or credit"
    Uses normalBalanceSide() to decide: does this INCREASE or DECREASE the balance?

    ASSET & EXPENSE accounts:    DEBIT increases,  CREDIT decreases
    LIABILITY, EQUITY, REVENUE:  CREDIT increases, DEBIT decreases

    This is standard double-entry accounting.
```

**Remember this table:**

```
    Account Type    | Normal Side | DEBIT effect | CREDIT effect
    ────────────────┼─────────────┼──────────────┼───────────────
    ASSET           | DEBIT       | + (increase) | - (decrease)
    EXPENSE         | DEBIT       | + (increase) | - (decrease)
    LIABILITY       | CREDIT      | - (decrease) | + (increase)
    EQUITY          | CREDIT      | - (decrease) | + (increase)
    REVENUE         | CREDIT      | - (decrease) | + (increase)
```

---

#### `LedgerTransaction.java` → `ledger_transactions` table

```
IMMUTABLE — once saved, never changed.

reference (unique)   ← The idempotency key. If PAY-001 is already posted,
                       posting PAY-001 again fails. This prevents double-charges.

"Corrections happen via a new, reversing transaction, never by editing this row."
```

---

#### `LedgerEntry.java` → `ledger_entries` table

```
One DEBIT or CREDIT line. Always positive amount.

@ManyToOne                     ← "Many entries belong to one transaction"
private LedgerTransaction transaction;

@ManyToOne                     ← "Many entries can hit one account"
private Account account;

Constructor validates:         ← amount.signum() <= 0 → throw exception
                                  "No zero or negative amounts allowed"
```

---

#### `AccountType.java` & `EntryType.java` — Enums

```
AccountType: ASSET, LIABILITY, EQUITY, REVENUE, EXPENSE
EntryType:   DEBIT, CREDIT
```

---

### 4. REPOSITORIES — "Talk to the database"

```
                  JpaRepository<Entity, IdType>
                  ├── save(entity)          built-in
                  ├── findById(id)          built-in
                  ├── findAll()             built-in
                  ├── delete(entity)        built-in
                  └── ... (many more)

You just DECLARE an interface. Spring generates the implementation at runtime.
```

#### `AccountRepository`

```java
Optional<Account> findByAccountRef(String accountRef);
//     ↑                ↑
//     Return type      Spring reads the method name and generates:
//                      SELECT * FROM accounts WHERE account_ref = ?
```

**Magic naming:** `findBy` + `AccountRef` → Spring auto-generates the SQL.
No implementation code needed.

#### `AccountBalanceRepository`

```java
@Lock(LockModeType.PESSIMISTIC_WRITE)       ← "SELECT ... FOR UPDATE"
Optional<AccountBalance> findByAccountId(UUID accountId);
```

**Why PESSIMISTIC_WRITE?** When two threads post to the same account
simultaneously:

```
Without lock:                   With FOR UPDATE lock:
  Thread A: reads balance=0       Thread A: reads balance=0 (LOCKS row)
  Thread B: reads balance=0       Thread B: tries to read → WAITS
  Thread A: writes balance=100    Thread A: writes balance=100, commits
  Thread B: writes balance=100    Thread B: now reads balance=100
  WRONG! Lost Thread A's write    Thread B: writes balance=200 ✓
```

#### `LedgerTransactionRepository`

```java
Optional<LedgerTransaction> findByReference(String reference);
// Used to check: "Has this reference already been posted?" (idempotency)
```

#### `LedgerEntryRepository`

```java
List<LedgerEntry> findByAccountIdOrderByCreatedAtAsc(UUID accountId);
// Used by BalanceProjectionService to replay all entries from scratch
```

---

### 5. SERVICES — "The Business Logic"

#### `AccountService.java` — "Create accounts, read balances"

```
createAccount(accountRef, type, currency):
    1. Check if accountRef already exists → throw if yes
    2. Save the Account entity
    3. Save a ZERO AccountBalance for it     ← ADR-001!
    4. All in ONE @Transactional             ← Both succeed or both fail

    WHY step 3? (ADR-001):
    ┌──────────────────────────────────────────────────────────┐
    │ Without eager zero-balance:                              │
    │   Thread A: first posting → balance row doesn't exist    │
    │   Thread A: tries INSERT balance row                     │
    │   Thread B: first posting → balance row doesn't exist    │
    │   Thread B: tries INSERT balance row                     │
    │   CONFLICT! Both try to insert the same primary key      │
    │   Nothing exists yet to SELECT FOR UPDATE on!            │
    │                                                          │
    │ With eager zero-balance (what we do):                    │
    │   Account created → balance row already exists at 0      │
    │   Thread A: SELECT FOR UPDATE → locks the row            │
    │   Thread B: SELECT FOR UPDATE → waits for A              │
    │   No race condition!                                     │
    └──────────────────────────────────────────────────────────┘

getBalance(accountRef):
    @Transactional(readOnly = true)    ← Read-only = no write locks
    Uses findById (NOT findByAccountId which has FOR UPDATE)
    Safe for dashboards, API consumers — won't block writers
```

---

#### `LedgerService.java` — "THE CORE: Post balanced transactions"

```
postTransaction(reference, description, lines):
    This is the most important method in the entire project.

    Step 1: assertBalanced(lines)
            SUM all DEBIT amounts. SUM all CREDIT amounts.
            If not equal → UnbalancedTransactionException (422)

    Step 2: Check idempotency
            findByReference(reference) → if exists, throw (409 Conflict)

    Step 3: Save the transaction header
            transactionRepository.save(new LedgerTransaction(reference, desc))

    Step 4: Sort lines by accountRef
            WHY? Deadlock prevention!
            ┌──────────────────────────────────────────────────┐
            │ Without sorting:                                 │
            │   TX-1 locks Account A, then tries to lock B     │
            │   TX-2 locks Account B, then tries to lock A     │
            │   DEADLOCK — each waits for the other forever    │
            │                                                  │
            │ With sorting (both lock A first, then B):        │
            │   TX-1 locks Account A, then locks B             │
            │   TX-2 waits for A → gets A → gets B             │
            │   No deadlock!                                   │
            └──────────────────────────────────────────────────┘

    Step 5: For each line:
            a. Find the Account by accountRef
            b. Save a LedgerEntry (DEBIT or CREDIT, always positive amount)
            c. Find the AccountBalance (with FOR UPDATE lock)
               → If missing, throw (ADR-001 violated)
            d. balance.apply(entryType, amount, accountType)
               → Increases or decreases based on the accounting rules
            e. Save the updated balance

    Everything inside @Transactional:
    ┌──────────────────────────────────────────────────────────┐
    │  ALL of steps 1-5 are ONE database transaction.          │
    │  If ANYTHING fails (unbalanced, missing account, DB      │
    │  error), EVERYTHING rolls back. You never get entries    │
    │  without a transaction, or updated balances without      │
    │  entries. All or nothing.                                │
    └──────────────────────────────────────────────────────────┘
```

---

#### `BalanceProjectionService.java` — "Emergency rebuild tool"

```
rebuildForAccount(accountId):
    1. Get all entries for this account, ordered by time
    2. Start from ZERO
    3. Replay every entry (add/subtract based on account type)
    4. Overwrite the balance with the recomputed value
    5. If old != new → log a WARNING ("drift detected!")

    WHY does this exist?
    ┌──────────────────────────────────────────────────────────┐
    │ account_balances is DERIVED DATA (a projection).         │
    │ The SOURCE OF TRUTH is ledger_entries.                   │
    │                                                          │
    │ If a bug, manual DB fix, or backup restore causes the    │
    │ balance to drift from what the entries say, this tool    │
    │ recomputes the correct balance from scratch.             │
    │                                                          │
    │ This PROVES the balance table is not a second source     │
    │ of truth — it's rebuildable.                             │
    └──────────────────────────────────────────────────────────┘

rebuildAll():
    Calls rebuildForAccount() for every account.
    Operational recovery tool, not normal code path.
```

---

#### `JournalLine.java` — "A value object"

```java
public record JournalLine(String accountRef, EntryType entryType, BigDecimal amount) {
    // Java "record" = immutable data class with auto-generated
    // constructor, getters, equals, hashCode, toString

    // Compact constructor validates on creation:
    public JournalLine {
        if (amount == null || amount.signum() <= 0)
            throw new IllegalArgumentException(...)
    }

    // Factory methods for readability:
    JournalLine.debit("ASSET:CASH", new BigDecimal("100.00"))
    JournalLine.credit("REVENUE:FEES", new BigDecimal("100.00"))
}
```

---

### 6. API LAYER — "The HTTP Surface"

#### Request flow:

```
  HTTP POST /v1/accounts
       ↓
  AccountController.createAccount(@Valid @RequestBody CreateAccountRequest)
       ↓                              ↓
       |                    Bean Validation runs FIRST:
       |                    @NotBlank accountRef → empty? → 400
       |                    @Size(3,3) currency  → "US"?  → 400
       ↓
  AccountService.createAccount(...)
       ↓
  Account + AccountBalance saved to DB
       ↓
  AccountResponse.from(account) → JSON response (201 Created)
```

#### DTOs — "WHY not just use the Entity?"

```
  CreateAccountRequest (what the user sends):
      accountRef, accountType, currency       ← only 3 fields

  Account entity (what's in the DB):
      id, accountRef, accountType, currency,  ← has id, createdAt too
      createdAt

  AccountResponse (what we send back):
      id, accountRef, accountType, currency,  ← controlled output
      createdAt

  ┌──────────────────────────────────────────────────────────┐
  │ DTOs are the BOUNDARY. If you add a column to the DB,   │
  │ the API doesn't change unless you add it to the DTO.    │
  │ Your internal schema never leaks to the outside.        │
  │ And users can't send fields they shouldn't (like id).   │
  └──────────────────────────────────────────────────────────┘
```

---

#### `LedgerExceptionHandler.java` — "Error translation"

```
Without this:
    Any exception → HTTP 500 "Internal Server Error" (useless)

With this:
    AccountNotFoundException     → 404 Not Found
    UnbalancedTransactionException → 422 Unprocessable Entity
    IllegalStateException        → 409 Conflict (duplicate reference)
    IllegalArgumentException     → 400 Bad Request

Uses ProblemDetail (RFC 9457) — a standard JSON error format:
    {
      "type": "about:blank",
      "title": "Not Found",
      "status": 404,
      "detail": "No account found for accountRef: FAKE:ACCOUNT"
    }
```

---

### 7. TESTS

#### `LedgerServiceIT.java` — "Integration tests with a REAL database"

```
@Import(TestcontainersConfiguration.class)
    → Spins up a real Postgres Docker container for tests
    → Tests run against real SQL, real constraints, real triggers

Test 1: postingBalancedTransaction_updatesBothAccountBalances
    Post debit 100 + credit 100 → both balances should be 100 ✓

Test 2: postingUnbalancedTransaction_isRejected
    Post debit 100 + credit 90 → UnbalancedTransactionException ✓

Test 3: postingSameReferenceTwice_isRejected
    Post TX-1, then post TX-1 again → IllegalStateException ✓

Test 4: concurrentPostingsToSameAccount_serializeCorrectly
    10 threads post to the same account simultaneously
    → Final balance should be exactly 10 × $10 = $100 ✓
    → This proves the PESSIMISTIC_WRITE lock works!
    → Without it, some updates would be lost.
```

---

## THE COMPLETE REQUEST FLOW

Here's what happens when you hit "Send" on the "Post Transaction" request in Postman:

```
  1. YOUR REQUEST
     POST http://localhost:9090/v1/transactions
     {"reference":"INV-001", "lines":[{debit 500}, {credit 500}]}
         |
  2. SPRING MVC receives it
     Deserializes JSON → PostTransactionRequest object
     Runs @Valid → checks @NotBlank, @NotEmpty, @Positive
     If invalid → 400 Bad Request (stops here)
         |
  3. CONTROLLER (LedgerController.postTransaction)
     Converts DTOs → domain objects (JournalLine list)
     Calls ledgerService.postTransaction(...)
         |
  4. SERVICE (LedgerService.postTransaction) — @Transactional starts
     a. assertBalanced() — SUM debits == SUM credits? If not → 422
     b. findByReference("INV-001") — already exists? If yes → 409
     c. Save LedgerTransaction header
     d. Sort lines by accountRef (deadlock prevention)
     e. For each line:
        - Find Account → if missing → 404
        - Save LedgerEntry
        - Lock AccountBalance (FOR UPDATE)
        - Apply debit/credit to balance
        - Save updated balance
     → @Transactional commits (or rolls back on any error)
         |
  5. DB TRIGGER fires at commit
     assert_transaction_balanced() checks SUM again
     If somehow unbalanced → RAISE EXCEPTION → rollback
         |
  6. RESPONSE
     TransactionResponse → JSON → HTTP 201 Created
     {"id":"uuid", "reference":"INV-001", "createdAt":"..."}
```

---

## KEY CONCEPTS TO REMEMBER

### 1. Double-Entry Accounting
Every transaction has equal debits and credits. Money doesn't appear
or disappear — it moves between accounts. This is enforced at TWO levels:
app code (assertBalanced) and DB trigger.

### 2. Append-Only Ledger
Never UPDATE or DELETE financial records. Corrections = new reversing
transactions. This gives you a complete audit trail.

### 3. ADR-001: Eager Balance Provisioning
Create the zero-balance row WHEN the account is created, not on first
posting. Prevents race conditions with concurrent first-time postings.

### 4. Idempotency via Reference
The `reference` field is unique. Posting the same reference twice fails
with 409. This makes it safe to retry failed requests — you'll never
double-post.

### 5. Pessimistic Locking
`SELECT ... FOR UPDATE` on balance rows serializes concurrent writes.
Combined with deterministic lock ordering (sort by accountRef), this
prevents both lost updates AND deadlocks.

### 6. Layered Architecture
API → Service → Repository → Database. Each layer has ONE job.
Controllers don't touch the DB. Repositories don't know business rules.
Services don't know about HTTP status codes.

### 7. Flyway Migrations
Schema changes are versioned SQL files (V1, V2, ...). They run
automatically on startup, in order. The app never creates or alters
tables itself (ddl-auto=validate).

### 8. DTOs vs Entities
Request/Response DTOs are the public API contract. Entities are the DB
mapping. They're separate so internal DB changes don't break your API.

---

## WHAT'S NEXT (Phase 2)

```
  ┌─────────────────┐     ┌─────────────────┐     ┌─────────────────┐
  │ payment-service  │────→│  ledger-service  │     │   PostgreSQL    │
  │                  │     │  (what we built) │────→│                 │
  │ POST /v1/payments│     │                  │     │                 │
  │ Idempotency-Key  │     │ POST /v1/txns    │     │                 │
  │ State machine    │     │ GET /v1/balance   │     │                 │
  └─────────────────┘     └─────────────────┘     └─────────────────┘

  Payment captures → posts a ledger transaction
  New tables: payments, payment_attempts
  New concept: state machine (CREATED → AUTHORIZED → CAPTURED → SETTLED)
```
