# Architecture Guide — storefront-web

Session date: 2026-10-02

## What we built

A React + TypeScript frontend (`storefront-web/`) — the first user-visible
slice of the FinCore platform. It's a fake merchant storefront that drives real
payments through checkout-bff → payment-service → ledger-service.

## Key decisions and why

### 1. Generated API types (not hand-written)

**Decision:** Added `springdoc-openapi-starter-webmvc-ui:3.1.1` to
`checkout-bff` so it auto-generates an OpenAPI spec at `/v3/api-docs`. Then
used `openapi-typescript` to generate `src/api/schema.d.ts` from that spec.

**Why:** If someone renames a field in a Java DTO, the generated types change,
and the frontend build fails loudly — instead of silently breaking at runtime.
AGENTS.md mandates "API types are generated, never hand-written."

**How the pipeline works:**
```
Java records (SessionResponse, etc.)
        │  springdoc, at runtime
        ▼
/v3/api-docs  (OpenAPI JSON spec)
        │  openapi-typescript CLI
        ▼
src/api/schema.d.ts  (TypeScript types)
```

**Regenerate command** (with BFF running on :8089):
```bash
cd storefront-web
npx openapi-typescript http://localhost:8089/v3/api-docs -o src/api/schema.d.ts
```

### 2. springdoc v3.x (not v2.x)

**Why:** springdoc v2 only supports Spring Boot 3.x. FinCore uses Spring Boot
4.1.1, which needs the v3 line (rewritten for Jackson 3 / Jakarta EE 9).

### 3. TypeScript 5.x (not 6.x)

**Why:** Vite's newest template ships TS 6, but `openapi-typescript` declares
`peer typescript@"^5.x"`. npm refuses to install when peer ranges aren't met.
We pinned to `~5.9.0` — the honest fix vs. `--legacy-peer-deps` which silences
all peer checks forever.

### 4. Vite proxy instead of CORS in dev

**Decision:** `vite.config.ts` proxies `/v1/*` → `http://localhost:8089`.

**Why:** The browser talks to Vite on `:5173`; Vite's server-side proxy calls
the BFF. No cross-origin request = no CORS dance in dev. Matches the AGENTS.md
rule: "the browser never talks to a core service."

**Gotcha encountered:** `host: '127.0.0.1'` in vite config + CORS allowed
origin set to `http://localhost:5173` = origin mismatch (`127.0.0.1 ≠ localhost`
for CORS). Fixed by changing `application.properties` to allow
`http://127.0.0.1:5173`.

### 5. Money as integer minor units

**Decision:** `amount: 5000` (not `50.00`) everywhere in code, API, and wire
format. Only divided by 100 at render time: `${(amount / 100).toFixed(2)}`.

**Why:** No floating-point arithmetic on money — AGENTS.md convention. The
ledger stores `NUMERIC(19,4)`, but the API sends integers + ISO-4217 currency.

## File structure

```
storefront-web/
├── src/
│   ├── api/
│   │   ├── client.ts        ← typed fetch wrappers (createSession, paySession, getSession)
│   │   └── schema.d.ts      ← auto-generated from OpenAPI spec (DO NOT EDIT)
│   ├── pages/
│   │   ├── CataloguePage.tsx ← hardcoded product, "Buy" creates a checkout session
│   │   ├── CheckoutPage.tsx  ← card form with zod + Luhn validation
│   │   └── ResultPage.tsx    ← polls session status until terminal
│   ├── checkoutSchema.ts    ← zod schema: Luhn check, expiry regex, CVV regex
│   ├── main.tsx             ← app shell: React Router + TanStack Query provider
│   └── index.css            ← Tailwind v4 import
├── vite.config.ts           ← React plugin, Tailwind plugin, /v1 proxy
├── package.json
└── tsconfig.*.json
```

## Important functions and patterns

### `client.ts` — `request<T>()`

Generic typed fetch wrapper. Every API call goes through this. Handles:
- Setting `Content-Type: application/json`
- Checking `res.ok` and throwing with the server's error detail
- Returning typed `Promise<T>` so callers get compile-time safety

### `checkoutSchema.ts` — Luhn algorithm

The `isValidLuhn()` function: starting from the rightmost digit, double every
second digit; if doubling makes a two-digit number, subtract 9; sum everything;
valid if total % 10 === 0. Used as a zod `.refine()` — runs only after the
regex check passes.

`z.infer<typeof checkoutFormSchema>` generates a TypeScript type from the
schema itself — one definition, no duplication between validation rules and
types.

### `CheckoutPage.tsx` — react-hook-form + zod

- `useForm({ resolver: zodResolver(checkoutFormSchema) })` — connects the zod
  schema to the form. `handleSubmit` won't call `onSubmit` unless all fields
  pass.
- `{...register("cardNumber")}` — spread onto `<input>` to wire tracking
  (onChange, onBlur, ref) without manual useState per field.
- `isSubmitting` — auto-tracked by react-hook-form; used to disable the Pay
  button during the async call (prevents double-submits).

### `ResultPage.tsx` — polling with `useQuery`

```ts
refetchInterval: (query) => {
  const status = query.state.data?.status;
  return status === "SUCCEEDED" || status === "FAILED" ? false : 1500;
}
```

TanStack Query's built-in polling: return a number (ms) to keep polling, return
`false` to stop. Replaces manual `setInterval` + cleanup + error handling.

**Future-proof by design:** right now the BFF resolves synchronously (poll fires
once or twice). When Phase 3 adds Kafka and capture is genuinely async, this
same code works — it just polls a few more times. That's the AGENTS.md intent:
"treat payment outcomes as asynchronous from day one."

### `main.tsx` — the app shell nesting

```
StrictMode           ← dev-time bug detection
  QueryClientProvider  ← makes server-data caching available to all pages
    BrowserRouter        ← makes URL routing work
      Routes/Route         ← picks the right page for the current URL
```

Each wrapper adds a "layer of capability" — any component below it can use
that capability.

## Backend change: PaymentClient fix

Changed `Map result = restClient.post()...body(Map.class)` to
`Map<String, Object> result = ...body(new ParameterizedTypeReference<>() {})`.

**Why:** `.body(Map.class)` returns a raw `Map` — Java erases generics at
runtime, so assigning it to `Map<String, Object>` is an unchecked conversion.
`ParameterizedTypeReference` captures the generic type via an anonymous
subclass, giving Jackson the full type info at runtime.

## Run commands

```bash
# Frontend dev server (proxies /v1 → :8089)
cd storefront-web && npm run dev

# Regenerate API types (BFF must be running)
npx openapi-typescript http://localhost:8089/v3/api-docs -o src/api/schema.d.ts

# Full stack (from repo root)
docker compose up -d
export GRADLE_OPTS="-Djavax.net.ssl.trustStoreType=KeychainStore -Djavax.net.ssl.trustStore=NONE"
gradle :ledger-service:bootRun &
gradle :payment-service:bootRun &
gradle :checkout-bff:bootRun &
cd storefront-web && npm run dev
```

## What's next (not yet done)

- `npm run typecheck` / `npm run build` verification
- Vitest + MSW test setup
- Playwright e2e test (buy → assert balanced ledger transaction)
- Double-submit test (same idempotency key → one payment)
- Declined-card path (`4000000000000002`)
