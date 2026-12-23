# SAGECOMMAND V3 — DETERMINISTIC EXECUTION GATEWAY ARCHITECTURE

## 1. Executive Summary & Architectural Role

The **Execution Gateway** (Prompt 10) establishes the single server-authoritative, deterministic final write boundary for SageCommand OS V3. Prior to Prompt 10, all physical mutation endpoints (`/api/v3/actions/{id}/execute`, `/api/v3/transactions/{id}/execute`, `/api/v3/transactions/{id}/rollback`) returned hardcoded HTTP 405 Method Not Allowed responses to safeguard the system during foundational development.

With Prompt 10, the Execution Gateway is the **ONLY** component in the entire platform authorized to execute operational mutations and modify persistent business state. All agents, copilots, WebSocket handlers, and REST controllers must submit execution requests through this gateway.

### Cardinal Architectural Invariant

$$\text{Authentication} \neq \text{Authorization} \neq \text{Policy} \neq \text{Approval} \neq \text{Transaction Plan} \neq \text{Execution} \neq \text{Verification} \neq \text{Rollback} \neq \text{Audit}$$

```text
PROPOSED ACTION / INCIDENT MITIGATION
       ↓
ACTION SCHEMA VALIDATION (Prompt 05)
       ↓
RBAC + ABAC AUTHORIZATION (Prompt 07)
       ↓
DETERMINISTIC POLICY ENGINE (Prompt 06)
       ↓
HUMAN-IN-THE-LOOP / TWO-PERSON APPROVAL (Prompt 05 / 10)
       ↓
TRANSACTION PLANNING & DRIFT VALIDATION (Prompt 09)
       ↓
═══════════════════════════════════════════════════════════════════════
  EXECUTION GATEWAY — MULTI-GATE WRITE BOUNDARY (Prompt 10)
  [Gate 01] Cryptographic Identity & Multi-tenant Context Extraction
  [Gate 02] RBAC / ABAC Permission Revalidation (action.execute / transaction.execute)
  [Gate 03] Target Scope & Boundary Matching (Tenant / Workspace / Plant)
  [Gate 04] Deterministic State Machine Validation
  [Gate 05] Cryptographic Hash & Expiry / Staleness Verification
  [Gate 06] Two-Person Rule Approval Verification (Proposer != Approver)
  [Gate 07] Immediate Pre-Execution Policy Re-Evaluation
  [Gate 08] Deterministic Idempotency Verification & Replay Protection
  [Gate 09] Concurrency Lock Acquisition (Resource / Target Mutex)
  [Gate 10] Parameterized Database Write Adapter & Simulation Defense
═══════════════════════════════════════════════════════════════════════
       ↓                                                     ↓
ATOMIC PHYSICAL MUTATION                             IMMUTABLE AUDIT RECORD
(Session DB Gateway, Zero Raw SQL)                 (Tamper-Evident SHA-256 Ledger)
```

---

## 2. Multi-Gate Execution Pipeline

Every execution request passes through ten sequential security and integrity gates before any write operation is committed. A failure at any gate halts execution immediately (fails closed):

### Gate 1: Cryptographic Identity & Multi-tenant Extraction
- Extracts authenticated identity from cryptographic JWT verification (`get_current_identity`).
- Fails closed if identity is missing, expired, or tampered.
- Strictly bounds execution context to `identity.tenant_id` and `identity.workspace_id`.

### Gate 2: RBAC & ABAC Permission Revalidation
- Enforces strict role and capability checks using `AuthorizationService.evaluate_access`:
  - Action execution requires `action.execute` (granted to `OPERATOR`, `PLANT_MANAGER`, `SAFETY_MANAGER`).
  - Transaction execution requires `transaction.execute` (granted to `OPERATOR`, `PLANT_MANAGER`, `SAFETY_MANAGER`).
  - Transaction rollback requires `transaction.rollback` (strictly restricted to `PLANT_MANAGER`, `SAFETY_MANAGER`).
- Admin users (`ADMINISTRATOR`) without operational roles are explicitly blocked from executing industrial writes.

### Gate 3: Target Scope & Isolation Matching
- Validates that the executing identity's tenant and workspace match the target action/transaction.
- Cross-tenant execution attempts trigger high-severity audit alerts (`CROSS_TENANT_EXECUTION_ATTEMPT`) and raise HTTP 403.
- Plant-level scoping (`plant_id`) is strictly enforced when defined.

