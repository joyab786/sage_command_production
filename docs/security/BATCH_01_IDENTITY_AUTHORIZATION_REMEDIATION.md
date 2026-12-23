# Batch 1 — Identity, Authentication, Authorization & Tenant Isolation Remediation

**Repository:** `joyab786/sage_command_production`  
**Branch:** `main`  
**Starting / Reference HEAD:** `7c539b4e8134de68518274f3a5fa702584c46250`  
**Status:** `BATCH 1 PARTIALLY COMPLETE — MORE WORK REQUIRED` (Code fixes implemented & regression tests authored; **tests NOT executed** because Python/pytest are unavailable on this host.)

---

## 1. Original Audit Finding IDs Addressed

| Finding ID | Original Defect | Remediation Implemented |
| :--- | :--- | :--- |
| **`SC-CRIT-01`** | Unauthenticated `ADMINISTRATOR` fallback on all 10 `/api/v3/digital-twin/*` routes | Removed `_get_identity(request)` fallback; enforced `Depends(require_permission("digital_twin.*"))` on all 10 routes (`digital_twin.read`, `digital_twin.manage`, `digital_twin.scenario`). |
| **`SC-CRIT-06`** | Fail-open `Identity`, `UserIdentity`, `to_user_identity()`, and JWT claim defaults | Changed `Identity` & `UserIdentity` to least-privilege fail-closed defaults (`tenant_id=""`, `workspace_id=""`, `roles=[]`, `permissions=[]`, `assigned_plants=[]`, `status="PENDING"`). Unknown status in `to_user_identity()` now maps to `UserStatus.REVOKED`. JWT rejects missing `tenant_id`/`workspace_id` in prod, defaults missing `roles`/`assigned_plants` to `[]`, enforces `verify_nbf`, rejects token >8192 chars, rejects unrecognized/non-`ACTIVE` `status`. |
| **`SC-CRIT-07`** | Empty/missing `assigned_plants` failing open to `["*"]` & multi-plant list leaks | Added canonical `get_authorized_plants()` and `is_plant_authorized()` helpers in `backend/core/auth.py`. Patched `outcome_evaluation_service.py` (`line 315` + list/metrics/context methods), `verification_service.py` (`_get_authorized_plants`), and P27–P33 routes (`confidence_uncertainty`, `decision_engine`, `evidence_explainability`, `optimization`, `sensor_fusion`, `what_if_simulation`, `sop_rag`). Sub-resource endpoints in `optimization_routes.py` and `decision_engine_routes.py` now check plant authorization. |
| **`SC-CRIT-08`** | Cross-tenant policy takeover & global shutdown policy disable in `policy_routes.py` | Migrated all routes to `require_permission("policy.read")` / `require_permission("policy.manage")`; bound `create_policy` strictly to caller's `tenant_id` (403 on foreign tenant); blocked activating/disabling global system policies (`403`) or foreign tenant policies (`404`); enforced tenant checks on `get_policy_version` and workspace check on `evaluate_action_policy`. |
| **`SC-HIGH-06`** | Prod CORS localhost default & silent `RS256` -> `HS256` rewrite | `config.py` defaults `SAGE_ALLOWED_ORIGINS`, `SAGE_AUTH_ISSUER`, `SAGE_AUTH_AUDIENCE`, and `SAGE_SECRET_KEY` to `""` in production; preserves `SAGE_JWT_ALGORITHMS` unmodified so `verify_production_boot_guards()` explicitly rejects `RS256`/`none`/empty; boot guard also rejects `SAGE_DEBUG=True` and wildcard `"*"` CORS in prod. |
| **`SC-HIGH-07`** | `rate_limiter.py` missing `Optional` import (Python 3.11 Docker crash) | Added `Optional` to `from typing import Dict, Optional, Tuple` in `backend/governance/rate_limiter.py`. |
| **`SC-MED-04`** | Legacy `require_role()` skipping ABAC status/scope; `database_routes.py` fallback import bug | Hardened `require_role()` to enforce `status == ACTIVE` and non-empty `tenant_id`/`workspace_id`. Fixed `database_routes.py` fallback imports (`db_test_rate_limiter`, `db_connect_rate_limiter`), migrated routes to `database.read` / `database.connection.create` / `database.connection.admin`, blocked caller query `workspace_id` mismatch, and sanitized 500 error responses. |
| **`SC-HIGH-08` (Authz portion only)** | `predictive_maintenance_routes.py`, `blast_radius_routes.py`, `demand_forecasting_routes.py`, `supplier_risk_routes.py` passing `Identity` instead of `UserIdentity` or calling nonexistent `decision.is_allowed()` | Registered `predictive_maintenance.{read,analyze,admin}` in `CANONICAL_PERMISSIONS` and `SYSTEM_ROLES`; switched all 4 routers to `identity.to_user_identity()`, `decision.effect != AuthzDecisionEffect.ALLOW`, and `tenant_id`/`workspace_id` boundary checks. |

