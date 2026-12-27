# backend/services/execution_gateway.py
"""
SageCommand V3 — Deterministic Execution Gateway Service
Supervised final write boundary for SageCommand OS V3.

Industrial Safety Guarantees:
- Zero silent expiry bypass: parse errors and TTL expiry strictly fail closed;
  expiry is re-checked atomically inside BEGIN IMMEDIATE before physical writes.
- Zero silent :memory: fallback for REAL writes: active READ_WRITE/ADMIN session
  DB connection is mandatory (fails closed with 503/403).
- Autonomous/agent-initiated writes disabled by default unless
  SAGE_AUTONOMOUS_EXECUTION_ENABLED=true.
- Runtime CREATE TABLE DDL disabled in production (424 TARGET_SCHEMA_MISSING).
- Live precondition & AST-safe business invariant checks executed inside the
  write transaction against authoritative current DB state.
- True row counts only (zero max(rowcount, 1)); 0-row UPDATE fails closed (404).
- Explicit write_state / verification_status separation with read-back verification.
- Durable before-image capture prior to write and real compensating rollback with
  read-back verification supporting ROLLED_BACK, PARTIALLY_RECOVERED, and ROLLBACK_FAILED.
- Durable audit ledger requirement for REAL writes (audit failure transitions to
  FAILED_OR_UNKNOWN and raises 500 AUDIT_PERSISTENCE_FAILED).
- Multi-worker atomic state transitions (BEGIN IMMEDIATE) and scope-bound durable
  idempotency in transactions_v3 / execution_idempotency_v3.
"""

from datetime import datetime, timezone
import hashlib
import json
import logging
import re
import threading
from typing import Any, Dict, List, Optional, Tuple
import uuid

from sqlalchemy import inspect, text

try:
    from core import config as config_mod
    from core.auth import Identity
    from data.database_context import AccessMode, ConnectionStatus
    from data.schemas.action_contract import Action, ActionStatus, ActionType, RiskLevel
    from data.schemas.authorization_contract import (
        AuthorizationContext,
        AuthorizationScope,
        AuthzDecisionEffect,
    )
    from data.schemas.execution_contract import (
        ExecutionRequest,
        ExecutionResult,
        ExecutionStatus,
        RollbackRequest,
    )
    from data.schemas.ledger_contract import ActorType, EventCategory, EventType, LedgerActor
    from data.schemas.policy_contract import PolicyEffect, PolicyEvaluationContext
    from data.schemas.transaction_contract import Transaction, TransactionStatus
    from gateway.db_gateway import DatabaseConnectionGateway, db_gateway
    from governance.audit import log_security_event
    from services.action_store import ActionStore, action_store
    from services.audit_ledger import AuditLedgerService, audit_ledger
    from services.authorization_service import AuthorizationService, authorization_service
    from services.connection_registry import ConnectionRegistry, connection_registry
    from services.policy_service import PolicyService, policy_service
    from services.transaction_repository import TransactionRepository, transaction_repository
    from services.transaction_service import evaluate_invariant_expression
except ModuleNotFoundError:
    from backend.core import config as config_mod
    from backend.core.auth import Identity
    from backend.data.database_context import AccessMode, ConnectionStatus
    from backend.data.schemas.action_contract import Action, ActionStatus, ActionType, RiskLevel
    from backend.data.schemas.authorization_contract import (
        AuthorizationContext,
        AuthorizationScope,
        AuthzDecisionEffect,
    )
    from backend.data.schemas.execution_contract import (
        ExecutionRequest,
        ExecutionResult,
        ExecutionStatus,
        RollbackRequest,
    )
    from backend.data.schemas.ledger_contract import ActorType, EventCategory, EventType, LedgerActor
    from backend.data.schemas.policy_contract import PolicyEffect, PolicyEvaluationContext
    from backend.data.schemas.transaction_contract import Transaction, TransactionStatus
    from backend.gateway.db_gateway import DatabaseConnectionGateway, db_gateway
    from backend.governance.audit import log_security_event
    from backend.services.action_store import ActionStore, action_store
    from backend.services.audit_ledger import AuditLedgerService, audit_ledger
    from backend.services.authorization_service import AuthorizationService, authorization_service
    from backend.services.connection_registry import ConnectionRegistry, connection_registry
    from backend.services.policy_service import PolicyService, policy_service
    from backend.services.transaction_repository import TransactionRepository, transaction_repository
    from backend.services.transaction_service import evaluate_invariant_expression

logger = logging.getLogger("sagecommand.execution_gateway")

# Strict identifier regex used whenever column names are interpolated into SQL text.
_SAFE_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
# Allowlist of relational operational tables permitted in execution and compensating rollback.
_ALLOWED_OPERATIONAL_TABLES = frozenset({
    "inventory",
    "orders",
    "maintenance_schedules",
    "work_orders",
    "production_schedules",
    "production_plans",
    "supplier_orders",
    "incidents",
    "notifications",
    "slas",
})
# Tables where every operational mutation and read-back must be scoped to an explicit plant_id.
_PLANT_SCOPED_TABLES = frozenset({
    "inventory",
    "orders",
    "production_schedules",
    "production_plans",
})


class ExecutionGatewayException(Exception):
    """Base exception for Execution Gateway failures."""

    def __init__(self, status_code: int, code: str, message: str, details: Optional[Dict[str, Any]] = None):
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}
        super().__init__(message)


def _strict_eq(a: Any, b: Any) -> bool:
    """Strict equality rejecting Python's bool==int equivalence (True != 1)."""
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    return a == b