### Gate 4: State Machine Guarding
- Actions must reside in `APPROVED` or `READY` status to execute.
- Transitions action lifecycle: `APPROVED/READY` $\to$ `EXECUTING` $\to$ `SUCCEEDED` (or `FAILED`).
- Transactions must reside in `READY`, `PLANNED`, or `AWAITING_EXECUTION`.
- Transitions transaction lifecycle: `READY` $\to$ `EXECUTING` $\to$ `COMMITTED` (or `FAILED`).
- Attempting to execute an already completed action/transaction returns idempotent cached results or raises HTTP 409.

### Gate 5: Canonical Hash, Envelope Consistency & Expiry Verification
- Recomputes canonical SHA-256 fingerprint covering `bound_action_hash`, `requires_approval`, `risk_level`, `system_risk_level`, `rollback_plan`, `preconditions`, `invariants`, and `expires_at`.
- Verifies outer `Transaction` envelope matches inner signed `TransactionPlan` (`ENVELOPE_PLAN_MISMATCH`) and rejects mutated/re-hashed bound `Action`s (`ACTION_HASH_DRIFT`).
- Strictly separates parse errors (`INVALID_EXPIRATION`) from TTL expiry (`TRANSACTION_EXPIRED`), re-checks expiry atomically inside `BEGIN IMMEDIATE` during claim, and re-checks again inside the operational DB write transaction right before writing and right before commit.

### Gate 6: Dual Governance & Cryptographic Approval Binding
- When `requires_approval=True`, requires `status == READY`, non-empty `approved_by`, non-empty `approval_reference`, and matching `approval_plan_hash` (`APPROVAL_BINDING_MISSING` / `APPROVAL_HASH_MISMATCH`).
- Strictly enforces the **Two-Person Rule** (`requested_by != approved_by`) atomically inside `record_approval_atomic()` and again at execution.

### Gate 7: Policy Engine Revalidation
- Invokes `PolicyService.evaluate()` immediately prior to execution; denials return `403 POLICY_VIOLATION`.

### Gate 8: Durable Scoped Idempotency
- Persists idempotency records in `execution_idempotency_v3` keyed by SHA-256 of `(tenant_id, workspace_id, user_id, session_id, action_id, transaction_id, parameters, dry_run, key)`.
- Reusing a key across a different user, session, action, or parameters returns `409 IDEMPOTENCY_CONFLICT`.

### Gate 9: Monotonic Cross-Worker Lease Fencing
- Claims `EXECUTING` / `ROLLING_BACK` atomically inside `BEGIN IMMEDIATE` (`transactions_v3`), monotonically incrementing `fencing_token`.
- Enforces `execution_fence_v3` conditional upsert + read-back inside the operational DB transaction (**mandatory in production**: missing table fails closed with `424 FENCING_TABLE_MISSING`).
- Paused or stale workers whose lease was reclaimed receive `409 LEASE_FENCED_OUT` and cannot commit late writes or overwrite `transactions_v3` / `action_store`.

### Gate 10: Parameterized Write Adapter, Live Preconditions & Verified Read-Back
- **Zero `:memory:` fallback for `REAL` writes** (`503 DB_CONNECTION_REQUIRED` / `403 DB_READ_ONLY` / `503 DB_CONNECTION_UNAVAILABLE`).
- **Runtime DDL disabled in production** (`424 TARGET_SCHEMA_MISSING`).
- **Mandatory live preconditions**: `machines` (for maintenance) and `production_lines` (for production schedules/plans) must exist, be readable, and match exactly 1 valid row — missing/unreadable/ambiguous tables fail closed (`409 PRECONDITION_FAILED`).
- **Unique-key & single-row enforcement**: Verifies a PK/UNIQUE subset covers the `WHERE` predicate (`424 NON_UNIQUE_TARGET_KEY`), reads with `fetchmany(2)` (`409 AMBIGUOUS_TARGET_ROW`), and enforces `rowcount == 1` (`404 TARGET_NOT_FOUND` / `409 AMBIGUOUS_TARGET_UPDATE`, rolling back on `> 1`).
- **Pre-commit and post-commit read-back**: Strict equality (`True != 1`), verifying PK, `plant_id`, expected mutated columns, and unchanged columns from `before_row` via `fetchmany(2)` (`POST_COMMIT_VERIFICATION_FAILED` transitions to `FAILED_OR_UNKNOWN`).
- **Durable audit requirement**: Audit ledger failure on `REAL` writes/rollbacks transitions to `FAILED_OR_UNKNOWN` and raises `500 AUDIT_PERSISTENCE_FAILED`.
- **Two-DB boundary**: `transactions_v3` (SQLite) and target operational DBs are separate (no XA/2PC). Crash recovery uses `reconcile_stale_transaction()` (two-phase fenced reconciliation).

