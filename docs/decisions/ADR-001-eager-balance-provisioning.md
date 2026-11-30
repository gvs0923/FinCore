# ADR-001: Eager account balance provisioning

## Status

Accepted

## Context

The ledger uses a read-optimized `account_balances` table as a projection of
the append-only `ledger_entries`. When a ledger transaction is posted,
`LedgerService` does a `SELECT FOR UPDATE` on the balance row to serialize
concurrent writes — this is what prevents lost updates when two threads post
to the same account simultaneously.

The question is: when should the `account_balances` row be created?

### Option A: Lazy creation (on first posting)

Create the balance row the first time a posting touches an account, inside
`LedgerService.postTransaction()`. This was the original implementation:

```java
AccountBalance balance = balanceRepository.findByAccountId(account.getId())
        .orElseGet(() -> new AccountBalance(account.getId()));
```

**The problem:** `SELECT FOR UPDATE` can only lock a row that already exists.
If two concurrent first-time postings arrive for a brand-new account:

1. Thread A: `findByAccountId` → empty → decides to INSERT a new row
2. Thread B: `findByAccountId` → empty → decides to INSERT a new row
3. Both try to INSERT with the same `account_id` primary key
4. One fails with a unique constraint violation, OR (worse) one silently
   overwrites the other's balance

There is no row yet to serialize on, so the pessimistic lock provides zero
protection for the first posting.

### Option B: Eager creation (at account creation time)

Create the balance row (at zero) in the same transaction that creates the
account. By the time any posting arrives, the row already exists, and
`SELECT FOR UPDATE` locks it correctly.

## Decision

**Option B: eager creation.** The `account_balances` row is created at zero
when the account is created, in the same database transaction, via
`AccountService.createAccount()`.

`LedgerService.postTransaction()` now fails loudly if the balance row is
missing:

```java
AccountBalance balance = balanceRepository.findByAccountId(account.getId())
        .orElseThrow(() -> new IllegalStateException(
                "Balance row missing for account " + account.getAccountRef()
                        + " — ADR-001 violated."));
```

## Consequences

- **All account creation must go through `AccountService`** (or equivalent
  logic that provisions the balance row). Creating an `accounts` row without
  its `account_balances` row is a data integrity violation.
- **No lazy fallback in `LedgerService`.** The `orElseGet` path is removed.
  A missing balance row is a bug, not an expected state.
- **Concurrent first-time postings are safe.** The balance row already exists
  before any posting arrives, so `SELECT FOR UPDATE` always has something to
  lock on.
- **Tests must provision balance rows in setup.** `LedgerServiceIT.setUp()`
  creates balance rows explicitly after creating accounts — this mirrors what
  `AccountService` does in production.
- **The `account_balances` table is still a projection.** It can be rebuilt
  from `ledger_entries` at any time via `BalanceProjectionService`. Eager
  creation doesn't change this — it just ensures the row exists for the
  locking protocol to work.



  ## Status
 
Accepted
 
## Context
 
`LedgerService.post()` locks the `account_balances` row with
`PESSIMISTIC_WRITE` to serialize concurrent postings. If the row is created
lazily on first posting, two concurrent first-time postings both find no row
and both try to INSERT — there is nothing to lock, so they race on the unique
key and one transaction dies with a constraint violation.
 
## Decision
 
`account_balances` rows are created at zero when the account is created, inside
`AccountService.createAccount()`'s transaction. `LedgerService` uses
`orElseThrow()` — a missing balance row is a bug (means an account bypassed
provisioning) and fails loudly rather than silently reintroducing the race.
 
## Consequences
 
- Postings can always lock a row that definitely exists.
- Account creation and balance-row creation are atomic — no orphan states.
- Slightly more write work per account creation; negligible.
- `BalanceProjectionService.rebuildAll()` can iterate accounts and always find
  a row to overwrite.