---

## 2. Files Changed

### Modified (25 files)
1. `backend/governance/rate_limiter.py` — imported `Optional`.
2. `backend/core/config.py` — fail-closed prod defaults; removed silent `RS256 -> HS256` rewrite; exported `DEV_DEFAULT_SECRET_KEY`.
3. `backend/data/schemas/authorization_contract.py` — fail-closed `UserIdentity` defaults.
4. `backend/core/auth.py` — fail-closed `Identity` defaults, `to_user_identity()` status fail-closed, strict JWT claims & status checks, hardened `require_role()` / `require_permission()`, added `get_authorized_plants()` & `is_plant_authorized()`, expanded `verify_production_boot_guards()`.
5. `backend/services/authorization_service.py` — added `predictive_maintenance.*` permissions; hardened `ScopeMatcher.check_scope()` (empty tenant/workspace/plant & target `"*"` denied); explicit `UNKNOWN_PERMISSION` check; closed dual-role `ADMINISTRATOR`+operational bypass.
6. `backend/api/digital_twin_routes.py` — removed unauthenticated admin fallback; added `require_permission("digital_twin.*")` on all 10 routes.
7. `backend/services/digital_twin_service.py` — explicit least-privilege fields in `_build_identity()`.
8. `backend/api/policy_routes.py` — `require_permission("policy.read"/"policy.manage")`; strict tenant & global-policy protection.
9. `backend/api/database_routes.py` — fixed fallback imports; explicit `database.*` permissions; blocked query `workspace_id` override; sanitized 500 messages.
10. `backend/api/action_routes.py` — added `require_permission("action.read")` and `workspace_id` scoping on `list_actions`, `get_action`, `validate_action_endpoint`.
11. `backend/api/audit_routes.py` — enforced `workspace_id` match on `get_event_by_id` and `get_decision_record_endpoint`.
12. `backend/api/transaction_routes.py` — rejected caller query `workspace_id` differing from `identity.workspace_id`.
13. `backend/api/predictive_maintenance_routes.py` — fixed `to_user_identity()` & `AuthzDecisionEffect.ALLOW`.
14. `backend/api/blast_radius_routes.py` — fixed `to_user_identity()` & `AuthzDecisionEffect.ALLOW`.
15. `backend/api/demand_forecasting_routes.py` — fixed `Identity` -> `to_user_identity()`, rejected foreign `target_tenant`, included `workspace_id`.
16. `backend/api/supplier_risk_routes.py` — used `to_user_identity()`, included `workspace_id`, sanitized 500 error.
17. `backend/api/confidence_uncertainty_routes.py`, `backend/api/decision_engine_routes.py`, `backend/api/evidence_explainability_routes.py`, `backend/api/optimization_routes.py`, `backend/api/sensor_fusion_routes.py`, `backend/api/what_if_simulation_routes.py`, `backend/api/sop_rag_routes.py` — fail-closed plant checks, multi-plant list scoping, and sub-route plant checks.
18. `backend/services/outcome_evaluation_service.py` — fixed `line 315` `or ["*"]` wildcard bug and added plant scoping to list/metrics/context methods when `plant_id=None`.
19. `backend/services/verification_service.py` — removed implicit `{"*"}` wildcard grant for empty-plant admins.

### Added (3 files)
- `backend/test_v3_batch1_identity_authz.py` — focused Batch 1 regression test suite (unexecuted on this host).
- `docs/security/BATCH_01_IDENTITY_AUTHORIZATION_REMEDIATION.md` (this file).
- `docs/security/BATCH_01_SECURITY_ACCEPTANCE.md`.

---

## 3. Authentication & Authorization Architecture After Correction

