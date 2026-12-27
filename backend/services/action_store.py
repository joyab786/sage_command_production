# backend/services/action_store.py
"""
SageCommand V3 — Action Repository Service
Provides thread-safe storage, retrieval, filtering, idempotency checking,
and status updates for Action domain objects.
Enforces SQLite persistence (survives restarts/workers) and guarded status transitions.
"""

import os
import json
import sqlite3
import threading
import time
from typing import Dict, List, Optional, Tuple, Set, Any
from collections import OrderedDict

try:
    from core.config import MEMORY_DB_PATH
    from data.schemas.action_contract import Action, ActionStatus, ActionType, RiskLevel
except ModuleNotFoundError:
    from backend.core.config import MEMORY_DB_PATH
    from backend.data.schemas.action_contract import Action, ActionStatus, ActionType, RiskLevel


# Guarded Action Lifecycle State Transition Matrix (Constraint AM).
# Terminal states map to empty sets so completed/cancelled/rejected actions
# cannot be reopened or re-executed.
VALID_TRANSITIONS: Dict[ActionStatus, Set[ActionStatus]] = {
    ActionStatus.PROPOSED: {
        ActionStatus.VALIDATING, ActionStatus.READY, ActionStatus.AWAITING_APPROVAL,
        ActionStatus.APPROVED, ActionStatus.EXECUTING, ActionStatus.REJECTED, ActionStatus.CANCELLED, ActionStatus.STALE
    },
    ActionStatus.VALIDATING: {
        ActionStatus.POLICY_REVIEW, ActionStatus.READY, ActionStatus.REJECTED, ActionStatus.CANCELLED, ActionStatus.STALE
    },
    ActionStatus.POLICY_REVIEW: {
        ActionStatus.AWAITING_APPROVAL, ActionStatus.READY, ActionStatus.APPROVED, ActionStatus.REJECTED, ActionStatus.CANCELLED, ActionStatus.STALE
    },
    ActionStatus.AWAITING_APPROVAL: {
        ActionStatus.APPROVED, ActionStatus.REJECTED, ActionStatus.CANCELLED, ActionStatus.STALE
    },
    ActionStatus.APPROVED: {
        ActionStatus.READY, ActionStatus.EXECUTING, ActionStatus.SUCCEEDED, ActionStatus.CANCELLED, ActionStatus.STALE
    },
    ActionStatus.READY: {
        ActionStatus.EXECUTING, ActionStatus.SUCCEEDED, ActionStatus.CANCELLED, ActionStatus.STALE
    },
    ActionStatus.EXECUTING: {
        ActionStatus.SUCCEEDED, ActionStatus.FAILED
    },
    ActionStatus.SUCCEEDED: {
        ActionStatus.ROLLED_BACK, ActionStatus.ROLLBACK_FAILED
    },
    ActionStatus.FAILED: {
        ActionStatus.ROLLED_BACK, ActionStatus.ROLLBACK_FAILED
    },
    ActionStatus.ROLLED_BACK: set(),
    ActionStatus.ROLLBACK_FAILED: set(),
    ActionStatus.REJECTED: set(),
    ActionStatus.CANCELLED: set(),
    ActionStatus.EXPIRED: set(),
    ActionStatus.STALE: set(),
}


