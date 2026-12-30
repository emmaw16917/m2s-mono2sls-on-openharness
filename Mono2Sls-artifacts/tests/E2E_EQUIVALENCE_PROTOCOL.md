# Cross-App E2E Functional Equivalence Protocol

This document describes the evaluation contract, normalization boundaries, and reporter metrics for the 6 black-box E2E suites in `Mono2Sls-artifacts/tests/e2e-test-suite-*`.

## 1. Metric Separation (Decoupled Denominators)

Each suite's `reporters/json-reporter.js` emits both granular tiers and a **decoupled functional summary** so cross-method comparisons keep a fixed denominator regardless of whether legacy auth endpoints are kept:

- **`functional`** (primary RQ1 correctness metric): `core` (`TC-*`) + `security` (`SEC-*`) + `strict` (`STRICT-*`) + `asyncSemantics` (`ASYNC-*`) + `robustness` (`ROB-*`). **Excludes `AUTH-*`.**
- **`authCompatibility`** (reported separately as an anti-pattern / compatibility column): `AUTH-*` checks gated by `capabilities.supportsAuthCompatibility`.
- **`endpointCoverage`**: deduplicated `(method, semanticPath)` coverage against `config/normalized_business_contract.json`'s `businessEndpoints`. Set `STRICT_COVERAGE=1` to fail runs (`exitCode = 2`) with any uncovered business endpoint.

## 2. Normalization Adapter Boundaries

To compare heterogeneous migration targets fairly (e.g., monolith, AWS SAM, CDK, isolated agent outputs) without penalizing benign wrapper differences, each suite uses a thin envelope adapter (`firstDefined` over `listLocation` / `objectLocation`) and an auth provider adapter (`cognito` vs `custom_jwt`).

### Allowed normalization (abstracted across targets)
- **Auth issuance**: Cognito user pool vs custom JWT `/auth/register` + `/auth/login`.
- **Outer JSON envelope**: e.g., `{ items: [...] }`, `{ data: { items: [...] } }`, or raw array `[...]` (with raw root `"$"` always evaluated **last** so wrapped objects are never misclassified as lists).
- **2xx/4xx minor variants** explicitly listed in `normalized_business_contract.json` (e.g., `[200, 201]` for creation, `[401, 403]` for unauthenticated/rejected tokens, `[403, 404]` for composite-key tenant scoping).

### Strictly pinned invariants (never normalized away)
- **HTTP 500 is never accepted** for negative/validation inputs (e.g., `shopping-cart` invalid product IDs must return `400`/`404`).
- **Hostile tokens** (`SEC-*`): malformed JWT, empty `Bearer`, `Basic`, `alg=none`, foreign HS256, expired HS256, and dev-mode headers (`x-customer-id`) must be rejected with `401`/`403`.
- **Cross-tenant & RBAC isolation**: read, update, delete, cancel, confirm, and role-scoped endpoints must prevent cross-user/cross-role access and state mutation.
- **No sensitive error leaks**: error bodies must not expose stack traces, `password_hash`, `password`, or JWT secret keys.
- **Exact business/concurrency invariants**: seat decrement/restore atomicity (`airline-booking` `ROB-05`), cart quantity & global total atomicity (`shopping-cart` `ROB-04`), distinct-item concurrent writes (`bookstore` `ROB-05`), QR token decrement (`coffee` `TC-07a`), foreign shipping pricing (`ecommerce` `TC-06c`), payment capture/cancel/amount-decrease rules (`ecommerce` `TC-24a..26a`), and idempotency checks.
- **100% business endpoint coverage** under `STRICT_COVERAGE=1`.

## 3. Verified Monolith Baseline Matrix (Moto DynamoDB, `STRICT_COVERAGE=1`)

| App | Unique Business Endpoints | `functional` Tests (excl. `AUTH-*`) | Concurrency Invariant |
| --- | ---: | ---: | --- |
| `airline-booking` | 14 | 35 | `ROB-05` (5 concurrent reserve/release) |
| `bookstore` | 11 | 28 | `ROB-05` (5 concurrent distinct cart writes) |
| `coffee` | 11 | 31 | `userId` uses `crypto.randomUUID()` |
| `ecommerce` | 26 | 44 | order/warehouse/delivery async lifecycle |
| `shopping-cart` | 8 | 24 | `ROB-04` (5 concurrent cart adds + global total) |
| `todo` | 6 | 21 | `ROB-12a` (5 concurrent creates) |
| **Total** | **76** | **183** | — |