```text
HTTP Request -> Authorization: Bearer <JWT>
  -> JWTAuthenticationProvider.authenticate_token()
       - size bound <= 8192, non-empty secret, explicit alg allowlist (no 'none')
       - verify_signature, verify_exp, verify_nbf (+ iss/aud required in prod)
       - strict claim types; prod requires tenant_id & workspace_id
       - missing roles -> [], missing assigned_plants -> [], permissions -> []
       - unrecognized status -> 401; non-ACTIVE status -> 403
       - returns server-authoritative Identity (ignores X-Tenant-ID/X-Workspace-ID/X-Session-ID)
  -> require_permission(perm)
       - rejects X-Plant-ID: '*'
       - AuthorizationService.evaluate(AuthorizationContext)
           1. status == ACTIVE
           2. ScopeMatcher: non-empty tenant match, workspace match (no '*'), plant match (no '*', empty denies)
           3. Separation of duties (when proposer_id supplied)
           4. clearance_level >= required_clearance
           5. data_mode guard
           6. perm in CANONICAL_PERMISSIONS (else UNKNOWN_PERMISSION)
           7. strict admin non-operational separation (even dual-role)
           8. role -> effective_permissions match
  -> Service & Repository boundaries enforce tenant/workspace/plant scope
```

---

## 4. Session Revocation Limitation
No persistent server-side JWT/session revocation store exists in the repository. Token validity currently relies on short expiration (`exp`) and `status` claims. This limitation is documented honestly and not masked with a fake in-memory store.

---

## 5. Exact Test Execution Results
- **Executed:** **NONE (0)**
- **Blocker:** No Python interpreter or `pytest` binary exists on this Windows host (only the unconfigured Windows Store stub `C:\Users\hp\AppData\Local\Microsoft\WindowsApps\python.exe`).
- **Required Next Step:** Run `pytest backend/test_v3_batch1_identity_authz.py backend/test_v3_session_fail_closed.py backend/test_v3_production_mode_matrix.py backend/test_v3_authorization.py backend/test_v3_policy_engine.py backend/test_v3_digital_twin.py` in a Python 3.11+ environment with `backend/requirements.txt` and `backend/requirements-dev.txt` installed, and update any legacy test fixtures that relied on removed fail-open `Identity()` defaults or `manager` role access to `policy.manage`/`database.connection.*`.

---

## 6. Deferred Findings (Outside Batch 1 Scope)
- **Batch 2:** `SC-CRIT-02` (SoD `action_proposer_id` mismatch & Gate 6 approval records), `SC-CRIT-03`, `SC-CRIT-04`, `SC-CRIT-09`, `SC-HIGH-01`, `SC-HIGH-17`.
- **Batch 3:** `SC-CRIT-05` (Copilot DB tool LLM args), `SC-CRIT-10` (WebSocket `id(websocket)` & approval bypass), `SC-CRIT-11` (prod simulator), `SC-CRIT-13` (SQL guardrail stack bypass), `SC-HIGH-09`, `SC-HIGH-10`, `SC-HIGH-12`.
- **Batch 4:** `SC-HIGH-02`, `SC-HIGH-03`, `SC-HIGH-04`, `SC-HIGH-05`, `SC-MED-01`, `SC-MED-02`.
- **Batch 5:** `SC-HIGH-08` (runtime `TwinEntity.current_state` bug in P14/P15), `SC-HIGH-11` (`model_version` SQL filter & immutable evals), `SC-HIGH-14`, `SC-HIGH-15`, `SC-HIGH-16`, `SC-MED-05`, `SC-MED-06`.
- **Batch 6:** Frontend auth/login UI & API integration (`SC-CRIT-14`, `SC-HIGH-18`, `SC-MED-10`).
- **Batch 7:** Multi-worker readiness, test suite rebuild, CI, docs (`SC-CRIT-12`, `SC-HIGH-13`, `SC-HIGH-19`, `SC-MED-08`, `SC-MED-09`, `SC-LOW-01..05`).
- **Bonus observation for later batch:** `backend/api/sop_rag_routes.py:114` checks `"sop_rag.admin" in user.permissions` instead of resolving RBAC role permissions; with JWT `permissions=[]`, `is_admin` is always `False` (safe fail-closed, needs RBAC resolution later).
- **Bonus observation for Batch 1 follow-up:** Legacy `backend/api/routes.py` still uses hardened `require_role(...)` (`status == ACTIVE`, non-empty tenant/workspace); migrating `/api/v3/db/*` to `database.*` permissions is tracked with Batch 4 legacy deprecation.
- **Bonus observation:** `backend/agents/{evaluator,risk_analysis,strategy,supervisor}.py` and `backend/tools/db_tools.py` still construct `Identity(...)` omitting `workspace_id`, `roles`, `assigned_plants`, `status` — under the new fail-closed defaults, those calls will safely fail closed until Batch 3 replaces them with server-bound caller context!