---

## 3. Transaction Execution & Rollback Engine

### 3.1 Transaction Execution
When executing a transaction plan (`POST /api/v3/transactions/{id}/execute`):
1. Revalidates all preconditions declared in the `TransactionPlan` (e.g. inventory levels, equipment states).
2. Verifies business invariants (e.g. non-negative stock, valid ranges).
3. Acquires transaction-level concurrency locks.
4. Executes underlying operational actions via the deterministic write adapter.
5. Transitions transaction state: `READY` $\to$ `EXECUTING` $\to$ `COMMITTED`.
6. Emits tamper-evident `TRANSACTION_COMMITTED` audit event to the append-only ledger.

### 3.2 Transaction Rollback & Crash Recovery
When rolling back a transaction (`POST /api/v3/transactions/{id}/rollback`):
1. Requires explicit `transaction.rollback` permission and matching tenant/workspace/plant scope.
2. Claims `ROLLING_BACK` atomically with a monotonic `fencing_token` from `COMMITTED`, `FAILED`, `FAILED_OR_UNKNOWN`, `ROLLBACK_PENDING`, or `PARTIALLY_RECOVERED`.
3. Executes real reverse-order SQL compensation from durably persisted `before_images` inside fenced operational DB transactions (`execution_fence_v3`), verifying restored state via `fetchmany(2)` strict read-back and checkpointing each step (`RESTORED_VERIFIED` / `FAILED`).
4. Fails closed on missing preimages (`ROLLBACK_PREIMAGE_MISSING`), `DELETE` ops (`DELETE_COMPENSATION_UNSUPPORTED`), unknown ops (`UNSUPPORTED_COMPENSATION_OP`), and invalid/wildcard `plant_id` (`INVALID_PREIMAGE_METADATA`).
5. Reports honest terminal states: `ROLLED_BACK`, `PARTIALLY_RECOVERED`, or `ROLLBACK_FAILED` — never fabricates success.
6. Stuck `EXECUTING` / `ROLLING_BACK` leases from crashed workers are reconciled via `reconcile_stale_transaction()` (two-phase fenced: bumps `transactions_v3.fencing_token`, advances `execution_fence_v3` before inspecting live rows, then transitions to `ROLLED_BACK`, `ROLLBACK_PENDING`, or `FAILED_OR_UNKNOWN`).

---

## 4. API Endpoints & Interfaces

| Method | Path | Required Permission | Description |
| :--- | :--- | :--- | :--- |
| `POST` | `/api/v3/actions/{action_id}/execute` | `action.execute` | Execute approved action via gateway |
| `POST` | `/api/v3/actions/{action_id}/approve` | `action.approve` | Approve action under two-person rule |
| `POST` | `/api/v3/transactions/{transaction_id}/approve` | `transaction.approve` | Atomically bind `approval_plan_hash` under two-person rule |
| `POST` | `/api/v3/transactions/{transaction_id}/execute` | `transaction.execute` | Execute fenced transaction plan via gateway |
| `POST` | `/api/v3/transactions/{transaction_id}/rollback` | `transaction.rollback` | Execute verified before-image compensating rollback |

### WebSocket Real-time Execution
In `backend/api/websocket.py`:
- `execute` message commands are dispatched directly to `execution_gateway.execute_action`.
- `approve` message commands revalidate permissions, check the two-person rule, and transition actions to `APPROVED`.
- Execution results are broadcasted to connected clients with authoritative execution IDs and timestamps.

---

## 5. Audit & Provenance

Every invocation of the Execution Gateway records cryptographic audit events in the `AuditLedgerService`:
- `ACTION_EXECUTING` / `ACTION_EXECUTED` / `ACTION_EXECUTION_FAILED`
- `TRANSACTION_EXECUTING` / `TRANSACTION_COMMITTED` / `TRANSACTION_EXECUTION_FAILED`
- `TRANSACTION_ROLLING_BACK` / `TRANSACTION_ROLLED_BACK` / `TRANSACTION_ROLLBACK_FAILED`

All audit records compute SHA-256 integrity fingerprints over canonical serialized payloads including actor, tenant, action ID, affected rows, and execution duration.