class ActionStore:
    """
    Persistent Action Repository with Write-Through Cache.
    Guarantees persistence across restarts/workers and enforces guarded state transitions.
    """

    def __init__(self, db_path: str = MEMORY_DB_PATH):
        self._lock = threading.RLock()
        self._db_path = db_path
        # `:memory:` needs one shared connection so tables persist across calls in tests.
        self._mem_conn = (
            sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            if db_path == ":memory:"
            else None
        )
        if self._mem_conn:
            self._mem_conn.row_factory = sqlite3.Row
        self._actions: Dict[str, Action] = OrderedDict()
        self._idempotency_cache: Dict[str, Tuple[float, Action]] = {}
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        """Acquires a SQLite connection configured for WAL and busy timeout."""
        if self._mem_conn:
            return self._mem_conn
        conn = sqlite3.connect(self._db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    def _get_tx_connection(self) -> sqlite3.Connection:
        """Acquires an autocommit SQLite connection for explicit BEGIN IMMEDIATE transactions."""
        if self._mem_conn:
            return self._mem_conn
        # isolation_level=None disables Python sqlite3 implicit transactions so
        # BEGIN IMMEDIATE acquires the write lock up front across workers/processes.
        conn = sqlite3.connect(self._db_path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    def _close_connection(self, conn: sqlite3.Connection) -> None:
        if conn is not self._mem_conn:
            conn.close()

    def _init_db(self):
        """Initializes the actions_v3 SQLite table and indexes."""
        with self._lock:
            conn = self._get_tx_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS actions_v3 (
                        action_id TEXT PRIMARY KEY,
                        tenant_id TEXT NOT NULL,
                        workspace_id TEXT NOT NULL,
                        session_id TEXT NOT NULL,
                        action_type TEXT NOT NULL,
                        status TEXT NOT NULL,
                        system_risk_level TEXT NOT NULL,
                        data_mode TEXT NOT NULL,
                        mission_id TEXT,
                        incident_id TEXT,
                        idempotency_key TEXT,
                        created_at TEXT NOT NULL,
                        payload_json TEXT NOT NULL
                    )
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_actions_v3_tenant ON actions_v3(tenant_id, created_at)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_actions_v3_idemp ON actions_v3(tenant_id, idempotency_key)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_actions_v3_idemp_ws ON actions_v3(tenant_id, workspace_id, idempotency_key)")
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                self._close_connection(conn)

    def save(self, action: Action, idempotency_key: Optional[str] = None) -> Action:
        """Stores a new or updated action persistently in SQLite and write-through cache.

        Enforces tenant and workspace isolation atomically inside a BEGIN IMMEDIATE
        transaction (multi-process safe). In-memory caches are updated ONLY after
        the SQLite transaction commits. Any ownership or persistence error propagates.
        """
        action_id = (action.action_id or "").strip() if isinstance(action.action_id, str) else ""
        action_tenant = (action.tenant_id or "").strip() if isinstance(action.tenant_id, str) else ""
        action_workspace = (action.workspace_id or "").strip() if isinstance(action.workspace_id, str) else ""
        if not action_id:
            raise ValueError("Non-empty action_id is required to save an action.")
        if not action_tenant:
            raise ValueError("Non-empty tenant_id is required to save an action.")
        if not action_workspace:
            raise ValueError("Non-empty workspace_id is required to save an action.")

        effective_key = idempotency_key or action.idempotency_key
        action_json = json.dumps(action.model_dump())

        with self._lock:
            conn = self._get_tx_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                # Check existing owner inside the write-locked transaction before upsert
                # so cross-tenant or cross-workspace overwrites always fail closed.
                row = conn.execute(
                    "SELECT tenant_id, workspace_id FROM actions_v3 WHERE action_id = ?",
                    (action_id,)
                ).fetchone()
                if row:
                    if row["tenant_id"] != action_tenant:
                        raise PermissionError(
                            f"Cannot overwrite action '{action_id}' owned by another tenant."
                        )
                    if row["workspace_id"] != action_workspace:
                        raise PermissionError(
                            f"Cannot overwrite action '{action_id}' owned by another workspace."
                        )

                # Conditional ON CONFLICT WHERE acts as a second DB-level fence against
                # replacing a record owned by a different tenant or workspace.
                cur = conn.execute("""
                    INSERT INTO actions_v3 (
                        action_id, tenant_id, workspace_id, session_id,
                        action_type, status, system_risk_level, data_mode,
                        mission_id, incident_id, idempotency_key, created_at,
                        payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(action_id) DO UPDATE SET
                        session_id = excluded.session_id,
                        action_type = excluded.action_type,
                        status = excluded.status,
                        system_risk_level = excluded.system_risk_level,
                        data_mode = excluded.data_mode,
                        mission_id = excluded.mission_id,
                        incident_id = excluded.incident_id,
                        idempotency_key = excluded.idempotency_key,
                        payload_json = excluded.payload_json
                    WHERE actions_v3.tenant_id = excluded.tenant_id
                      AND actions_v3.workspace_id = excluded.workspace_id
                """, (
                    action_id,
                    action_tenant,
                    action_workspace,
                    action.session_id or "",
                    action.action_type.value,
                    action.status.value,
                    action.system_risk_level.value,
                    action.data_mode,
                    action.mission_id,
                    action.incident_id,
                    effective_key,
                    action.created_at,
                    action_json
                ))
                if cur.rowcount != 1:
                    raise PermissionError(
                        f"Atomic ownership verification failed for action '{action_id}'."
                    )

                conn.execute("COMMIT")
            except Exception:
                # Attempt rollback without masking the original ownership or SQL error.
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                self._close_connection(conn)

            # Update in-memory caches ONLY after durable commit succeeded
            self._actions[action_id] = action
            if effective_key:
                cache_key = f"{action_tenant}:{action_workspace}:{effective_key}"
                self._idempotency_cache[cache_key] = (time.time(), action)
            return action

    def get_by_id(self, action_id: str, tenant_id: str) -> Optional[Action]:
        """Retrieves an action by ID from SQLite, enforcing tenant isolation (fails closed on empty tenant_id)."""
        norm_tenant = (tenant_id or "").strip() if isinstance(tenant_id, str) else ""
        if not norm_tenant:
            return None
        with self._lock:
            conn = self._get_connection()
            try:
                cursor = conn.execute(
                    "SELECT payload_json FROM actions_v3 WHERE action_id = ? AND tenant_id = ?",
                    (action_id, norm_tenant)
                )
                row = cursor.fetchone()
                if row:
                    action = Action(**json.loads(row["payload_json"]))
                    self._actions[action_id] = action
                    return action
                # Evict stale cached copy if absent from authoritative DB
                cached = self._actions.get(action_id)
                if cached and cached.tenant_id == norm_tenant:
                    self._actions.pop(action_id, None)
                return None
            finally:
                self._close_connection(conn)

    def get_by_scope(self, action_id: str, tenant_id: str, workspace_id: str) -> Optional[Action]:
        """Retrieves an action by ID from SQLite, strictly enforcing tenant and workspace isolation."""
        norm_tenant = (tenant_id or "").strip() if isinstance(tenant_id, str) else ""
        norm_ws = (workspace_id or "").strip() if isinstance(workspace_id, str) else ""
        if not norm_tenant or not norm_ws:
            return None
        with self._lock:
            conn = self._get_connection()
            try:
                cursor = conn.execute(
                    "SELECT payload_json FROM actions_v3 WHERE action_id = ? AND tenant_id = ? AND workspace_id = ?",
                    (action_id, norm_tenant, norm_ws)
                )
                row = cursor.fetchone()
                if row:
                    action = Action(**json.loads(row["payload_json"]))
                    self._actions[action_id] = action
                    return action
                return None
            finally:
                self._close_connection(conn)

    get_action = get_by_id

    def get(self, action_id: str, tenant_id: Optional[str] = None) -> Optional[Action]:
        """Convenience accessor to retrieve action by ID with optional tenant isolation."""
        if tenant_id is not None:
            return self.get_by_id(action_id, tenant_id)
        return self.find_existing_by_id(action_id)

    def find_existing_by_id(self, action_id: str) -> Optional[Action]:
        """Looks up action across any tenant in SQLite (for cross-tenant detection)."""
        with self._lock:
            conn = self._get_connection()
            try:
                cursor = conn.execute(
                    "SELECT payload_json FROM actions_v3 WHERE action_id = ?",
                    (action_id,)
                )
                row = cursor.fetchone()
                if row:
                    action = Action(**json.loads(row["payload_json"]))
                    self._actions[action_id] = action
                    return action
                return None
            finally:
                self._close_connection(conn)

    def check_idempotency(
        self,
        tenant_id: str,
        idempotency_key: str,
        workspace_id: str = "",
    ) -> Optional[Action]:
        """Checks if an idempotency key was recorded for (tenant_id, workspace_id)."""
        # Require all three scope parts so idempotency keys never leak across tenants or workspaces.
        norm_tenant = (tenant_id or "").strip() if isinstance(tenant_id, str) else ""
        norm_key = (idempotency_key or "").strip() if isinstance(idempotency_key, str) else ""
        norm_ws = (workspace_id or "").strip() if isinstance(workspace_id, str) else ""
        if not norm_tenant or not norm_key or not norm_ws:
            return None

        with self._lock:
            conn = self._get_connection()
            try:
                cursor = conn.execute(
                    """
                    SELECT payload_json FROM actions_v3
                    WHERE tenant_id = ? AND workspace_id = ? AND idempotency_key = ?
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (norm_tenant, norm_ws, norm_key)
                )
                row = cursor.fetchone()
                if row:
                    action = Action(**json.loads(row["payload_json"]))
                    cache_key = f"{norm_tenant}:{norm_ws}:{norm_key}"
                    self._idempotency_cache[cache_key] = (time.time(), action)
                    return action
                return None
            finally:
                self._close_connection(conn)

    def list_actions(
        self,
        tenant_id: str,
        workspace_id: Optional[str] = None,
        action_type: Optional[ActionType] = None,
        status: Optional[ActionStatus] = None,
        risk_level: Optional[RiskLevel] = None,
        data_mode: Optional[str] = None,
        mission_id: Optional[str] = None,
        incident_id: Optional[str] = None,
        limit: int = 20,
        offset: int = 0
    ) -> Tuple[List[Action], int]:
        """Lists actions from SQLite scoped to tenant (and workspace when supplied)."""
        norm_tenant = (tenant_id or "").strip() if isinstance(tenant_id, str) else ""
        if not norm_tenant:
            return [], 0
        if workspace_id is not None and not str(workspace_id).strip():
            return [], 0

        safe_limit = min(max(1, limit), 100)
        safe_offset = max(0, offset)
        where_clauses = ["tenant_id = ?"]
        params: List[Any] = [norm_tenant]

        if workspace_id is not None:
            where_clauses.append("workspace_id = ?")
            params.append(str(workspace_id).strip())
        if action_type:
            where_clauses.append("action_type = ?")
            params.append(action_type.value if hasattr(action_type, "value") else str(action_type))
        if status:
            where_clauses.append("status = ?")
            params.append(status.value if hasattr(status, "value") else str(status))
        if risk_level:
            where_clauses.append("system_risk_level = ?")
            params.append(risk_level.value if hasattr(risk_level, "value") else str(risk_level))
        if data_mode:
            where_clauses.append("data_mode = ?")
            params.append(data_mode)
        if mission_id:
            where_clauses.append("mission_id = ?")
            params.append(mission_id)
        if incident_id:
            where_clauses.append("incident_id = ?")
            params.append(incident_id)

        where_sql = " AND ".join(where_clauses)

        with self._lock:
            conn = self._get_connection()
            try:
                total = conn.execute(
                    f"SELECT COUNT(*) FROM actions_v3 WHERE {where_sql}",
                    params
                ).fetchone()[0]
                rows = conn.execute(
                    f"SELECT payload_json FROM actions_v3 WHERE {where_sql} ORDER BY rowid DESC LIMIT ? OFFSET ?",
                    params + [safe_limit, safe_offset]
                ).fetchall()
                actions = [Action(**json.loads(r["payload_json"])) for r in rows]
                return actions, total
            finally:
                self._close_connection(conn)

    def update_status(
        self,
        action_id: str,
        tenant_id: Any,
        new_status: Optional[ActionStatus] = None,
        workspace_id: Optional[str] = None,
    ) -> Optional[Action]:
        """
        Transitions an action to a new lifecycle status atomically in SQLite.
        Enforces strict tenant isolation (and workspace isolation when provided)
        and guarded state transitions (Constraint AM) inside BEGIN IMMEDIATE.
        """
        # Guard against legacy positional calls that passed ActionStatus as tenant_id.
        if isinstance(tenant_id, ActionStatus) or not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError("Explicit non-empty tenant_id is required for action_store.update_status().")
        if new_status is None:
            raise ValueError("new_status is required for action_store.update_status().")
        norm_tenant = tenant_id.strip()
        norm_ws: Optional[str] = None
        if workspace_id is not None:
            norm_ws = workspace_id.strip() if isinstance(workspace_id, str) else ""
            if not norm_ws:
                return None

        with self._lock:
            conn = self._get_tx_connection()
            updated_action: Optional[Action] = None
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT tenant_id, workspace_id, status, payload_json FROM actions_v3 WHERE action_id = ?",
                    (action_id,)
                ).fetchone()
                if not row:
                    conn.execute("COMMIT")
                    return None
                if row["tenant_id"] != norm_tenant:
                    conn.execute("COMMIT")
                    return None
                if norm_ws is not None and row["workspace_id"] != norm_ws:
                    conn.execute("COMMIT")
                    return None

                act = Action(**json.loads(row["payload_json"]))
                allowed = VALID_TRANSITIONS.get(act.status, set())
                if new_status not in allowed:
                    raise ValueError(
                        f"Invalid action status transition: '{act.status.value}' cannot transition to '{new_status.value}'."
                    )

                old_status_val = act.status.value
                act.status = new_status
                payload_json = json.dumps(act.model_dump())

                # Compare-and-swap on old status prevents concurrent writers from applying
                # conflicting transitions even across separate worker processes.
                cur = conn.execute(
                    """
                    UPDATE actions_v3
                    SET status = ?, payload_json = ?
                    WHERE action_id = ? AND tenant_id = ? AND workspace_id = ? AND status = ?
                    """,
                    (new_status.value, payload_json, action_id, norm_tenant, row["workspace_id"], old_status_val)
                )
                if cur.rowcount != 1:
                    raise RuntimeError(
                        f"Atomic status update failed for action '{action_id}'."
                    )

                conn.execute("COMMIT")
                updated_action = act
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                self._close_connection(conn)

            # Update caches ONLY after transaction commits
            if updated_action is not None:
                self._actions[action_id] = updated_action
                if updated_action.idempotency_key:
                    cache_key = f"{updated_action.tenant_id}:{updated_action.workspace_id}:{updated_action.idempotency_key}"
                    self._idempotency_cache[cache_key] = (time.time(), updated_action)
            return updated_action

    def clear(self):
        """Clears SQLite table and in-memory caches (for test isolation)."""
        with self._lock:
            conn = self._get_tx_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM actions_v3")
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                self._close_connection(conn)
            self._actions.clear()
            self._idempotency_cache.clear()


# Global singleton store instance
action_store = ActionStore()