def _compute_idempotency_scope_hash(
    tenant_id: str,
    workspace_id: str,
    user_id: str,
    session_id: str,
    action_id: Optional[str],
    transaction_id: Optional[str],
    parameters: Optional[Dict[str, Any]],
    dry_run: bool,
    key: str,
) -> str:
    # Bind every idempotency key to caller, session, action/tx, parameters, and dry_run flag
    # so reusing a key across different operations is rejected with 409 IDEMPOTENCY_CONFLICT.
    canonical = {
        "tenant_id": tenant_id,
        "workspace_id": workspace_id,
        "user_id": user_id,
        "session_id": session_id,
        "action_id": action_id,
        "transaction_id": transaction_id,
        "parameters": parameters or {},
        "dry_run": bool(dry_run),
        "key": key,
    }
    raw = json.dumps(canonical, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class ExecutionGateway:
    """Deterministic supervised final write boundary for SageCommand OS V3."""

    def __init__(
        self,
        store: ActionStore = action_store,
        tx_repo: TransactionRepository = transaction_repository,
        auth_svc: AuthorizationService = authorization_service,
        pol_svc: PolicyService = policy_service,
        gateway: DatabaseConnectionGateway = db_gateway,
        conn_reg: ConnectionRegistry = connection_registry,
        ledger: AuditLedgerService = audit_ledger,
    ):
        self.store = store
        self.tx_repo = tx_repo
        self.auth_svc = auth_svc
        self.pol_svc = pol_svc
        self.gateway = gateway
        self.conn_reg = conn_reg
        self.ledger = ledger

        self._lock = threading.RLock()
        self._concurrency_locks: Dict[str, threading.Lock] = {}
        self._active_executions: set = set()
        self._worker_id = f"worker_{uuid.uuid4().hex[:8]}"

    def _get_resource_lock(self, resource_key: str) -> threading.Lock:
        with self._lock:
            if resource_key not in self._concurrency_locks:
                self._concurrency_locks[resource_key] = threading.Lock()
            return self._concurrency_locks[resource_key]

    def clear_cache(self):
        """Clears transient in-process lock structures (used for test isolation)."""
        with self._lock:
            self._concurrency_locks.clear()
            self._active_executions.clear()

    # ------------------------------------------------------------------
    # Shared helpers (idempotency, DB engine resolution, audit)
    # ------------------------------------------------------------------

    def _check_durable_idempotency(
        self,
        tenant_id: str,
        workspace_id: str,
        key: Optional[str],
        scope_hash: str,
    ) -> Optional[ExecutionResult]:
        if not key:
            return None
        rec = self.tx_repo.get_idempotency_record(tenant_id, workspace_id, key)
        if not rec:
            return None
        if rec["scope_hash"] != scope_hash:
            raise ExecutionGatewayException(
                409,
                "IDEMPOTENCY_CONFLICT",
                "Idempotency key is already bound to a different user, session, action, or parameters.",
            )
        return ExecutionResult.model_validate_json(rec["result_json"])

    def _resolve_rw_engine(self, tenant_id: str, workspace_id: str, session_id: str):
        """Resolves an active READ_WRITE/ADMIN session DB engine.

        NEVER falls back to sqlite:///:memory: for REAL execution or rollback.
        """
        active_conns = self.conn_reg.list_for_session(
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            session_id=session_id,
        )
        connected = [c for c in active_conns if c.status == ConnectionStatus.CONNECTED]
        if not connected:
            raise ExecutionGatewayException(
                503,
                "DB_CONNECTION_REQUIRED",
                "No active connected database engine registered for this session. REAL execution fails closed.",
            )

        rw_conns = [c for c in connected if c.access_mode in (AccessMode.READ_WRITE, AccessMode.ADMIN)]
        if not rw_conns:
            raise ExecutionGatewayException(
                403,
                "DB_READ_ONLY",
                "Session database connection is READ_ONLY. Explicit READ_WRITE or ADMIN access mode is required.",
            )

        # Prefer most recently added/used RW connection in the caller's session.
        chosen = rw_conns[-1]
        try:
            _, engine, _, _ = self.gateway.manager.get_connection(
                tenant_id=chosen.tenant_id,
                workspace_id=chosen.workspace_id,
                session_id=chosen.session_id,
                connection_id=chosen.connection_id,
            )
        except Exception as exc:
            log_security_event(
                "DB_CONNECTION_UNAVAILABLE",
                {
                    "tenant_id": tenant_id,
                    "workspace_id": workspace_id,
                    "session_id": session_id,
                    "connection_id": chosen.connection_id,
                    "error": type(exc).__name__,
                },
                severity="ERROR",
            )
            raise ExecutionGatewayException(
                503,
                "DB_CONNECTION_UNAVAILABLE",
                "Database connection became unavailable prior to execution.",
            )

        if engine is None:
            raise ExecutionGatewayException(
                503,
                "DB_CONNECTION_UNAVAILABLE",
                "Database engine handle is unavailable.",
            )
        return engine, chosen

    def _assert_autonomous_allowed(self, identity: Identity, req: ExecutionRequest) -> None:
        # Treat both explicit autonomous=True flags and `agent_*` identities as autonomous writes.
        is_autonomous = bool(req.autonomous) or str(identity.user_id).startswith("agent_")
        if is_autonomous and not config_mod.SAGE_AUTONOMOUS_EXECUTION_ENABLED:
            log_security_event(
                "AUTONOMOUS_EXECUTION_BLOCKED",
                {"user_id": identity.user_id, "action_id": req.action_id, "transaction_id": req.transaction_id},
                severity="WARNING",
            )
            raise ExecutionGatewayException(
                403,
                "AUTONOMOUS_EXECUTION_DISABLED",
                "Autonomous/agent-initiated writes are disabled. Supervised human authorization is required.",
            )

    def _verify_envelope_matches_plan(self, tx: Transaction) -> None:
        """Ensures outer mutable Transaction envelope matches signed inner TransactionPlan."""
        if not tx.plan:
            return
        if (
            tx.tenant_id != tx.plan.tenant_id
            or tx.workspace_id != tx.plan.workspace_id
            or tx.action_id != tx.plan.action_id
            or tx.plant_id != tx.plan.plant_id
            or str(tx.data_mode).upper() != str(tx.plan.data_mode).upper()
            or tx.expires_at != tx.plan.expires_at
        ):
            self.tx_repo.update_status(
                tx.transaction_id, tx.tenant_id, TransactionStatus.FAILED,
                failure_reason="Envelope-to-plan field mismatch",
                failure_code="ENVELOPE_PLAN_MISMATCH",
            )
            raise ExecutionGatewayException(
                400,
                "ENVELOPE_PLAN_MISMATCH",
                "Transaction envelope fields do not match the canonical signed plan.",
            )

    def _verify_plan_expiry(self, tx: Transaction, tenant_id: str) -> None:
        """Strictly verifies TTL expiry on BOTH tx.expires_at and tx.plan.expires_at.
        Never swallows parse errors or ExecutionGatewayException.
        """
        # Check both outer tx.expires_at and inner plan.expires_at; parse failures never pass.
        candidates = []
        if tx.expires_at:
            candidates.append(tx.expires_at)
        if tx.plan and tx.plan.expires_at and tx.plan.expires_at != tx.expires_at:
            candidates.append(tx.plan.expires_at)
        now_dt = datetime.now(timezone.utc)
        for raw_exp in candidates:
            try:
                exp_dt = datetime.fromisoformat(str(raw_exp).replace("Z", "+00:00"))
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            except (ValueError, TypeError) as parse_err:
                # Only catch timestamp parsing errors — ExecutionGatewayException is raised outside try.
                self.tx_repo.update_status(
                    tx.transaction_id,
                    tenant_id,
                    TransactionStatus.FAILED,
                    failure_reason=f"Invalid expiration timestamp: {parse_err}",
                    failure_code="INVALID_EXPIRATION",
                )
                raise ExecutionGatewayException(
                    400,
                    "INVALID_EXPIRATION",
                    f"Transaction '{tx.transaction_id}' has an invalid expiration timestamp.",
                )

            if now_dt > exp_dt:
                self.tx_repo.update_status(
                    tx.transaction_id,
                    tenant_id,
                    TransactionStatus.EXPIRED,
                    failure_reason="TTL expired",
                    failure_code="TRANSACTION_EXPIRED",
                )
                tx.status = TransactionStatus.EXPIRED
                raise ExecutionGatewayException(
                    400,
                    "TRANSACTION_EXPIRED",
                    f"Transaction '{tx.transaction_id}' expired at {raw_exp}.",
                )

    # =========================================================================
    # ACTION EXECUTION PIPELINE
    # =========================================================================

    def execute_action(
        self,
        action_id: str,
        identity: Identity,
        request: Optional[ExecutionRequest] = None,
    ) -> ExecutionResult:
        """Executes a single structured action through the deterministic 10-gate pipeline."""
        req = request or ExecutionRequest(action_id=action_id)

        # Gate 1: Identity & Authentication Integrity
        if not identity or not identity.user_id:
            raise ExecutionGatewayException(401, "UNAUTHENTICATED", "Authentication identity required for execution.")
        if not identity.session_id:
            log_security_event(
                "EXECUTION_AUTHORIZATION_DENIED",
                {"user_id": identity.user_id, "action_id": action_id, "reason": "Missing required session context."},
                severity="WARNING",
            )
            raise ExecutionGatewayException(401, "MISSING_SESSION", "Session context required for action execution.")
        self._assert_autonomous_allowed(identity, req)

        # Gate 3a: Lookup Action (tenant-scoped first; separate cross-tenant probe returns 403 vs 404)
        action = self.store.get_by_id(action_id, identity.tenant_id)
        if not action:
            cross_tenant = self.store.find_existing_by_id(action_id)
            if cross_tenant:
                log_security_event(
                    "CROSS_TENANT_EXECUTION_ATTEMPT",
                    {"user_id": identity.user_id, "action_id": action_id, "target_tenant": cross_tenant.tenant_id},
                    severity="WARNING",
                )
                raise ExecutionGatewayException(403, "TENANT_MISMATCH", "Access Denied: Cross-tenant action execution prohibited.")
            raise ExecutionGatewayException(404, "ACTION_NOT_FOUND", f"Action '{action_id}' not found.")

        # Gate 3b: Tenant & Workspace Scope Matching
        if action.tenant_id != identity.tenant_id:
            raise ExecutionGatewayException(403, "TENANT_MISMATCH", "Action tenant does not match caller tenant.")
        if action.workspace_id and identity.workspace_id and action.workspace_id != identity.workspace_id:
            raise ExecutionGatewayException(403, "WORKSPACE_MISMATCH", "Action workspace does not match caller workspace.")

        dry_run = bool(req.dry_run or (action.data_mode.upper() == "SIMULATION"))
        ws_id = action.workspace_id or identity.workspace_id
        effective_idempotency_key = req.idempotency_key
        scope_hash = (
            _compute_idempotency_scope_hash(
                identity.tenant_id, ws_id, identity.user_id, identity.session_id,
                action_id, None, action.parameters, dry_run, effective_idempotency_key,
            )
            if effective_idempotency_key
            else ""
        )

        # Gate 8: Durable Scope-Bound Idempotency Check
        if effective_idempotency_key:
            cached = self._check_durable_idempotency(identity.tenant_id, ws_id, effective_idempotency_key, scope_hash)
            if cached is not None:
                return cached

        # Gate 2: Authorization & Separation of Duties (pure ADMINISTRATOR cannot execute writes)
        caller_roles = [r.upper() for r in (getattr(identity, "roles", []) or [])]
        if "ADMINISTRATOR" in caller_roles and not any(
            r in ("OPERATOR", "PLANT_MANAGER", "MAINTENANCE_ENGINEER", "SUPPLY_CHAIN_MANAGER") for r in caller_roles
        ):
            log_security_event(
                "ADMIN_OPERATIONAL_EXECUTION_BLOCKED",
                {"user_id": identity.user_id, "action_id": action_id, "roles": caller_roles},
                severity="WARNING",
            )
            raise ExecutionGatewayException(
                403,
                "ADMIN_OPERATIONAL_DENIED",
                "Administrative separation of duties: ADMINISTRATOR role is strictly non-operational and cannot execute actions.",
            )

        target_plant = getattr(action.target, "plant_id", None)
        authz_scope = AuthorizationScope(
            tenant_id=identity.tenant_id,
            workspace_id=ws_id,
            session_id=identity.session_id,
            plant_id=target_plant,
        )
        authz_decision = self.auth_svc.evaluate(
            AuthorizationContext(
                identity=identity.to_user_identity(),
                required_permission="action.execute",
                scope=authz_scope,
                data_mode=action.data_mode,
            )
        )
        if authz_decision.effect == AuthzDecisionEffect.DENY:
            log_security_event(
                "EXECUTION_AUTHORIZATION_DENIED",
                {"user_id": identity.user_id, "action_id": action_id, "reason": authz_decision.reason},
                severity="WARNING",
            )
            raise ExecutionGatewayException(403, "AUTHORIZATION_DENIED", authz_decision.reason)

        # Gate 4: State Machine Validation
        if action.status == ActionStatus.EXECUTING:
            raise ExecutionGatewayException(409, "ALREADY_EXECUTING", f"Action '{action_id}' is currently executing.")
        if action.status == ActionStatus.SUCCEEDED:
            raise ExecutionGatewayException(409, "ALREADY_COMPLETED", f"Action '{action_id}' has already succeeded.")
        if action.status in (
            ActionStatus.CANCELLED, ActionStatus.FAILED, ActionStatus.ROLLED_BACK,
            ActionStatus.REJECTED, ActionStatus.EXPIRED, ActionStatus.STALE,
        ):
            raise ExecutionGatewayException(
                400, "INVALID_STATE", f"Action '{action_id}' cannot be executed in status '{action.status.value}'."
            )

        # Gate 5: Cryptographic Integrity Verification
        expected_hash = action.compute_hash()
        if action.action_hash and action.action_hash != expected_hash:
            self.store.update_status(action_id, identity.tenant_id, ActionStatus.STALE)
            log_security_event(
                "ACTION_HASH_TAMPER_DETECTED",
                {"user_id": identity.user_id, "action_id": action_id, "expected": expected_hash, "actual": action.action_hash},
                severity="CRITICAL",
            )
            raise ExecutionGatewayException(
                400, "INTEGRITY_VIOLATION", "Action integrity verification failed: hash mismatch or tampering detected."
            )

        # Gate 6: Approval Verification
        needs_approval = action.requires_approval or (action.system_risk_level in (RiskLevel.HIGH, RiskLevel.CRITICAL))
        if needs_approval and action.status != ActionStatus.APPROVED:
            raise ExecutionGatewayException(
                400,
                "APPROVAL_REQUIRED",
                f"Action '{action_id}' requires explicit approval before execution (current status: '{action.status.value}').",
            )

        # Gate 7: Policy Engine Revalidation
        pol_decision = self.pol_svc.evaluate(
            action,
            PolicyEvaluationContext(
                tenant_id=identity.tenant_id,
                workspace_id=ws_id,
                session_id=identity.session_id,
                user_id=identity.user_id,
                roles=getattr(identity, "roles", []),
                plant_id=target_plant,
            ),
            persist_decision=False,
        )
        if pol_decision.decision == PolicyEffect.DENY:
            log_security_event(
                "EXECUTION_POLICY_REJECTED",
                {"user_id": identity.user_id, "action_id": action_id, "reason": pol_decision.explanation},
                severity="WARNING",
            )
            raise ExecutionGatewayException(403, "POLICY_VIOLATION", f"Policy revalidation denied execution: {pol_decision.explanation}")

        # Gate 9: Concurrency Lock Acquisition (in-process lock preventing duplicate concurrent action writes)
        resource_key = f"{action.tenant_id}:{ws_id}:{action.target.resource_type.value}:{action.target.resource_id}"
        lock = self._get_resource_lock(resource_key)
        if not lock.acquire(blocking=False):
            raise ExecutionGatewayException(
                409, "CONCURRENT_EXECUTION", f"Target resource '{action.target.resource_id}' is currently locked."
            )

        with self._lock:
            if action_id in self._active_executions:
                lock.release()
                raise ExecutionGatewayException(409, "ALREADY_EXECUTING", f"Action '{action_id}' is already executing.")
            self._active_executions.add(action_id)

        start_time = datetime.now(timezone.utc).isoformat()
        execution_id = f"exec_{uuid.uuid4().hex[:12]}"
        correlation_id = action.incident_id or action.mission_id or action.action_id
        self.store.update_status(action_id, identity.tenant_id, ActionStatus.EXECUTING)

        try:
            # Gate 10: Physical Database Write Boundary (verified read-back + before-images)
            affected_rows, output_payload, before_images, write_state = self._execute_deterministic_adapter(
                action=action,
                identity=identity,
                dry_run=dry_run,
            )

            end_time = datetime.now(timezone.utc).isoformat()

            # Durable Audit Logging (REAL writes cannot silently succeed without durable audit evidence)
            audit_ref = None
            audit_persisted = False
            try:
                actor = LedgerActor(
                    actor_type=ActorType.AGENT if identity.user_id.startswith("agent_") else ActorType.USER,
                    actor_id=identity.user_id,
                    acting_user_id=identity.user_id,
                    roles=getattr(identity, "roles", []),
                )
                ledger_entry = self.ledger.record_event(
                    event_type=EventType.ACTION_EXECUTED.value,
                    actor=actor,
                    tenant_id=action.tenant_id,
                    workspace_id=ws_id,
                    session_id=identity.session_id,
                    plant_id=target_plant,
                    category=EventCategory.ACTION,
                    action_id=action.action_id,
                    correlation_id=correlation_id,
                    request_id=execution_id,
                    resource_type=action.target.resource_type.value,
                    resource_id=action.target.resource_id,
                    data_mode="SIMULATION" if dry_run else action.data_mode,
                    payload={
                        "execution_id": execution_id,
                        "affected_rows": affected_rows,
                        "dry_run": dry_run,
                        "write_state": write_state,
                        "before_images": before_images,
                        "parameters": action.parameters,
                        "output": output_payload,
                    },
                )
                audit_ref = getattr(ledger_entry, "event_hash", None)
                audit_persisted = True
            except Exception as audit_err:
                if not dry_run:
                    self.store.update_status(action_id, identity.tenant_id, ActionStatus.FAILED)
                    log_security_event(
                        "EXECUTION_AUDIT_FAILED",
                        {"execution_id": execution_id, "action_id": action_id, "user_id": identity.user_id, "error": str(audit_err)},
                        severity="CRITICAL",
                    )
                    raise ExecutionGatewayException(
                        500,
                        "AUDIT_PERSISTENCE_FAILED",
                        "Operational write committed but durable audit ledger persistence failed. Status marked FAILED_OR_UNKNOWN for manual reconciliation.",
                        details={"execution_id": execution_id, "write_state": "FAILED_OR_UNKNOWN", "audit_persisted": False},
                    )
                logger.warning(f"Audit ledger recording warning in dry-run: {audit_err}")

            self.store.update_status(action_id, identity.tenant_id, ActionStatus.SUCCEEDED)

            ver_status = "NOT_APPLICABLE" if dry_run else write_state
            result = ExecutionResult(
                execution_id=execution_id,
                action_id=action.action_id,
                transaction_id=None,
                status=ExecutionStatus.SUCCEEDED,
                started_at=start_time,
                completed_at=end_time,
                actor_id=identity.user_id,
                tenant_id=action.tenant_id,
                workspace_id=ws_id,
                session_id=identity.session_id,
                target=action.target.model_dump(),
                affected_resources=[action.target.model_dump()],
                affected_rows=affected_rows,
                write_state=write_state,
                verification_status=ver_status,
                rollback_status="NOT_REQUESTED",
                audit_persisted=audit_persisted,
                before_images=before_images,
                correlation_id=correlation_id,
                audit_reference=audit_ref,
                data_mode="SIMULATION" if dry_run else action.data_mode,
                output_payload=output_payload,
            )

            if effective_idempotency_key:
                try:
                    self.tx_repo.save_idempotency_record(
                        tenant_id=identity.tenant_id,
                        workspace_id=ws_id,
                        idempotency_key=effective_idempotency_key,
                        scope_hash=scope_hash,
                        action_id=action.action_id,
                        transaction_id=None,
                        user_id=identity.user_id,
                        session_id=identity.session_id,
                        result_json=result.model_dump_json(),
                    )
                except ValueError as idemp_err:
                    raise ExecutionGatewayException(409, "IDEMPOTENCY_CONFLICT", str(idemp_err))

            log_security_event(
                "ACTION_EXECUTION_SUCCEEDED",
                {
                    "execution_id": execution_id,
                    "action_id": action_id,
                    "user_id": identity.user_id,
                    "affected_rows": affected_rows,
                    "write_state": write_state,
                    "dry_run": dry_run,
                },
                severity="INFO",
            )
            return result

        except ExecutionGatewayException as gw_err:
            # Never swallow or rewrite intentional gateway rejections (400/403/404/409/424/503)
            if gw_err.code == "POST_COMMIT_VERIFICATION_FAILED":
                log_security_event(
                    "POST_COMMIT_VERIFICATION_FAILED",
                    {"execution_id": execution_id, "action_id": action_id, "user_id": identity.user_id, "error": gw_err.message},
                    severity="CRITICAL",
                )
            cur = self.store.get_by_id(action_id, identity.tenant_id)
            if cur and cur.status == ActionStatus.EXECUTING:
                self.store.update_status(action_id, identity.tenant_id, ActionStatus.FAILED)
            raise
        except Exception as exec_err:
            logger.error(f"Action execution error: {exec_err}", exc_info=True)
            self.store.update_status(action_id, identity.tenant_id, ActionStatus.FAILED)
            log_security_event(
                "ACTION_EXECUTION_FAILED",
                {"execution_id": execution_id, "action_id": action_id, "user_id": identity.user_id, "error": str(exec_err)},
                severity="ERROR",
            )
            raise ExecutionGatewayException(500, "EXECUTION_FAILED", f"Operational execution failed: {str(exec_err)}")
        finally:
            with self._lock:
                self._active_executions.discard(action_id)
            lock.release()

    # =========================================================================
    # TRANSACTION EXECUTION PIPELINE
    # =========================================================================

    def execute_transaction(
        self,
        transaction_id: str,
        identity: Identity,
        request: Optional[ExecutionRequest] = None,
    ) -> ExecutionResult:
        """Executes a planned transaction atomically across workers with strict expiry & verification."""
        req = request or ExecutionRequest(transaction_id=transaction_id)

        # Gate 1: Identity & Authentication Integrity
        if not identity or not identity.user_id:
            raise ExecutionGatewayException(401, "UNAUTHENTICATED", "Authentication identity required for execution.")
        if not identity.session_id:
            log_security_event(
                "EXECUTION_AUTHORIZATION_DENIED",
                {"user_id": identity.user_id, "transaction_id": transaction_id, "reason": "Missing required session context."},
                severity="WARNING",
            )
            raise ExecutionGatewayException(401, "MISSING_SESSION", "Session context required for transaction execution.")
        self._assert_autonomous_allowed(identity, req)

        # Gate 3: Lookup Transaction
        tx = self.tx_repo.get_by_id(transaction_id, identity.tenant_id)
        if not tx:
            raise ExecutionGatewayException(404, "TRANSACTION_NOT_FOUND", f"Transaction '{transaction_id}' not found.")
        if tx.workspace_id and identity.workspace_id and tx.workspace_id != identity.workspace_id:
            raise ExecutionGatewayException(403, "WORKSPACE_MISMATCH", "Transaction workspace does not match caller workspace.")

        dry_run = bool(req.dry_run or (tx.data_mode.upper() == "SIMULATION"))
        ws_id = tx.workspace_id or identity.workspace_id
        effective_idempotency_key = req.idempotency_key
        scope_hash = (
            _compute_idempotency_scope_hash(
                identity.tenant_id, ws_id, identity.user_id, identity.session_id,
                tx.action_id, transaction_id, tx.plan.parameters if tx.plan else {},
                dry_run, effective_idempotency_key,
            )
            if effective_idempotency_key
            else ""
        )

        # Gate 8: Durable Scope-Bound Idempotency Check
        if effective_idempotency_key:
            cached = self._check_durable_idempotency(identity.tenant_id, ws_id, effective_idempotency_key, scope_hash)
            if cached is not None:
                return cached

        # Gate 2: Authorization Revalidation
        caller_roles = [r.upper() for r in (getattr(identity, "roles", []) or [])]
        if "ADMINISTRATOR" in caller_roles and not any(
            r in ("OPERATOR", "PLANT_MANAGER", "MAINTENANCE_ENGINEER", "SUPPLY_CHAIN_MANAGER") for r in caller_roles
        ):
            raise ExecutionGatewayException(
                403,
                "ADMIN_OPERATIONAL_DENIED",
                "Administrative separation of duties: ADMINISTRATOR role cannot execute transactions.",
            )

        tx_plant = tx.plant_id or ((tx.plan.target or {}).get("plant_id") if tx.plan else None)
        authz_decision = self.auth_svc.evaluate(
            AuthorizationContext(
                identity=identity.to_user_identity(),
                required_permission="transaction.execute",
                scope=AuthorizationScope(
                    tenant_id=identity.tenant_id,
                    workspace_id=ws_id,
                    session_id=identity.session_id,
                    plant_id=tx_plant,
                ),
                data_mode=tx.data_mode,
            )
        )
        if authz_decision.effect == AuthzDecisionEffect.DENY:
            raise ExecutionGatewayException(403, "AUTHORIZATION_DENIED", authz_decision.reason)

        # Gate 4: State Machine Pre-Check
        if tx.status == TransactionStatus.EXECUTING:
            raise ExecutionGatewayException(409, "ALREADY_EXECUTING", f"Transaction '{transaction_id}' is currently executing.")
        if tx.status == TransactionStatus.COMMITTED:
            if tx.execution_result_json:
                return ExecutionResult.model_validate_json(tx.execution_result_json)
            raise ExecutionGatewayException(409, "ALREADY_COMMITTED", f"Transaction '{transaction_id}' has already been committed.")
        if tx.status not in (TransactionStatus.READY, TransactionStatus.PLANNED, TransactionStatus.AWAITING_EXECUTION):
            raise ExecutionGatewayException(
                400, "INVALID_STATE", f"Transaction '{transaction_id}' cannot be executed in status '{tx.status.value}'."
            )

        # Gate 5: Full Canonical Hash Integrity, Envelope Consistency & Expiry (NEVER swallowed)
        # Re-hash the persisted plan and compare against both stored plan hash and outer envelope.
        self._verify_envelope_matches_plan(tx)
        computed_hash = None
        if tx.plan:
            computed_hash = tx.plan.compute_hash()
            if tx.plan.transaction_plan_hash and tx.plan.transaction_plan_hash != computed_hash:
                self.tx_repo.update_status(
                    transaction_id, identity.tenant_id, TransactionStatus.FAILED,
                    failure_reason="Plan hash integrity mismatch", failure_code="INTEGRITY_VIOLATION",
                )
                raise ExecutionGatewayException(400, "INTEGRITY_VIOLATION", "Transaction hash integrity mismatch.")

        self._verify_plan_expiry(tx, identity.tenant_id)

        # Gate 6: Traceable Approval Verification (strictly fail-closed on missing approval_plan_hash or reference)
        if tx.plan and tx.plan.requires_approval:
            if tx.status != TransactionStatus.READY or not tx.approved_by:
                raise ExecutionGatewayException(
                    400, "APPROVAL_REQUIRED", f"Transaction '{transaction_id}' requires explicit approval before execution."
                )
            if not tx.approval_reference or not tx.approval_plan_hash:
                raise ExecutionGatewayException(
                    400, "APPROVAL_BINDING_MISSING", "Transaction lacks cryptographic approval_plan_hash or approval_reference."
                )
            if tx.requested_by and tx.approved_by == tx.requested_by:
                raise ExecutionGatewayException(
                    403, "TWO_PERSON_RULE_VIOLATION", "Requester cannot approve their own transaction."
                )
            if computed_hash and tx.approval_plan_hash != computed_hash:
                raise ExecutionGatewayException(
                    400, "APPROVAL_HASH_MISMATCH", "Transaction plan changed after approval; re-approval required."
                )

        # Gate 9: Cross-Worker Atomic Claim (BEGIN IMMEDIATE) — also atomically re-checks expiry & issues fencing token!
        allowed_states = [TransactionStatus.READY] if (tx.plan and tx.plan.requires_approval) else [
            TransactionStatus.READY, TransactionStatus.PLANNED, TransactionStatus.AWAITING_EXECUTION
        ]
        claimed, claim_reason, cur_status, fencing_token = self.tx_repo.claim_for_execution_atomic(
            transaction_id=transaction_id,
            tenant_id=identity.tenant_id,
            workspace_id=ws_id,
            allowed_statuses=allowed_states,
            worker_id=self._worker_id,
        )
        if not claimed:
            if claim_reason == "EXPIRED":
                raise ExecutionGatewayException(400, "TRANSACTION_EXPIRED", f"Transaction '{transaction_id}' expired before execution.")
            if claim_reason == "INVALID_EXPIRATION":
                raise ExecutionGatewayException(400, "INVALID_EXPIRATION", f"Transaction '{transaction_id}' has an invalid expiration timestamp.")
            if claim_reason == "RACE_CONFLICT" or cur_status == TransactionStatus.EXECUTING.value:
                raise ExecutionGatewayException(409, "ALREADY_EXECUTING", f"Transaction '{transaction_id}' is already claimed by another worker.")
            if claim_reason == "ENVELOPE_PLAN_MISMATCH":
                raise ExecutionGatewayException(400, "ENVELOPE_PLAN_MISMATCH", "Transaction envelope does not match bound plan.")
            if claim_reason == "WORKSPACE_MISMATCH":
                raise ExecutionGatewayException(403, "WORKSPACE_MISMATCH", "Transaction workspace mismatch.")
            if claim_reason == "NOT_FOUND":
                raise ExecutionGatewayException(404, "TRANSACTION_NOT_FOUND", f"Transaction '{transaction_id}' not found.")
            raise ExecutionGatewayException(400, "INVALID_STATE", f"Transaction cannot execute in status '{cur_status}'.")

        start_time = datetime.now(timezone.utc).isoformat()
        execution_id = f"exec_tx_{uuid.uuid4().hex[:10]}"
        correlation_id = tx.correlation_id or tx.transaction_id

        try:
            action = self.store.get_by_id(tx.action_id, identity.tenant_id) if tx.action_id else None
            if not action:
                raise ExecutionGatewayException(404, "ACTION_NOT_FOUND", f"Bound action '{tx.action_id}' not found.")

            # Gate 7: Policy Engine Revalidation on bound action
            pol_decision = self.pol_svc.evaluate(
                action,
                PolicyEvaluationContext(
                    tenant_id=identity.tenant_id,
                    workspace_id=ws_id,
                    session_id=identity.session_id,
                    user_id=identity.user_id,
                    roles=getattr(identity, "roles", []),
                    plant_id=tx_plant,
                ),
                persist_decision=False,
            )
            if pol_decision.decision == PolicyEffect.DENY:
                raise ExecutionGatewayException(403, "POLICY_VIOLATION", f"Policy revalidation denied execution: {pol_decision.explanation}")

            # Re-verify action integrity AND bound_action_hash (catches tamper + re-hash after planning/approval)
            cur_action_hash = action.compute_hash()
            if action.action_hash and action.action_hash != cur_action_hash:
                raise ExecutionGatewayException(400, "INTEGRITY_VIOLATION", "Bound action hash mismatch.")
            if tx.plan and tx.plan.bound_action_hash and cur_action_hash != tx.plan.bound_action_hash:
                raise ExecutionGatewayException(
                    400, "ACTION_HASH_DRIFT", "Bound action changed since transaction plan creation (even after re-hashing)."
                )

            # Gate 10: Physical Database Write Boundary (two-DB coordinated saga; NOT single XA tx):
            # Re-checks expiry inside operational DB transaction immediately before write & commit,
            # durably persists before-images, and performs pre- AND post-commit read-back verification.
            self.store.update_status(action.action_id, identity.tenant_id, ActionStatus.EXECUTING)
            exp_candidates = [c for c in (tx.expires_at, tx.plan.expires_at if tx.plan else None) if c]
            affected_rows, output_payload, before_images, write_state = self._execute_deterministic_adapter(
                action=action,
                identity=identity,
                dry_run=dry_run,
                persist_before_images_for_tx=(transaction_id, identity.tenant_id),
                expiry_candidates=exp_candidates,
                fencing_context=(transaction_id, identity.tenant_id, self._worker_id, fencing_token, TransactionStatus.EXECUTING.value),
            )
            end_time = datetime.now(timezone.utc).isoformat()

            # Durable Audit Logging (REAL writes fail loudly to FAILED_OR_UNKNOWN if audit fails)
            audit_ref = None
            audit_persisted = False
            try:
                actor = LedgerActor(
                    actor_type=ActorType.AGENT if identity.user_id.startswith("agent_") else ActorType.USER,
                    actor_id=identity.user_id,
                    acting_user_id=identity.user_id,
                    roles=getattr(identity, "roles", []),
                )
                ledger_entry = self.ledger.record_event(
                    event_type=EventType.TRANSACTION_COMMITTED.value,
                    actor=actor,
                    tenant_id=tx.tenant_id,
                    workspace_id=ws_id,
                    session_id=identity.session_id,
                    plant_id=tx_plant,
                    category=EventCategory.TRANSACTION,
                    action_id=tx.action_id,
                    correlation_id=correlation_id,
                    request_id=execution_id,
                    resource_type="transaction",
                    resource_id=tx.transaction_id,
                    data_mode="SIMULATION" if dry_run else tx.data_mode,
                    payload={
                        "execution_id": execution_id,
                        "affected_rows": affected_rows,
                        "dry_run": dry_run,
                        "write_state": write_state,
                        "before_images": before_images,
                        "output": output_payload,
                    },
                )
                audit_ref = getattr(ledger_entry, "event_hash", None)
                audit_persisted = True
            except Exception as audit_err:
                if not dry_run:
                    self.store.update_status(action.action_id, identity.tenant_id, ActionStatus.FAILED)
                    self.tx_repo.record_execution_outcome_atomic(
                        transaction_id=transaction_id,
                        tenant_id=identity.tenant_id,
                        status=TransactionStatus.FAILED_OR_UNKNOWN,
                        failure_reason=f"Write committed but audit persistence failed: {audit_err}",
                        failure_code="AUDIT_PERSISTENCE_FAILED",
                        expected_worker_id=self._worker_id,
                        expected_fencing_token=fencing_token,
                    )
                    log_security_event(
                        "EXECUTION_AUDIT_FAILED",
                        {"execution_id": execution_id, "transaction_id": transaction_id, "error": str(audit_err)},
                        severity="CRITICAL",
                    )
                    raise ExecutionGatewayException(
                        500,
                        "AUDIT_PERSISTENCE_FAILED",
                        "Transaction write committed but durable audit ledger persistence failed. Marked FAILED_OR_UNKNOWN.",
                        details={"execution_id": execution_id, "write_state": "FAILED_OR_UNKNOWN", "audit_persisted": False},
                    )
                logger.warning(f"Audit ledger warning in dry-run: {audit_err}")

            ver_status = "NOT_APPLICABLE" if dry_run else write_state
            result = ExecutionResult(
                execution_id=execution_id,
                action_id=tx.action_id or tx.transaction_id,
                transaction_id=tx.transaction_id,
                status=ExecutionStatus.SUCCEEDED,
                started_at=start_time,
                completed_at=end_time,
                actor_id=identity.user_id,
                tenant_id=tx.tenant_id,
                workspace_id=ws_id,
                session_id=identity.session_id,
                target={"transaction_id": tx.transaction_id, "plant_id": tx_plant},
                affected_resources=[r.model_dump() for r in tx.plan.affected_resources],
                affected_rows=affected_rows,
                write_state=write_state,
                verification_status=ver_status,
                rollback_status="NOT_REQUESTED",
                audit_persisted=audit_persisted,
                before_images=before_images,
                correlation_id=correlation_id,
                audit_reference=audit_ref,
                data_mode="SIMULATION" if dry_run else tx.data_mode,
                output_payload=output_payload,
            )

            committed_ok = self.tx_repo.record_execution_outcome_atomic(
                transaction_id=transaction_id,
                tenant_id=identity.tenant_id,
                status=TransactionStatus.COMMITTED,
                result_json=result.model_dump_json(),
                expected_worker_id=self._worker_id,
                expected_fencing_token=fencing_token,
            )
            if not committed_ok:
                raise ExecutionGatewayException(
                    409,
                    "LEASE_FENCED_OUT",
                    f"Worker '{self._worker_id}' fencing token {fencing_token} was revoked before recording COMMITTED.",
                )
            self.store.update_status(action.action_id, identity.tenant_id, ActionStatus.SUCCEEDED)
            if effective_idempotency_key:
                try:
                    self.tx_repo.save_idempotency_record(
                        tenant_id=identity.tenant_id,
                        workspace_id=ws_id,
                        idempotency_key=effective_idempotency_key,
                        scope_hash=scope_hash,
                        action_id=tx.action_id,
                        transaction_id=transaction_id,
                        user_id=identity.user_id,
                        session_id=identity.session_id,
                        result_json=result.model_dump_json(),
                    )
                except ValueError as idemp_err:
                    raise ExecutionGatewayException(409, "IDEMPOTENCY_CONFLICT", str(idemp_err))

            log_security_event(
                "TRANSACTION_EXECUTION_SUCCEEDED",
                {
                    "execution_id": execution_id,
                    "transaction_id": transaction_id,
                    "user_id": identity.user_id,
                    "affected_rows": affected_rows,
                    "write_state": write_state,
                    "dry_run": dry_run,
                },
                severity="INFO",
            )
            return result

        # Never return a partial-write success if recording the authoritative outcome fails.
        except ExecutionGatewayException as gw_err:
            # Never let a fenced-out worker overwrite coordination or action state
            if gw_err.code == "LEASE_FENCED_OUT":
                raise
            # Release EXECUTING state honestly unless already marked FAILED_OR_UNKNOWN.
            # If the operational DB write already committed and post-commit read-back failed,
            # transition to FAILED_OR_UNKNOWN (never FAILED) so reconciliation is mandatory.
            cur_tx = self.tx_repo.get_by_id(transaction_id, identity.tenant_id)
            if cur_tx and cur_tx.status == TransactionStatus.EXECUTING:
                if gw_err.code == "POST_COMMIT_VERIFICATION_FAILED":
                    target_outcome = TransactionStatus.FAILED_OR_UNKNOWN
                    log_security_event(
                        "POST_COMMIT_VERIFICATION_FAILED",
                        {"execution_id": execution_id, "transaction_id": transaction_id, "user_id": identity.user_id, "error": gw_err.message},
                        severity="CRITICAL",
                    )
                else:
                    target_outcome = TransactionStatus.FAILED
                self.tx_repo.record_execution_outcome_atomic(
                    transaction_id=transaction_id,
                    tenant_id=identity.tenant_id,
                    status=target_outcome,
                    failure_reason=gw_err.message,
                    failure_code=gw_err.code,
                    expected_worker_id=self._worker_id,
                    expected_fencing_token=fencing_token,
                )
            if tx.action_id:
                cur_act = self.store.get_by_id(tx.action_id, identity.tenant_id)
                if cur_act and cur_act.status == ActionStatus.EXECUTING:
                    self.store.update_status(tx.action_id, identity.tenant_id, ActionStatus.FAILED)
            raise
        except Exception as exec_err:
            logger.error(f"Transaction execution error: {exec_err}", exc_info=True)
            released = self.tx_repo.record_execution_outcome_atomic(
                transaction_id=transaction_id,
                tenant_id=identity.tenant_id,
                status=TransactionStatus.FAILED,
                failure_reason=str(exec_err),
                failure_code="EXECUTION_FAILED",
                expected_worker_id=self._worker_id,
                expected_fencing_token=fencing_token,
            )
            if released and tx.action_id:
                cur_act = self.store.get_by_id(tx.action_id, identity.tenant_id)
                if cur_act and cur_act.status == ActionStatus.EXECUTING:
                    self.store.update_status(tx.action_id, identity.tenant_id, ActionStatus.FAILED)
            raise ExecutionGatewayException(500, "EXECUTION_FAILED", f"Transaction execution failed: {str(exec_err)}")

    # =========================================================================
    # TRANSACTION ROLLBACK PIPELINE (REAL BEFORE-IMAGE COMPENSATION + READ-BACK)
    # =========================================================================

    def rollback_transaction(
        self,
        transaction_id: str,
        identity: Identity,
        request: Optional[RollbackRequest] = None,
    ) -> ExecutionResult:
        """Executes real before-image compensating rollback with read-back verification."""
        req = request or RollbackRequest()

        if not identity or not identity.user_id:
            raise ExecutionGatewayException(401, "UNAUTHENTICATED", "Authentication identity required for rollback.")
        if not identity.session_id:
            raise ExecutionGatewayException(401, "MISSING_SESSION", "Session context required for rollback.")

        tx = self.tx_repo.get_by_id(transaction_id, identity.tenant_id)
        if not tx:
            raise ExecutionGatewayException(404, "TRANSACTION_NOT_FOUND", f"Transaction '{transaction_id}' not found.")
        ws_id = tx.workspace_id or identity.workspace_id
        if tx.workspace_id and identity.workspace_id and tx.workspace_id != identity.workspace_id:
            raise ExecutionGatewayException(403, "WORKSPACE_MISMATCH", "Transaction workspace does not match caller workspace.")

        dry_run = tx.data_mode.upper() == "SIMULATION"
        effective_idempotency_key = req.idempotency_key
        scope_hash = (
            _compute_idempotency_scope_hash(
                identity.tenant_id, ws_id, identity.user_id, identity.session_id,
                tx.action_id, f"rollback:{transaction_id}", {"reason": req.reason},
                dry_run, effective_idempotency_key,
            )
            if effective_idempotency_key
            else ""
        )
        if effective_idempotency_key:
            cached = self._check_durable_idempotency(identity.tenant_id, ws_id, effective_idempotency_key, scope_hash)
            if cached is not None:
                return cached

        authz_decision = self.auth_svc.evaluate(
            AuthorizationContext(
                identity=identity.to_user_identity(),
                required_permission="transaction.rollback",
                scope=AuthorizationScope(
                    tenant_id=identity.tenant_id,
                    workspace_id=ws_id,
                    session_id=identity.session_id,
                    plant_id=tx.plant_id,
                ),
                data_mode=tx.data_mode,
            )
        )
        if authz_decision.effect == AuthzDecisionEffect.DENY:
            raise ExecutionGatewayException(403, "AUTHORIZATION_DENIED", f"Rollback permission denied: {authz_decision.reason}")

        cap_val = None
        if tx.plan and tx.plan.rollback_plan and tx.plan.rollback_plan.capability:
            cap_val = tx.plan.rollback_plan.capability.value if hasattr(tx.plan.rollback_plan.capability, "value") else str(tx.plan.rollback_plan.capability)
        elif tx.rollback_supported:
            cap_val = tx.rollback_supported.value if hasattr(tx.rollback_supported, "value") else str(tx.rollback_supported)
        if cap_val in ("NOT_SUPPORTED", "IRREVERSIBLE"):
            raise ExecutionGatewayException(
                400,
                "ROLLBACK_NOT_SUPPORTED",
                f"Transaction '{transaction_id}' is marked {cap_val} and cannot be automatically rolled back.",
            )

        claimed, claim_reason, cur_status, fencing_token = self.tx_repo.claim_for_rollback_atomic(
            transaction_id=transaction_id,
            tenant_id=identity.tenant_id,
            workspace_id=ws_id,
            worker_id=self._worker_id,
        )
        if not claimed:
            if claim_reason == "RACE_CONFLICT":
                raise ExecutionGatewayException(409, "CONCURRENT_EXECUTION", f"Transaction '{transaction_id}' is already undergoing rollback.")
            raise ExecutionGatewayException(
                400,
                "INVALID_STATE",
                f"Transaction '{transaction_id}' in status '{cur_status}' cannot be rolled back.",
            )

        start_time = datetime.now(timezone.utc).isoformat()
        execution_id = f"exec_rb_{uuid.uuid4().hex[:10]}"
        correlation_id = tx.correlation_id or tx.transaction_id

        try:
            restored_rows, rb_outcome, failed_steps = self._execute_compensating_operations(
                tx, identity, dry_run=dry_run,
                fencing_context=(transaction_id, identity.tenant_id, self._worker_id, fencing_token, TransactionStatus.ROLLING_BACK.value),
            )
            end_time = datetime.now(timezone.utc).isoformat()

            if rb_outcome == "FAILED":
                self.tx_repo.record_execution_outcome_atomic(
                    transaction_id=transaction_id,
                    tenant_id=identity.tenant_id,
                    status=TransactionStatus.ROLLBACK_FAILED,
                    failure_reason=f"Rollback compensation failed: {failed_steps}",
                    failure_code="ROLLBACK_FAILED",
                    rollback_status="FAILED",
                    expected_worker_id=self._worker_id,
                    expected_fencing_token=fencing_token,
                )
                if tx.action_id:
                    try:
                        self.store.update_status(tx.action_id, identity.tenant_id, ActionStatus.ROLLBACK_FAILED)
                    except Exception:
                        pass
                raise ExecutionGatewayException(
                    500,
                    "ROLLBACK_FAILED",
                    "Rollback compensation failed; original state was NOT restored.",
                    details={"failed_steps": failed_steps},
                )

            if rb_outcome == "PARTIALLY_RECOVERED":
                final_tx_status = TransactionStatus.PARTIALLY_RECOVERED
                final_exec_status = ExecutionStatus.PARTIALLY_RECOVERED
                ver_status = "FAILED_OR_UNKNOWN"
                evt_type = EventType.TRANSACTION_PARTIALLY_RECOVERED.value
            else:
                final_tx_status = TransactionStatus.ROLLED_BACK
                final_exec_status = ExecutionStatus.ROLLED_BACK
                ver_status = "NOT_APPLICABLE" if dry_run else "POSTCONDITION_VERIFIED"
                evt_type = EventType.TRANSACTION_ROLLED_BACK.value

            audit_ref = None
            audit_persisted = False
            try:
                actor = LedgerActor(
                    actor_type=ActorType.AGENT if identity.user_id.startswith("agent_") else ActorType.USER,
                    actor_id=identity.user_id,
                    acting_user_id=identity.user_id,
                    roles=getattr(identity, "roles", []),
                )
                ledger_entry = self.ledger.record_event(
                    event_type=evt_type,
                    actor=actor,
                    tenant_id=tx.tenant_id,
                    workspace_id=ws_id,
                    session_id=identity.session_id,
                    plant_id=tx.plant_id,
                    category=EventCategory.TRANSACTION,
                    action_id=tx.action_id,
                    correlation_id=correlation_id,
                    request_id=execution_id,
                    resource_type="transaction",
                    resource_id=tx.transaction_id,
                    data_mode=tx.data_mode,
                    payload={
                        "execution_id": execution_id,
                        "reason": req.reason,
                        "affected_rows": restored_rows,
                        "rollback_outcome": rb_outcome,
                        "failed_steps": failed_steps,
                    },
                )
                audit_ref = getattr(ledger_entry, "event_hash", None)
                audit_persisted = True
            except Exception as audit_err:
                if not dry_run:
                    self.tx_repo.record_execution_outcome_atomic(
                        transaction_id=transaction_id,
                        tenant_id=identity.tenant_id,
                        status=TransactionStatus.FAILED_OR_UNKNOWN,
                        failure_reason=f"Rollback executed ({rb_outcome}) but audit failed: {audit_err}",
                        failure_code="AUDIT_PERSISTENCE_FAILED",
                        rollback_status=rb_outcome,
                        expected_worker_id=self._worker_id,
                        expected_fencing_token=fencing_token,
                    )
                    raise ExecutionGatewayException(
                        500,
                        "AUDIT_PERSISTENCE_FAILED",
                        "Rollback ran but durable audit persistence failed.",
                    )

            recorded_ok = self.tx_repo.record_execution_outcome_atomic(
                transaction_id=transaction_id,
                tenant_id=identity.tenant_id,
                status=final_tx_status,
                rollback_status=rb_outcome,
                failure_reason=None if not failed_steps else str(failed_steps),
                failure_code=None if not failed_steps else "PARTIALLY_RECOVERED",
                expected_worker_id=self._worker_id,
                expected_fencing_token=fencing_token,
            )
            if not recorded_ok:
                raise ExecutionGatewayException(
                    409,
                    "LEASE_FENCED_OUT",
                    f"Worker '{self._worker_id}' fencing token {fencing_token} was revoked before recording {final_tx_status.value}.",
                )
            if tx.action_id and rb_outcome == "SUCCEEDED":
                try:
                    self.store.update_status(tx.action_id, identity.tenant_id, ActionStatus.ROLLED_BACK)
                except Exception:
                    pass

            result = ExecutionResult(
                execution_id=execution_id,
                action_id=tx.action_id or tx.transaction_id,
                transaction_id=tx.transaction_id,
                status=final_exec_status,
                started_at=start_time,
                completed_at=end_time,
                actor_id=identity.user_id,
                tenant_id=tx.tenant_id,
                workspace_id=ws_id,
                session_id=identity.session_id,
                target={"transaction_id": tx.transaction_id},
                affected_resources=[r.model_dump() for r in tx.plan.affected_resources],
                affected_rows=restored_rows,
                write_state="SIMULATED" if dry_run else ("POSTCONDITION_VERIFIED" if rb_outcome == "SUCCEEDED" else "FAILED_OR_UNKNOWN"),
                verification_status=ver_status,
                rollback_status=rb_outcome,
                audit_persisted=audit_persisted,
                correlation_id=correlation_id,
                audit_reference=audit_ref,
                data_mode=tx.data_mode,
                output_payload={"rollback_reason": req.reason, "failed_steps": failed_steps},
            )
            if effective_idempotency_key:
                try:
                    self.tx_repo.save_idempotency_record(
                        tenant_id=identity.tenant_id,
                        workspace_id=ws_id,
                        idempotency_key=effective_idempotency_key,
                        scope_hash=scope_hash,
                        action_id=tx.action_id,
                        transaction_id=transaction_id,
                        user_id=identity.user_id,
                        session_id=identity.session_id,
                        result_json=result.model_dump_json(),
                    )
                except ValueError as idemp_err:
                    raise ExecutionGatewayException(409, "IDEMPOTENCY_CONFLICT", str(idemp_err))

            log_security_event(
                "TRANSACTION_ROLLBACK_COMPLETED",
                {"execution_id": execution_id, "transaction_id": transaction_id, "outcome": rb_outcome, "restored_rows": restored_rows},
                severity="INFO" if rb_outcome == "SUCCEEDED" else "WARNING",
            )
            return result

        except ExecutionGatewayException as gw_err:
            if gw_err.code == "LEASE_FENCED_OUT":
                raise
            cur_tx = self.tx_repo.get_by_id(transaction_id, identity.tenant_id)
            if cur_tx and cur_tx.status == TransactionStatus.ROLLING_BACK:
                self.tx_repo.record_execution_outcome_atomic(
                    transaction_id=transaction_id,
                    tenant_id=identity.tenant_id,
                    status=TransactionStatus.ROLLBACK_FAILED,
                    rollback_status="FAILED",
                    expected_worker_id=self._worker_id,
                    expected_fencing_token=fencing_token,
                )
            raise
        except Exception as rb_err:
            logger.error(f"Rollback execution error: {rb_err}", exc_info=True)
            released = self.tx_repo.record_execution_outcome_atomic(
                transaction_id=transaction_id,
                tenant_id=identity.tenant_id,
                status=TransactionStatus.ROLLBACK_FAILED,
                failure_reason=str(rb_err),
                failure_code="ROLLBACK_FAILED",
                rollback_status="FAILED",
                expected_worker_id=self._worker_id,
                expected_fencing_token=fencing_token,
            )
            if released and tx.action_id:
                try:
                    self.store.update_status(tx.action_id, identity.tenant_id, ActionStatus.ROLLBACK_FAILED)
                except Exception:
                    pass
            raise ExecutionGatewayException(500, "ROLLBACK_FAILED", f"Rollback execution failed: {str(rb_err)}")

    # =========================================================================
    # DETERMINISTIC WRITE ADAPTER (LIVE CHECKS, BEFORE-IMAGES, READ-BACK)
    # =========================================================================

    def _require_plant_id(self, action: Action, table: str, has_plant_col: bool) -> Optional[str]:
        raw = getattr(action.target, "plant_id", None) if action.target else None
        plant_id = str(raw).strip() if raw is not None else ""
        if table in _PLANT_SCOPED_TABLES:
            if not plant_id or plant_id == "*":
                raise ExecutionGatewayException(
                    400,
                    "PLANT_SCOPE_REQUIRED",
                    f"Explicit non-wildcard plant_id is required for plant-scoped table '{table}'.",
                )
            if config_mod.IS_PRODUCTION and not has_plant_col:
                raise ExecutionGatewayException(
                    424,
                    "PLANT_COLUMN_MISSING",
                    f"Target table '{table}' lacks a plant_id column required for multi-plant isolation.",
                )
        return plant_id or None

    def _assert_unique_target_key(self, insp, table: str, predicate_cols: Tuple[str, ...]) -> None:
        """Verifies the target table has a PRIMARY KEY or non-partial UNIQUE constraint/index
        whose column set is a subset of `predicate_cols`, proving at most 1 row can match.
        """
        pred_set = {c for c in predicate_cols if c}
        unique_sets: List[set] = []
        try:
            pk = insp.get_pk_constraint(table) or {}
            pk_cols = [c for c in (pk.get("constrained_columns") or []) if c]
            if pk_cols:
                unique_sets.append(set(pk_cols))
            for uc in (insp.get_unique_constraints(table) or []):
                ucols = [c for c in (uc.get("column_names") or []) if c]
                if ucols:
                    unique_sets.append(set(ucols))
            for idx in (insp.get_indexes(table) or []):
                if idx.get("unique"):
                    opts = idx.get("dialect_options") or {}
                    # Partial unique indexes cannot guarantee uniqueness across the whole table.
                    if opts.get("sqlite_where") or opts.get("postgresql_where"):
                        continue
                    icols = [c for c in (idx.get("column_names") or []) if c]
                    if icols:
                        unique_sets.append(set(icols))
        except Exception as insp_err:
            raise ExecutionGatewayException(
                424,
                "NON_UNIQUE_TARGET_KEY",
                f"Unable to verify key uniqueness for table '{table}': {type(insp_err).__name__}.",
            )
        if not any(u and u.issubset(pred_set) for u in unique_sets):
            raise ExecutionGatewayException(
                424,
                "NON_UNIQUE_TARGET_KEY",
                f"Target table '{table}' lacks a PRIMARY KEY or UNIQUE constraint covering predicate {sorted(pred_set)}.",
            )

    def _verify_single_row_readback(
        self,
        conn,
        table: str,
        pk_col: str,
        pk_val: Any,
        expected: Dict[str, Any],
        use_plant: bool,
        plant_id: Optional[str],
        before_row: Optional[Dict[str, Any]] = None,
        stage: str = "PRE_COMMIT",
    ) -> None:
        """Reads back up to 2 rows (fetchmany(2)) to prove exactly 1 matching row exists and matches expected values."""
        sel_set = [pk_col]
        if use_plant:
            if not plant_id or str(plant_id).strip() in ("", "*"):
                raise ExecutionGatewayException(
                    400, "PLANT_SCOPE_REQUIRED", f"Explicit plant_id required for read-back on '{table}'."
                )
            sel_set.append("plant_id")
        for k in expected.keys():
            if k not in sel_set:
                sel_set.append(k)
        if isinstance(before_row, dict):
            for k in before_row.keys():
                if k not in sel_set and _SAFE_IDENT_RE.match(k):
                    sel_set.append(k)
        cols_sql = ", ".join(sel_set)
        if use_plant and plant_id:
            rows = conn.execute(
                text(f"SELECT {cols_sql} FROM {table} WHERE {pk_col} = :pk AND plant_id = :plant_id"),
                {"pk": pk_val, "plant_id": plant_id},
            ).mappings().fetchmany(2)
        else:
            rows = conn.execute(
                text(f"SELECT {cols_sql} FROM {table} WHERE {pk_col} = :pk"),
                {"pk": pk_val},
            ).mappings().fetchmany(2)
        err_code = "POSTCONDITION_VERIFICATION_FAILED" if stage == "PRE_COMMIT" else "POST_COMMIT_VERIFICATION_FAILED"
        if len(rows) == 0:
            raise ExecutionGatewayException(
                500, err_code, f"{stage} read-back failed: row '{pk_val}' not found in '{table}'."
            )
        if len(rows) > 1:
            raise ExecutionGatewayException(
                409, "AMBIGUOUS_TARGET_READBACK", f"{stage} read-back matched multiple rows for '{pk_val}' in '{table}'."
            )
        rb = rows[0]
        if not _strict_eq(rb.get(pk_col), pk_val):
            raise ExecutionGatewayException(500, err_code, f"{stage} read-back PK mismatch on '{table}.{pk_col}'.")
        if use_plant and plant_id and not _strict_eq(rb.get("plant_id"), plant_id):
            raise ExecutionGatewayException(
                500, err_code, f"{stage} read-back plant_id mismatch: expected {plant_id!r}, observed {rb.get('plant_id')!r}."
            )
        for k, exp_v in expected.items():
            if not _strict_eq(rb.get(k), exp_v):
                raise ExecutionGatewayException(
                    500,
                    err_code,
                    f"{stage} read-back mismatch on '{table}.{k}': expected {exp_v!r}, observed {rb.get(k)!r}.",
                )
        # Compare expected updated fields AND verify unchanged columns did not drift.
        if isinstance(before_row, dict):
            for k, orig_v in before_row.items():
                if k not in expected and k != pk_col and (not use_plant or k != "plant_id"):
                    if not _strict_eq(rb.get(k), orig_v):
                        raise ExecutionGatewayException(
                            500,
                            err_code,
                            f"{stage} unexpected drift on unchanged column '{table}.{k}': expected {orig_v!r}, observed {rb.get(k)!r}.",
                        )

    def _assert_operational_fence(
        self,
        conn,
        tx_id: str,
        worker_id: str,
        fencing_token: int,
        has_fence_table: bool,
        require_fence: bool = False,
    ) -> None:
        """Enforces monotonic worker fencing inside the operational DB transaction itself."""
        if not has_fence_table:
            if require_fence:
                raise ExecutionGatewayException(
                    424,
                    "FENCING_TABLE_MISSING",
                    "Operational database lacks 'execution_fence_v3' table required for fenced production writes.",
                )
            logger.warning(
                "Operational DB lacks 'execution_fence_v3' table (non-production); relying on coordination-DB fencing only."
            )
            return
        # Monotonic UPSERT: only advances fence when incoming token is strictly higher,
        # or re-enters idempotently for the same (fencing_token, worker_id) holder.
        now_iso = datetime.now(timezone.utc).isoformat()
        conn.execute(
            text("""
                INSERT INTO execution_fence_v3 (transaction_id, fencing_token, worker_id, updated_at)
                VALUES (:tx_id, :tok, :wid, :ts)
                ON CONFLICT(transaction_id) DO UPDATE SET
                    fencing_token = excluded.fencing_token,
                    worker_id = excluded.worker_id,
                    updated_at = excluded.updated_at
                WHERE execution_fence_v3.fencing_token < excluded.fencing_token
                   OR (execution_fence_v3.fencing_token = excluded.fencing_token
                       AND execution_fence_v3.worker_id = excluded.worker_id)
            """),
            {"tx_id": tx_id, "tok": int(fencing_token), "wid": worker_id, "ts": now_iso},
        )
        obs = conn.execute(
            text("SELECT fencing_token, worker_id FROM execution_fence_v3 WHERE transaction_id = :tx_id"),
            {"tx_id": tx_id},
        ).fetchone()
        if not obs or int(obs[0]) != int(fencing_token) or str(obs[1]) != str(worker_id):
            raise ExecutionGatewayException(
                409,
                "LEASE_FENCED_OUT",
                f"Worker '{worker_id}' fencing token {fencing_token} rejected by operational DB fence (observed {obs}).",
            )

    def _execute_deterministic_adapter(
        self,
        action: Action,
        identity: Identity,
        dry_run: bool = False,
        persist_before_images_for_tx: Optional[Tuple[str, str]] = None,
        expiry_candidates: Optional[List[str]] = None,
        fencing_context: Optional[Tuple[str, str, str, int, str]] = None,
    ) -> Tuple[int, Dict[str, Any], List[Dict[str, Any]], str]:
        """Executes parameterized writes with live precondition/invariant checks,
        unique-key enforcement, exact single-row UPDATE checks, in-transaction expiry
        recheck, monotonic worker fencing, durable before-images, and BOTH pre-commit
        and post-commit read-back verification.

        NOTE ON TWO-DB BOUNDARY:
        `transactions_v3` and the operational DB are separate databases (no XA/2PC).
        When `execution_fence_v3` is present (mandatory in production), monotonic fencing
        is enforced atomically inside the operational DB write transaction itself, blocking
        paused/stale workers from committing late writes after lease reclamation.
        """
        if dry_run:
            return 0, {
                "simulated": True,
                "delta": action.parameters,
                "action_type": action.action_type.value,
                "target": action.target.model_dump(),
            }, [], "SIMULATED"

        ws_id = action.workspace_id or identity.workspace_id
        engine, _ = self._resolve_rw_engine(identity.tenant_id, ws_id, identity.session_id)

        params = action.parameters or {}
        act_type = action.action_type

        # Mapping from supported ActionType enum values to allowlisted SQL table names.
        table_map = {
            ActionType.ADJUST_REORDER_POINT: "inventory",
            ActionType.MOVE_INVENTORY: "inventory",
            ActionType.REORDER_INVENTORY: "orders",
            ActionType.SCHEDULE_MAINTENANCE: "maintenance_schedules",
            ActionType.CREATE_MAINTENANCE_WORK_ORDER: "work_orders",
            ActionType.RESCHEDULE_PRODUCTION: "production_schedules",
            ActionType.CHANGE_PRODUCTION_PLAN: "production_plans",
            ActionType.UPDATE_SUPPLIER_ORDER: "supplier_orders",
            ActionType.ESCALATE_INCIDENT: "incidents",
            ActionType.NOTIFY_STAKEHOLDER: "notifications",
            ActionType.UPDATE_SLA_PRIORITY: "slas",
        }
        target_table = table_map.get(act_type)
        if not target_table:
            raise ExecutionGatewayException(
                400, "UNSUPPORTED_ACTION_TYPE", f"Unsupported operational action type '{act_type.value}'."
            )

        insp = inspect(engine)
        existing_tables = set(insp.get_table_names())
        if target_table not in existing_tables:
            if config_mod.IS_PRODUCTION or not config_mod.SAGE_ALLOW_RUNTIME_SCHEMA_DDL:
                raise ExecutionGatewayException(
                    424,
                    "TARGET_SCHEMA_MISSING",
                    f"Operational table '{target_table}' does not exist; runtime DDL is disabled.",
                )
            self._ensure_operational_schema(engine)
            insp = inspect(engine)
            existing_tables = set(insp.get_table_names())

        has_fence_table = "execution_fence_v3" in existing_tables
        if fencing_context and config_mod.IS_PRODUCTION and not has_fence_table:
            raise ExecutionGatewayException(
                424,
                "FENCING_TABLE_MISSING",
                "Operational database lacks 'execution_fence_v3' table required for fenced production writes.",
            )

        target_cols = {c["name"] for c in insp.get_columns(target_table)}
        has_plant_col = "plant_id" in target_cols
        plant_id = self._require_plant_id(action, target_table, has_plant_col)

        # Verify PK/UNIQUE constraint covers every predicate column for single-row UPDATE actions.
        single_row_pk_map = {
            ActionType.ADJUST_REORDER_POINT: ("sku", True),
            ActionType.MOVE_INVENTORY: ("sku", True),
            ActionType.RESCHEDULE_PRODUCTION: ("line_id", True),
            ActionType.CHANGE_PRODUCTION_PLAN: ("plan_id", True),
            ActionType.UPDATE_SUPPLIER_ORDER: ("order_id", False),
            ActionType.ESCALATE_INCIDENT: ("incident_id", False),
            ActionType.UPDATE_SLA_PRIORITY: ("sla_id", False),
        }
        if act_type in single_row_pk_map:
            pk_name, plant_scoped_pred = single_row_pk_map[act_type]
            pred_cols = (pk_name, "plant_id") if (plant_scoped_pred and has_plant_col) else (pk_name,)
            self._assert_unique_target_key(insp, target_table, pred_cols)

        before_images: List[Dict[str, Any]] = []
        affected_rows = 0
        output_payload: Dict[str, Any] = {}
        readback_specs: List[Tuple[str, str, Any, Dict[str, Any], bool, Optional[Dict[str, Any]]]] = []

        def _assert_not_expired_now() -> None:
            if not expiry_candidates:
                return
            now_dt = datetime.now(timezone.utc)
            for raw_exp in expiry_candidates:
                try:
                    exp_dt = datetime.fromisoformat(str(raw_exp).replace("Z", "+00:00"))
                    if exp_dt.tzinfo is None:
                        exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                except (ValueError, TypeError):
                    raise ExecutionGatewayException(400, "INVALID_EXPIRATION", "Invalid expiration timestamp at write boundary.")
                if now_dt > exp_dt:
                    raise ExecutionGatewayException(400, "TRANSACTION_EXPIRED", f"Transaction expired immediately before write ({raw_exp}).")

        def _assert_coord_fence_now() -> None:
            if not fencing_context:
                return
            f_tx_id, f_tid, f_wid, f_tok, f_status = fencing_context
            ok, reason = self.tx_repo.verify_lease_fence_atomic(f_tx_id, f_tid, f_wid, f_tok, expected_status=f_status)
            if not ok:
                raise ExecutionGatewayException(409, "LEASE_FENCED_OUT", f"Worker lease revoked ({reason}).")

        def _persist_preimages():
            if persist_before_images_for_tx and before_images:
                for img in before_images:
                    img.setdefault("rollback_state", "PENDING")
                tx_id, tid = persist_before_images_for_tx
                if fencing_context:
                    _, _, f_wid, f_tok, _ = fencing_context
                    saved = self.tx_repo.save_before_images_atomic(
                        tx_id, tid, before_images, expected_worker_id=f_wid, expected_fencing_token=f_tok
                    )
                    if not saved:
                        raise ExecutionGatewayException(409, "LEASE_FENCED_OUT", "Lease revoked before persisting before-images.")
                else:
                    self.tx_repo.save_before_images_atomic(tx_id, tid, before_images)

        def _verify_readback(
            conn,
            table: str,
            pk_col: str,
            pk_val: Any,
            expected: Dict[str, Any],
            use_plant: bool,
            before_row: Optional[Dict[str, Any]] = None,
            stage: str = "PRE_COMMIT",
        ) -> None:
            self._verify_single_row_readback(conn, table, pk_col, pk_val, expected, use_plant, plant_id, before_row=before_row, stage=stage)
            readback_specs.append((table, pk_col, pk_val, expected, use_plant, before_row)) if stage == "PRE_COMMIT" else None

        def _check_invariant(expr: str, ctx: Dict[str, Any]) -> None:
            ok, detail = evaluate_invariant_expression(expr, ctx)
            if ok is not True:
                raise ExecutionGatewayException(
                    409, "INVARIANT_VIOLATED", f"Business invariant check failed ({expr}): {detail}"
                )

        def _select_unique_row(conn, sql_str: str, bind_params: Dict[str, Any], label: str) -> Dict[str, Any]:
            rows = conn.execute(text(sql_str), bind_params).mappings().fetchmany(2)
            if len(rows) == 0:
                raise ExecutionGatewayException(404, "TARGET_NOT_FOUND", f"{label} not found.")
            if len(rows) > 1:
                raise ExecutionGatewayException(409, "AMBIGUOUS_TARGET_ROW", f"{label} matched multiple rows; refusing ambiguous write.")
            return dict(rows[0])

        def _assert_single_row_updated(rc: int, label: str) -> None:
            if rc == 0:
                raise ExecutionGatewayException(404, "TARGET_NOT_FOUND", f"Zero rows updated for {label}.")
            if rc != 1:
                raise ExecutionGatewayException(409, "AMBIGUOUS_TARGET_UPDATE", f"Expected exactly 1 row updated for {label}, got {rc}; rolling back.")

        # Coordination-DB fence check right before entering operational DB transaction
        _assert_coord_fence_now()

        with engine.begin() as conn:
            # Operational-DB monotonic fence check (blocks paused stale workers atomically)
            if fencing_context:
                f_tx_id, _, f_wid, f_tok, _ = fencing_context
                self._assert_operational_fence(conn, f_tx_id, f_wid, f_tok, has_fence_table, require_fence=config_mod.IS_PRODUCTION)
            # Re-check expiry inside operational DB transaction right before reading/writing
            _assert_not_expired_now()
            # Mandatory cross-table live preconditions for equipment / lines (fail closed if table missing, row missing, unreadable, or ambiguous)
            if act_type in (ActionType.SCHEDULE_MAINTENANCE, ActionType.CREATE_MAINTENANCE_WORK_ORDER):
                if "machines" not in existing_tables:
                    raise ExecutionGatewayException(
                        409, "PRECONDITION_FAILED", "Authoritative 'machines' table is missing; cannot verify live machine state."
                    )
                m_id = params.get("machine_id", action.target.resource_id)
                try:
                    mrows = conn.execute(text("SELECT status FROM machines WHERE machine_id = :m_id"), {"m_id": m_id}).mappings().fetchmany(2)
                except Exception as q_err:
                    raise ExecutionGatewayException(
                        409, "PRECONDITION_FAILED", f"Unable to read live machine state for '{m_id}': {type(q_err).__name__}."
                    )
                if len(mrows) != 1 or not mrows[0].get("status") or not str(mrows[0]["status"]).strip():
                    raise ExecutionGatewayException(
                        409, "PRECONDITION_FAILED", f"Live machine state missing or ambiguous for '{m_id}' (matched {len(mrows)} rows)."
                    )
                if str(mrows[0]["status"]).upper() == "DECOMMISSIONED":
                    raise ExecutionGatewayException(409, "PRECONDITION_FAILED", f"Machine '{m_id}' is DECOMMISSIONED.")

            if act_type in (ActionType.RESCHEDULE_PRODUCTION, ActionType.CHANGE_PRODUCTION_PLAN):
                if "production_lines" not in existing_tables:
                    raise ExecutionGatewayException(
                        409, "PRECONDITION_FAILED", "Authoritative 'production_lines' table is missing; cannot verify live line state."
                    )
                l_id = params.get("line_id", action.target.resource_id)
                try:
                    lrows = conn.execute(text("SELECT status FROM production_lines WHERE line_id = :l_id"), {"l_id": l_id}).mappings().fetchmany(2)
                except Exception as q_err:
                    raise ExecutionGatewayException(
                        409, "PRECONDITION_FAILED", f"Unable to read live production line state for '{l_id}': {type(q_err).__name__}."
                    )
                if len(lrows) != 1 or not lrows[0].get("status") or not str(lrows[0]["status"]).strip():
                    raise ExecutionGatewayException(
                        409, "PRECONDITION_FAILED", f"Live production line state missing or ambiguous for '{l_id}' (matched {len(lrows)} rows)."
                    )
                if str(lrows[0]["status"]).upper() != "ACTIVE":
                    raise ExecutionGatewayException(409, "PRECONDITION_FAILED", f"Production line '{l_id}' is '{lrows[0]['status']}', not ACTIVE.")

            if act_type == ActionType.ADJUST_REORDER_POINT:
                sku = params.get("sku", action.target.resource_id)
                new_rp = params.get("new_reorder_point", params.get("reorder_point"))
                if new_rp is None or isinstance(new_rp, bool) or not isinstance(new_rp, (int, float)):
                    raise ExecutionGatewayException(400, "INVALID_PARAMETERS", "Numeric 'new_reorder_point' is required.")
                _check_invariant("reorder_point >= 0", {"reorder_point": new_rp})
                if has_plant_col:
                    row = _select_unique_row(conn, "SELECT * FROM inventory WHERE sku = :sku AND plant_id = :plant_id", {"sku": sku, "plant_id": plant_id}, f"Inventory SKU '{sku}' in plant '{plant_id}'")
                else:
                    row = _select_unique_row(conn, "SELECT * FROM inventory WHERE sku = :sku", {"sku": sku}, f"Inventory SKU '{sku}'")
                if "quantity" in row and row["quantity"] is not None:
                    _check_invariant("quantity >= 0", {"quantity": row["quantity"]})
                before_images.append({
                    "table": "inventory", "pk_column": "sku", "pk_value": sku,
                    "plant_id": plant_id, "has_plant_col": has_plant_col,
                    "op": "UPDATE", "before_row": dict(row),
                    "expected_after": {"reorder_point": new_rp},
                })
                _persist_preimages()
                _assert_not_expired_now()
                if has_plant_col:
                    res = conn.execute(
                        text("UPDATE inventory SET reorder_point = :rp WHERE sku = :sku AND plant_id = :plant_id"),
                        {"rp": new_rp, "sku": sku, "plant_id": plant_id},
                    )
                else:
                    res = conn.execute(text("UPDATE inventory SET reorder_point = :rp WHERE sku = :sku"), {"rp": new_rp, "sku": sku})
                affected_rows = int(res.rowcount)
                _assert_single_row_updated(affected_rows, f"SKU '{sku}' in plant '{plant_id}'")
                _verify_readback(conn, "inventory", "sku", sku, {"reorder_point": new_rp}, has_plant_col, before_row=dict(row))
                output_payload = {"sku": sku, "plant_id": plant_id, "updated_reorder_point": new_rp}

            elif act_type == ActionType.MOVE_INVENTORY:
                sku = params.get("sku", action.target.resource_id)
                target_loc = params.get("target_location", "Aisle-B")
                if has_plant_col:
                    row = _select_unique_row(conn, "SELECT * FROM inventory WHERE sku = :sku AND plant_id = :plant_id", {"sku": sku, "plant_id": plant_id}, f"Inventory SKU '{sku}' in plant '{plant_id}'")
                else:
                    row = _select_unique_row(conn, "SELECT * FROM inventory WHERE sku = :sku", {"sku": sku}, f"Inventory SKU '{sku}'")
                if "quantity" in row and row["quantity"] is not None:
                    _check_invariant("quantity >= 0", {"quantity": row["quantity"]})
                before_images.append({
                    "table": "inventory", "pk_column": "sku", "pk_value": sku,
                    "plant_id": plant_id, "has_plant_col": has_plant_col,
                    "op": "UPDATE", "before_row": dict(row),
                    "expected_after": {"location": target_loc},
                })
                _persist_preimages()
                _assert_not_expired_now()
                if has_plant_col:
                    res = conn.execute(
                        text("UPDATE inventory SET location = :loc WHERE sku = :sku AND plant_id = :plant_id"),
                        {"loc": target_loc, "sku": sku, "plant_id": plant_id},
                    )
                else:
                    res = conn.execute(text("UPDATE inventory SET location = :loc WHERE sku = :sku"), {"loc": target_loc, "sku": sku})
                affected_rows = int(res.rowcount)
                _assert_single_row_updated(affected_rows, f"SKU '{sku}'")
                _verify_readback(conn, "inventory", "sku", sku, {"location": target_loc}, has_plant_col, before_row=dict(row))
                output_payload = {"sku": sku, "plant_id": plant_id, "new_location": target_loc}

            elif act_type == ActionType.REORDER_INVENTORY:
                sku = params.get("sku", action.target.resource_id)
                qty = params.get("quantity", 100)
                _check_invariant("quantity > 0", {"quantity": qty})
                po_id = f"po_{uuid.uuid4().hex[:8]}"
                before_images.append({
                    "table": "orders", "pk_column": "order_id", "pk_value": po_id,
                    "plant_id": plant_id, "has_plant_col": has_plant_col,
                    "op": "INSERT", "before_row": None,
                    "expected_after": {"sku": sku, "quantity": qty, "status": "PLACED"},
                })
                _persist_preimages()
                _assert_not_expired_now()
                res = conn.execute(
                    text("INSERT INTO orders (order_id, sku, quantity, status, plant_id) VALUES (:po_id, :sku, :qty, 'PLACED', :plant_id)"),
                    {"po_id": po_id, "sku": sku, "qty": qty, "plant_id": plant_id},
                )
                affected_rows = int(res.rowcount)
                if affected_rows != 1:
                    raise ExecutionGatewayException(500, "WRITE_FAILED", "Expected 1 row inserted into orders.")
                _verify_readback(conn, "orders", "order_id", po_id, {"sku": sku, "quantity": qty, "status": "PLACED"}, has_plant_col)
                output_payload = {"purchase_order_id": po_id, "sku": sku, "quantity": qty, "plant_id": plant_id}

            elif act_type == ActionType.SCHEDULE_MAINTENANCE:
                m_id = params.get("machine_id", action.target.resource_id)
                sched_date = params.get("scheduled_date", datetime.now(timezone.utc).isoformat())
                sched_id = f"sched_{uuid.uuid4().hex[:8]}"
                before_images.append({
                    "table": "maintenance_schedules", "pk_column": "schedule_id", "pk_value": sched_id,
                    "plant_id": None, "has_plant_col": False, "op": "INSERT", "before_row": None,
                    "expected_after": {"machine_id": m_id, "status": "SCHEDULED"},
                })
                _persist_preimages()
                _assert_not_expired_now()
                res = conn.execute(
                    text("INSERT INTO maintenance_schedules (schedule_id, machine_id, scheduled_date, status) VALUES (:id, :m_id, :dt, 'SCHEDULED')"),
                    {"id": sched_id, "m_id": m_id, "dt": sched_date},
                )
                affected_rows = int(res.rowcount)
                if affected_rows != 1:
                    raise ExecutionGatewayException(500, "WRITE_FAILED", "Expected 1 row inserted into maintenance_schedules.")
                _verify_readback(conn, "maintenance_schedules", "schedule_id", sched_id, {"machine_id": m_id, "status": "SCHEDULED"}, False)
                output_payload = {"schedule_id": sched_id, "machine_id": m_id, "scheduled_date": sched_date}

            elif act_type == ActionType.CREATE_MAINTENANCE_WORK_ORDER:
                m_id = params.get("machine_id", action.target.resource_id)
                wo_id = f"wo_{uuid.uuid4().hex[:8]}"
                desc = params.get("issue_description", "Routine inspection")
                before_images.append({
                    "table": "work_orders", "pk_column": "work_order_id", "pk_value": wo_id,
                    "plant_id": None, "has_plant_col": False, "op": "INSERT", "before_row": None,
                    "expected_after": {"machine_id": m_id, "status": "OPEN"},
                })
                _persist_preimages()
                _assert_not_expired_now()
                res = conn.execute(
                    text("INSERT INTO work_orders (work_order_id, machine_id, description, status) VALUES (:id, :m_id, :desc, 'OPEN')"),
                    {"id": wo_id, "m_id": m_id, "desc": desc},
                )
                affected_rows = int(res.rowcount)
                if affected_rows != 1:
                    raise ExecutionGatewayException(500, "WRITE_FAILED", "Expected 1 row inserted into work_orders.")
                _verify_readback(conn, "work_orders", "work_order_id", wo_id, {"machine_id": m_id, "status": "OPEN"}, False)
                output_payload = {"work_order_id": wo_id, "machine_id": m_id}

            elif act_type == ActionType.RESCHEDULE_PRODUCTION:
                line_id = params.get("line_id", action.target.resource_id)
                shift_hours = params.get("shift_hours", 8)
                _check_invariant("shift_hours > 0 and shift_hours <= 24", {"shift_hours": shift_hours})
                if has_plant_col:
                    row = _select_unique_row(conn, "SELECT * FROM production_schedules WHERE line_id = :line_id AND plant_id = :plant_id", {"line_id": line_id, "plant_id": plant_id}, f"Production schedule '{line_id}'")
                else:
                    row = _select_unique_row(conn, "SELECT * FROM production_schedules WHERE line_id = :line_id", {"line_id": line_id}, f"Production schedule '{line_id}'")
                before_images.append({
                    "table": "production_schedules", "pk_column": "line_id", "pk_value": line_id,
                    "plant_id": plant_id, "has_plant_col": has_plant_col,
                    "op": "UPDATE", "before_row": dict(row), "expected_after": {"shift_hours": shift_hours},
                })
                _persist_preimages()
                _assert_not_expired_now()
                if has_plant_col:
                    res = conn.execute(
                        text("UPDATE production_schedules SET shift_hours = :hours WHERE line_id = :line_id AND plant_id = :plant_id"),
                        {"hours": shift_hours, "line_id": line_id, "plant_id": plant_id},
                    )
                else:
                    res = conn.execute(
                        text("UPDATE production_schedules SET shift_hours = :hours WHERE line_id = :line_id"),
                        {"hours": shift_hours, "line_id": line_id},
                    )
                affected_rows = int(res.rowcount)
                _assert_single_row_updated(affected_rows, f"production schedule '{line_id}'")
                _verify_readback(conn, "production_schedules", "line_id", line_id, {"shift_hours": shift_hours}, has_plant_col, before_row=dict(row))
                output_payload = {"line_id": line_id, "adjusted_shift_hours": shift_hours}

            elif act_type == ActionType.CHANGE_PRODUCTION_PLAN:
                plan_id = params.get("production_plan_id", action.target.resource_id)
                target_units = params.get("target_units", 1000)
                _check_invariant("target_units >= 0", {"target_units": target_units})
                if has_plant_col:
                    row = _select_unique_row(conn, "SELECT * FROM production_plans WHERE plan_id = :plan_id AND plant_id = :plant_id", {"plan_id": plan_id, "plant_id": plant_id}, f"Production plan '{plan_id}'")
                else:
                    row = _select_unique_row(conn, "SELECT * FROM production_plans WHERE plan_id = :plan_id", {"plan_id": plan_id}, f"Production plan '{plan_id}'")
                before_images.append({
                    "table": "production_plans", "pk_column": "plan_id", "pk_value": plan_id,
                    "plant_id": plant_id, "has_plant_col": has_plant_col,
                    "op": "UPDATE", "before_row": dict(row), "expected_after": {"target_units": target_units},
                })
                _persist_preimages()
                _assert_not_expired_now()
                if has_plant_col:
                    res = conn.execute(
                        text("UPDATE production_plans SET target_units = :units WHERE plan_id = :plan_id AND plant_id = :plant_id"),
                        {"units": target_units, "plan_id": plan_id, "plant_id": plant_id},
                    )
                else:
                    res = conn.execute(
                        text("UPDATE production_plans SET target_units = :units WHERE plan_id = :plan_id"),
                        {"units": target_units, "plan_id": plan_id},
                    )
                affected_rows = int(res.rowcount)
                _assert_single_row_updated(affected_rows, f"production plan '{plan_id}'")
                _verify_readback(conn, "production_plans", "plan_id", plan_id, {"target_units": target_units}, has_plant_col, before_row=dict(row))
                output_payload = {"plan_id": plan_id, "target_units": target_units}

            elif act_type == ActionType.UPDATE_SUPPLIER_ORDER:
                order_id = params.get("order_id", action.target.resource_id)
                delivery_date = params.get("new_delivery_date", datetime.now(timezone.utc).isoformat())
                row = _select_unique_row(conn, "SELECT * FROM supplier_orders WHERE order_id = :order_id", {"order_id": order_id}, f"Supplier order '{order_id}'")
                before_images.append({
                    "table": "supplier_orders", "pk_column": "order_id", "pk_value": order_id,
                    "plant_id": None, "has_plant_col": False,
                    "op": "UPDATE", "before_row": dict(row), "expected_after": {"delivery_date": delivery_date},
                })
                _persist_preimages()
                _assert_not_expired_now()
                res = conn.execute(
                    text("UPDATE supplier_orders SET delivery_date = :dt WHERE order_id = :order_id"),
                    {"dt": delivery_date, "order_id": order_id},
                )
                affected_rows = int(res.rowcount)
                _assert_single_row_updated(affected_rows, f"supplier order '{order_id}'")
                _verify_readback(conn, "supplier_orders", "order_id", order_id, {"delivery_date": delivery_date}, False, before_row=dict(row))
                output_payload = {"order_id": order_id, "delivery_date": delivery_date}

            elif act_type == ActionType.ESCALATE_INCIDENT:
                inc_id = params.get("incident_id", action.target.resource_id)
                level = params.get("escalation_level", "LEVEL_2")
                row = _select_unique_row(conn, "SELECT * FROM incidents WHERE incident_id = :inc_id", {"inc_id": inc_id}, f"Incident '{inc_id}'")
                before_images.append({
                    "table": "incidents", "pk_column": "incident_id", "pk_value": inc_id,
                    "plant_id": None, "has_plant_col": False,
                    "op": "UPDATE", "before_row": dict(row), "expected_after": {"escalation_level": level},
                })
                _persist_preimages()
                _assert_not_expired_now()
                res = conn.execute(
                    text("UPDATE incidents SET escalation_level = :lvl WHERE incident_id = :inc_id"),
                    {"lvl": level, "inc_id": inc_id},
                )
                affected_rows = int(res.rowcount)
                _assert_single_row_updated(affected_rows, f"incident '{inc_id}'")
                _verify_readback(conn, "incidents", "incident_id", inc_id, {"escalation_level": level}, False, before_row=dict(row))
                output_payload = {"incident_id": inc_id, "escalation_level": level}

            elif act_type == ActionType.NOTIFY_STAKEHOLDER:
                notif_id = f"notif_{uuid.uuid4().hex[:8]}"
                role = params.get("recipient_role", "OPERATOR")
                msg = params.get("message", "Operational alert")
                _assert_not_expired_now()
                res = conn.execute(
                    text("INSERT INTO notifications (notification_id, recipient_role, message) VALUES (:id, :role, :msg)"),
                    {"id": notif_id, "role": role, "msg": msg},
                )
                affected_rows = int(res.rowcount)
                if affected_rows != 1:
                    raise ExecutionGatewayException(500, "WRITE_FAILED", "Expected 1 row inserted into notifications.")
                _verify_readback(conn, "notifications", "notification_id", notif_id, {"recipient_role": role, "message": msg}, False)
                output_payload = {"notification_id": notif_id, "recipient_role": role}

            elif act_type == ActionType.UPDATE_SLA_PRIORITY:
                sla_id = params.get("sla_id", action.target.resource_id)
                prio = params.get("new_priority", "P1")
                row = _select_unique_row(conn, "SELECT * FROM slas WHERE sla_id = :sla_id", {"sla_id": sla_id}, f"SLA '{sla_id}'")
                before_images.append({
                    "table": "slas", "pk_column": "sla_id", "pk_value": sla_id,
                    "plant_id": None, "has_plant_col": False,
                    "op": "UPDATE", "before_row": dict(row), "expected_after": {"priority": prio},
                })
                _persist_preimages()
                _assert_not_expired_now()
                res = conn.execute(
                    text("UPDATE slas SET priority = :prio WHERE sla_id = :sla_id"),
                    {"prio": prio, "sla_id": sla_id},
                )
                affected_rows = int(res.rowcount)
                _assert_single_row_updated(affected_rows, f"SLA '{sla_id}'")
                _verify_readback(conn, "slas", "sla_id", sla_id, {"priority": prio}, False, before_row=dict(row))
                output_payload = {"sla_id": sla_id, "priority": prio}

            # Final expiry & coordination-DB fence check right before commit
            _assert_not_expired_now()
            _assert_coord_fence_now()

        # Post-commit read-back verification (proves write survived commit)
        with engine.connect() as post_conn:
            for table, pk_col, pk_val, expected, use_plant, b_row in list(readback_specs):
                _verify_readback(post_conn, table, pk_col, pk_val, expected, use_plant, before_row=b_row, stage="POST_COMMIT")

        return affected_rows, output_payload, before_images, "POSTCONDITION_VERIFIED"

    def _ensure_operational_schema(self, engine) -> None:
        """Dev/test schema bootstrapper ONLY (never called in production)."""
        if config_mod.IS_PRODUCTION or not config_mod.SAGE_ALLOW_RUNTIME_SCHEMA_DDL:
            raise RuntimeError("Runtime schema DDL is prohibited in production.")
        with engine.begin() as conn:
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS inventory (
                    sku TEXT NOT NULL,
                    plant_id TEXT NOT NULL,
                    reorder_point INT DEFAULT 50,
                    quantity INT DEFAULT 100,
                    location TEXT DEFAULT 'Warehouse-A',
                    PRIMARY KEY (sku, plant_id)
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    sku TEXT NOT NULL,
                    quantity INT NOT NULL,
                    status TEXT DEFAULT 'PENDING',
                    plant_id TEXT NOT NULL
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS maintenance_schedules (
                    schedule_id TEXT PRIMARY KEY,
                    machine_id TEXT NOT NULL,
                    scheduled_date TEXT NOT NULL,
                    status TEXT DEFAULT 'PENDING'
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS work_orders (
                    work_order_id TEXT PRIMARY KEY,
                    machine_id TEXT NOT NULL,
                    description TEXT,
                    status TEXT DEFAULT 'OPEN'
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS production_schedules (
                    line_id TEXT NOT NULL,
                    plant_id TEXT NOT NULL,
                    shift_hours INT DEFAULT 8,
                    PRIMARY KEY (line_id, plant_id)
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS production_plans (
                    plan_id TEXT NOT NULL,
                    plant_id TEXT NOT NULL,
                    target_units INT DEFAULT 1000,
                    PRIMARY KEY (plan_id, plant_id)
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS supplier_orders (
                    order_id TEXT PRIMARY KEY,
                    delivery_date TEXT
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS incidents (
                    incident_id TEXT PRIMARY KEY,
                    escalation_level TEXT DEFAULT 'LEVEL_1'
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS notifications (
                    notification_id TEXT PRIMARY KEY,
                    recipient_role TEXT NOT NULL,
                    message TEXT NOT NULL
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS slas (
                    sla_id TEXT PRIMARY KEY,
                    priority TEXT DEFAULT 'P2'
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS execution_fence_v3 (
                    transaction_id TEXT PRIMARY KEY,
                    fencing_token INTEGER NOT NULL,
                    worker_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """))

    def _execute_compensating_operations(
        self,
        tx: Transaction,
        identity: Identity,
        dry_run: bool = False,
        fencing_context: Optional[Tuple[str, str, str, int, str]] = None,
    ) -> Tuple[int, str, List[Dict[str, Any]]]:
        """Executes REAL compensating SQL from durably persisted before-images with read-back verification
        and monotonic worker fencing. Never fabricates success when before-images are missing or DB rows
        cannot be restored.
        """
        if dry_run:
            return 0, "SUCCEEDED", []

        ws_id = tx.workspace_id or identity.workspace_id
        engine, _ = self._resolve_rw_engine(identity.tenant_id, ws_id, identity.session_id)
        insp = inspect(engine)
        has_fence_table = "execution_fence_v3" in set(insp.get_table_names())
        if fencing_context and config_mod.IS_PRODUCTION and not has_fence_table:
            raise ExecutionGatewayException(
                424,
                "FENCING_TABLE_MISSING",
                "Operational database lacks 'execution_fence_v3' table required for fenced production rollbacks.",
            )

        before_images = tx.before_images or []
        if not before_images:
            raise ExecutionGatewayException(
                409,
                "ROLLBACK_PREIMAGE_MISSING",
                f"Cannot roll back transaction '{tx.transaction_id}': no durable before-images were captured.",
            )

        def _checkpoint_step(step_idx: int, state: str, restored_at: Optional[str] = None, err: Optional[str] = None) -> None:
            if fencing_context:
                _, _, f_wid, f_tok, _ = fencing_context
                ok = self.tx_repo.update_before_image_step_state_atomic(
                    tx.transaction_id, tx.tenant_id, step_idx, state,
                    restored_at=restored_at, error=err,
                    expected_worker_id=f_wid, expected_fencing_token=f_tok,
                )
                if not ok:
                    raise ExecutionGatewayException(409, "LEASE_FENCED_OUT", f"Worker lease revoked before checkpointing step {step_idx}.")
            else:
                self.tx_repo.update_before_image_step_state_atomic(
                    tx.transaction_id, tx.tenant_id, step_idx, state, restored_at=restored_at, error=err
                )

        restored_rows = 0
        failed_steps: List[Dict[str, Any]] = []
        total_images = len(before_images)

        # Execute compensation steps in reverse order so multi-step changes unwind LIFO.
        for rev_pos, img in enumerate(reversed(before_images)):
            orig_idx = total_images - 1 - rev_pos
            table = str(img.get("table", ""))
            pk_col = str(img.get("pk_column", ""))
            pk_val = img.get("pk_value")
            plant_id = img.get("plant_id")
            has_plant_col = bool(img.get("has_plant_col", False))
            op = str(img.get("op", "")).upper()
            before_row = img.get("before_row")
            prior_state = img.get("rollback_state", "PENDING")

            if (
                table not in _ALLOWED_OPERATIONAL_TABLES
                or not _SAFE_IDENT_RE.match(pk_col)
                or pk_val is None
                or (has_plant_col and (not plant_id or str(plant_id).strip() in ("", "*")))
            ):
                err_msg = "INVALID_PREIMAGE_METADATA"
                failed_steps.append({"step": orig_idx, "table": table, "error": err_msg})
                _checkpoint_step(orig_idx, "FAILED", err=err_msg)
                continue

            # DELETE compensation is intentionally rejected until full row capture/FK-safe restore exists.
            if op == "DELETE":
                err_msg = "DELETE_COMPENSATION_UNSUPPORTED"
                failed_steps.append({"step": orig_idx, "table": table, "pk": pk_val, "error": err_msg})
                _checkpoint_step(orig_idx, "FAILED", err=err_msg)
                continue

            if op not in ("UPDATE", "INSERT"):
                err_msg = f"UNSUPPORTED_COMPENSATION_OP: {op}"
                failed_steps.append({"step": orig_idx, "table": table, "pk": pk_val, "error": err_msg})
                _checkpoint_step(orig_idx, "FAILED", err=err_msg)
                continue

            try:
                if fencing_context:
                    f_tx_id, f_tid, f_wid, f_tok, f_status = fencing_context
                    ok, reason = self.tx_repo.verify_lease_fence_atomic(f_tx_id, f_tid, f_wid, f_tok, expected_status=f_status)
                    if not ok:
                        raise ExecutionGatewayException(409, "LEASE_FENCED_OUT", f"Rollback worker lease revoked ({reason}).")

                with engine.begin() as conn:
                    if fencing_context:
                        f_tx_id, _, f_wid, f_tok, _ = fencing_context
                        self._assert_operational_fence(conn, f_tx_id, f_wid, f_tok, has_fence_table, require_fence=config_mod.IS_PRODUCTION)

                    where_sql = f"{pk_col} = :pk"
                    base_bind: Dict[str, Any] = {"pk": pk_val}
                    if has_plant_col:
                        where_sql += " AND plant_id = :plant_id"
                        base_bind["plant_id"] = plant_id

                    if op == "UPDATE":
                        if not isinstance(before_row, dict) or not before_row:
                            raise ValueError("Missing before_row snapshot for UPDATE compensation.")
                        update_cols = [c for c in before_row.keys() if c != pk_col and _SAFE_IDENT_RE.match(c)]
                        if not update_cols:
                            raise ValueError("No restorable columns in before_row.")
                        sel_cols = ", ".join(update_cols)

                        # Idempotent retry support: if a prior crash happened right after restoring
                        # and checkpointing this row, accept it without re-running UPDATE.
                        if prior_state == "RESTORED_VERIFIED":
                            prev_rows = conn.execute(text(f"SELECT {sel_cols} FROM {table} WHERE {where_sql}"), base_bind).mappings().fetchmany(2)
                            if len(prev_rows) == 1 and all(_strict_eq(prev_rows[0].get(c), before_row[c]) for c in update_cols):
                                restored_rows += 1
                                continue

                        set_clause = ", ".join(f"{c} = :col_{c}" for c in update_cols)
                        bind: Dict[str, Any] = {f"col_{c}": before_row[c] for c in update_cols}
                        bind.update(base_bind)
                        res = conn.execute(text(f"UPDATE {table} SET {set_clause} WHERE {where_sql}"), bind)
                        if int(res.rowcount) != 1:
                            raise RuntimeError(f"Expected 1 row restored, got {res.rowcount}.")
                        rb_rows = conn.execute(text(f"SELECT {sel_cols} FROM {table} WHERE {where_sql}"), base_bind).mappings().fetchmany(2)
                        if len(rb_rows) != 1:
                            raise RuntimeError(f"Read-back expected 1 row after compensation, got {len(rb_rows)}.")
                        rb = rb_rows[0]
                        for c in update_cols:
                            if not _strict_eq(rb.get(c), before_row[c]):
                                raise RuntimeError(f"Read-back mismatch on '{c}': expected {before_row[c]!r}, got {rb.get(c)!r}.")
                        restored_rows += 1

                    elif op == "INSERT":
                        existing_rows = conn.execute(text(f"SELECT 1 FROM {table} WHERE {where_sql}"), base_bind).fetchmany(2)
                        if len(existing_rows) == 0 and prior_state == "RESTORED_VERIFIED":
                            restored_rows += 1
                            continue
                        if len(existing_rows) == 0 and prior_state != "RESTORED_VERIFIED":
                            raise RuntimeError("Inserted row not found for compensating DELETE (prior state not checkpointed).")
                        if len(existing_rows) > 1:
                            raise RuntimeError(f"Ambiguous INSERT compensation matched {len(existing_rows)} rows.")
                        res = conn.execute(text(f"DELETE FROM {table} WHERE {where_sql}"), base_bind)
                        if int(res.rowcount) != 1:
                            raise RuntimeError(f"Expected 1 inserted row removed, got {res.rowcount}.")
                        rb = conn.execute(text(f"SELECT 1 FROM {table} WHERE {where_sql}"), base_bind).fetchmany(2)
                        if len(rb) != 0:
                            raise RuntimeError("Inserted row still present after compensating DELETE.")
                        restored_rows += 1

                _checkpoint_step(orig_idx, "RESTORED_VERIFIED", restored_at=datetime.now(timezone.utc).isoformat())
            except ExecutionGatewayException as gw_err:
                if gw_err.code == "LEASE_FENCED_OUT":
                    raise
                failed_steps.append({"step": orig_idx, "table": table, "pk": pk_val, "error": gw_err.message})
                _checkpoint_step(orig_idx, "FAILED", err=gw_err.message)
            except Exception as step_err:
                failed_steps.append({"step": orig_idx, "table": table, "pk": pk_val, "error": str(step_err)})
                try:
                    _checkpoint_step(orig_idx, "FAILED", err=str(step_err))
                except ExecutionGatewayException as fence_err:
                    if fence_err.code == "LEASE_FENCED_OUT":
                        raise
                except Exception:
                    pass

        if not failed_steps and restored_rows > 0:
            return restored_rows, "SUCCEEDED", []
        if restored_rows > 0 and failed_steps:
            return restored_rows, "PARTIALLY_RECOVERED", failed_steps
        return 0, "FAILED", failed_steps

    # =========================================================================
    # CRASH RECOVERY / STALE-LEASE RECONCILIATION (TWO-PHASE FENCED)
    # =========================================================================

    def reconcile_stale_transaction(
        self,
        transaction_id: str,
        identity: Identity,
        stale_after_seconds: int = 300,
    ) -> Dict[str, Any]:
        """Reconciles a transaction stuck in EXECUTING or ROLLING_BACK after a worker crash.

        Phase 1: Atomically bumps `fencing_token` in `transactions_v3` and acquires reconciler lease.
        Phase 2: Advances `execution_fence_v3` in the operational DB (when present; mandatory in prod)
                 to serialize against and permanently fence out any paused stale worker.
        Phase 3: Inspects live operational DB state (fetchmany(2)) against before_images.
        Phase 4: Transitions `transactions_v3` under the reconciler's fencing token.
        """
        if not identity or not identity.user_id:
            raise ExecutionGatewayException(401, "UNAUTHENTICATED", "Authentication identity required.")
        if not identity.session_id:
            raise ExecutionGatewayException(401, "MISSING_SESSION", "Session context required.")
        tx = self.tx_repo.get_by_id(transaction_id, identity.tenant_id)
        if not tx:
            raise ExecutionGatewayException(404, "TRANSACTION_NOT_FOUND", f"Transaction '{transaction_id}' not found.")
        ws_id = tx.workspace_id or identity.workspace_id
        if tx.workspace_id and identity.workspace_id and tx.workspace_id != identity.workspace_id:
            raise ExecutionGatewayException(403, "WORKSPACE_MISMATCH", "Transaction workspace mismatch.")

        authz_decision = self.auth_svc.evaluate(
            AuthorizationContext(
                identity=identity.to_user_identity(),
                required_permission="transaction.rollback",
                scope=AuthorizationScope(
                    tenant_id=identity.tenant_id,
                    workspace_id=ws_id,
                    session_id=identity.session_id,
                    plant_id=tx.plant_id,
                ),
                data_mode=tx.data_mode,
            )
        )
        if authz_decision.effect == AuthzDecisionEffect.DENY:
            raise ExecutionGatewayException(403, "AUTHORIZATION_DENIED", authz_decision.reason)

        if tx.status not in (TransactionStatus.EXECUTING, TransactionStatus.ROLLING_BACK):
            return {"transaction_id": transaction_id, "status": tx.status.value, "action": "NO_OP"}

        # Phase 1: Atomically verify staleness, bump monotonic fencing_token, and hold reconciler lease
        ok, reason, prior_status, rec_token = self.tx_repo.begin_stale_lease_reconciliation_atomic(
            transaction_id, identity.tenant_id, ws_id, stale_after_seconds, self._worker_id
        )
        if not ok:
            raise ExecutionGatewayException(409, reason, f"Cannot reconcile transaction: {reason}.")

        before_images = tx.before_images or []
        try:
            engine, _ = self._resolve_rw_engine(identity.tenant_id, ws_id, identity.session_id)
            has_fence_table = "execution_fence_v3" in set(inspect(engine).get_table_names())
            # Phase 2: Advance operational DB fence BEFORE inspecting state or returning early on empty preimages
            with engine.begin() as fence_conn:
                self._assert_operational_fence(
                    fence_conn, transaction_id, self._worker_id, rec_token,
                    has_fence_table, require_fence=config_mod.IS_PRODUCTION,
                )
        except ExecutionGatewayException as rec_err:
            self.tx_repo.record_execution_outcome_atomic(
                transaction_id, identity.tenant_id, TransactionStatus.FAILED_OR_UNKNOWN,
                failure_reason=f"Reconciliation could not establish operational fence: {rec_err.message}",
                failure_code=rec_err.code,
                expected_worker_id=self._worker_id,
                expected_fencing_token=rec_token,
            )
            raise

        if not before_images:
            self.tx_repo.record_execution_outcome_atomic(
                transaction_id, identity.tenant_id, TransactionStatus.FAILED_OR_UNKNOWN,
                failure_reason="Stale lease reclaimed with no before-images; manual reconciliation required.",
                failure_code="CRASH_NO_PREIMAGE",
                expected_worker_id=self._worker_id,
                expected_fencing_token=rec_token,
            )
            return {"transaction_id": transaction_id, "status": TransactionStatus.FAILED_OR_UNKNOWN.value, "action": "RECLAIMED_FAILED_OR_UNKNOWN", "fencing_token": rec_token}

        all_match_before = True
        any_match_after = False
        indeterminate = False

        with engine.connect() as conn:
            for img in before_images:
                table = str(img.get("table", ""))
                pk_col = str(img.get("pk_column", ""))
                pk_val = img.get("pk_value")
                plant_id = img.get("plant_id")
                has_plant_col = bool(img.get("has_plant_col", False))
                op = str(img.get("op", "")).upper()
                before_row = img.get("before_row")
                expected_after = img.get("expected_after") or {}

                if (
                    table not in _ALLOWED_OPERATIONAL_TABLES
                    or not _SAFE_IDENT_RE.match(pk_col)
                    or pk_val is None
                    or (has_plant_col and (not plant_id or str(plant_id).strip() in ("", "*")))
                ):
                    indeterminate = True
                    continue
                where_sql = f"{pk_col} = :pk"
                bind: Dict[str, Any] = {"pk": pk_val}
                if has_plant_col:
                    where_sql += " AND plant_id = :plant_id"
                    bind["plant_id"] = plant_id
                rows = conn.execute(text(f"SELECT * FROM {table} WHERE {where_sql}"), bind).mappings().fetchmany(2)
                if len(rows) > 1:
                    indeterminate = True
                    all_match_before = False
                    continue
                row = rows[0] if rows else None
                if op == "INSERT":
                    if row is None:
                        continue
                    any_match_after = True
                    all_match_before = False
                elif op == "UPDATE":
                    if not row:
                        indeterminate = True
                        all_match_before = False
                        continue
                    is_before = isinstance(before_row, dict) and all(_strict_eq(row.get(k), v) for k, v in before_row.items())
                    is_after = bool(expected_after) and all(_strict_eq(row.get(k), v) for k, v in expected_after.items())
                    if is_before:
                        continue
                    all_match_before = False
                    if is_after:
                        any_match_after = True
                    else:
                        indeterminate = True
                else:
                    indeterminate = True
                    all_match_before = False

        if prior_status == TransactionStatus.ROLLING_BACK.value and all_match_before and not indeterminate:
            target_status, rb_stat, code = TransactionStatus.ROLLED_BACK, "SUCCEEDED", "CRASH_RECONCILED_ROLLED_BACK"
        elif any_match_after and not indeterminate:
            target_status, rb_stat, code = TransactionStatus.ROLLBACK_PENDING, "PENDING_RECOVERY", "CRASH_WRITE_CONFIRMED"
        else:
            target_status, rb_stat, code = TransactionStatus.FAILED_OR_UNKNOWN, "FAILED", "CRASH_INDETERMINATE"

        recorded = self.tx_repo.record_execution_outcome_atomic(
            transaction_id, identity.tenant_id, target_status,
            failure_reason=f"Reconciled stale {prior_status} lease: {code}",
            failure_code=code,
            rollback_status=rb_stat,
            expected_worker_id=self._worker_id,
            expected_fencing_token=rec_token,
        )
        if not recorded:
            raise ExecutionGatewayException(409, "LEASE_FENCED_OUT", "Reconciler lease was superseded during reconciliation.")
        return {"transaction_id": transaction_id, "status": target_status.value, "reconciliation_code": code, "fencing_token": rec_token}


# Global singleton instance
execution_gateway = ExecutionGateway()
