# Batch 1 — Security Acceptance Checklist

**Status:** `PARTIALLY COMPLETE — NOT READY TO CLOSE`  
**Reason:** Implementation is in place across all Batch 1 code files, but **automated tests could not execute** because Python/pytest are unavailable on this host.

| # | Acceptance Criterion | Status | Code / Test Evidence |
| :---: | :--- | :---: | :--- |
| 1 | Canonical identity is server-authoritative | **PASS (static)** | `backend/core/auth.py` (`Identity`, `JWTAuthenticationProvider`, `get_current_identity`); tests in `backend/test_v3_batch1_identity_authz.py` (unexecuted). |
| 2 | Authentication fails closed | **PASS (static)** | `backend/core/auth.py`, `backend/api/digital_twin_routes.py` (all 10 routes require `digital_twin.*`). |
| 3 | JWT verification is strict | **PASS (static)** | `backend/core/auth.py`: size limit, `verify_signature`, `verify_exp`, `verify_nbf`, prod `iss`/`aud`/`tenant_id`/`workspace_id`, strict types, non-`ACTIVE` status rejected. |
| 4 | Production startup rejects insecure auth configuration | **PASS (static)** | `backend/core/config.py` + `verify_production_boot_guards()` in `backend/core/auth.py` (rejects default/short/missing key, `RS256`, `none`, empty algs, `SAGE_DEBUG=True`, wildcard CORS, dev auth). |
| 5 | Identity defaults cannot grant privileges | **PASS (static)** | `backend/core/auth.py` (`Identity`), `backend/data/schemas/authorization_contract.py` (`UserIdentity`), `to_user_identity()` status -> `REVOKED`. |
| 6 | RBAC enforcement is explicit | **PASS (static)** | `backend/services/authorization_service.py` (`UNKNOWN_PERMISSION`, strict dual-role admin separation, `predictive_maintenance.*`); `policy_routes.py`, `database_routes.py`, `digital_twin_routes.py`, `action_routes.py`. |
| 7 | Tenant isolation is enforced | **PASS (static)** | `ScopeMatcher.check_scope()`, `policy_routes.py` (cross-tenant & global policy blocked), `demand_forecasting_routes.py` (`target_tenant` enforced). |
| 8 | Workspace isolation is enforced | **PASS (static)** | `ScopeMatcher.check_scope()` (no `"*"` target), `database_routes.py`, `transaction_routes.py`, `action_routes.py`, `audit_routes.py`, `policy_routes.py`, `supplier_risk_routes.py`. |
| 9 | Plant isolation is enforced | **PASS (static)** | `get_authorized_plants()`/`is_plant_authorized()` in `backend/core/auth.py`; `outcome_evaluation_service.py`, `verification_service.py`, and P27–P33 routes. |
| 10 | Digital Twin routes are protected | **PASS (static)** | `backend/api/digital_twin_routes.py` (all 10 endpoints migrated off `_get_identity`). |
| 11 | Sensitive service operations enforce authorization | **PASS (static)** | `outcome_evaluation_service.py`, `verification_service.py`, `authorization_service.py`. |
| 12 | Repository queries enforce scope | **NOT VERIFIED** | `outcome_evaluation_service.py` scopes queries per authorized plant; `digital_twin_repository` / `action_store` / `ledger_repository` deeper persistence hardening remains partially deferred to Batches 2 & 5. |
| 13 | Security errors handled consistently | **PASS (static)** | 401/403/404 patterns applied; raw 500 strings sanitized in `database_routes.py` and `supplier_risk_routes.py`. |
| 14 | Regression tests cover security invariants | **PASS (authored)** | `backend/test_v3_batch1_identity_authz.py` covers defaults, JWT, boot guards, subprocess `RS256` proof, RBAC/SoD, Digital Twin, Policy, DB routes, PM/BR, and P39 plant isolation. |
| 15 | Relevant tests have actually executed | **BLOCKED** | Host lacks Python/pytest runtime (Windows Store stub only). **Must execute in CI or Python 3.11+ env before closing Batch 1.** |
| 16 | Complete diff inspected | **PASS** | Verified via `git status` and `git diff --stat`; no unrelated Batch 2–7 changes introduced. |
| 17 | No unrelated Batch 2–7 work introduced | **PASS** | Execution gateway, ledger hash-chaining, WebSocket, SSRF, simulator, LLM fallback, and frontend were untouched. |
