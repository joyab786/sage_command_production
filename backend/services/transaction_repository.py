# backend/services/transaction_repository.py
"""
SageCommand V3 — Transaction Repository Architecture
Provides abstract and SQLite persistent storage for Transactions and Transaction Plans.
Enforces multi-tenant isolation, thread safety, and deterministic idempotency retrieval.
"""

import abc
import json
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any

try:
    from core.config import SAGE_TRANSACTIONS_DB_PATH, SAGE_TRANSACTION_MAX_PAYLOAD_SIZE
    from governance.audit import log_security_event
    from governance.redaction import sanitize_payload
    from data.schemas.transaction_contract import (
        Transaction,
        TransactionPlan,
        TransactionStatus,
        TransactionType,
        RollbackCapability
    )
except ModuleNotFoundError:
    from backend.core.config import SAGE_TRANSACTIONS_DB_PATH, SAGE_TRANSACTION_MAX_PAYLOAD_SIZE
    from backend.governance.audit import log_security_event
    from backend.governance.redaction import sanitize_payload
    from backend.data.schemas.transaction_contract import (
        Transaction,
        TransactionPlan,
        TransactionStatus,
        TransactionType,
        RollbackCapability
    )


class TransactionRepository(abc.ABC):
    """Abstract interface defining transaction persistence operations."""

    @abc.abstractmethod
    def save(self, transaction: Transaction) -> Transaction:
        """Persists or updates a transaction."""
        pass

    @abc.abstractmethod
    def get_by_id(self, transaction_id: str, tenant_id: str) -> Optional[Transaction]:
        """Retrieves a transaction strictly bounded by tenant isolation."""
        pass

    @abc.abstractmethod
    def get_by_idempotency_key(self, idempotency_key: str, tenant_id: str) -> Optional[Transaction]:
        """Retrieves an existing transaction by idempotency key within tenant scope."""
        pass

    @abc.abstractmethod
    def list_transactions(
        self,
        tenant_id: str,
        workspace_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 50,
        offset: int = 0
    ) -> List[Transaction]:
        """Queries transactions matching tenant and optional filter criteria."""
        pass

    @abc.abstractmethod
    def update_status(
        self,
        transaction_id: str,
        tenant_id: str,
        status: TransactionStatus,
        failure_reason: Optional[str] = None,
        failure_code: Optional[str] = None
    ) -> bool:
        """Updates the status and failure details of a transaction."""
        pass

    def claim_for_execution_atomic(
        self,
        transaction_id: str,
        tenant_id: str,
        workspace_id: str,
        allowed_statuses: List[TransactionStatus],
        worker_id: str,
        now_utc: Optional[datetime] = None,
    ) -> tuple:
        """Atomically claims a transaction for execution while enforcing expiry."""
        raise NotImplementedError

    def claim_for_rollback_atomic(
        self,
        transaction_id: str,
        tenant_id: str,
        workspace_id: str,
        worker_id: str,
        now_utc: Optional[datetime] = None,
    ) -> tuple:
        """Atomically claims a transaction for rollback."""
        raise NotImplementedError

    def save_before_images_atomic(
        self,
        transaction_id: str,
        tenant_id: str,
        before_images: List[Dict[str, Any]],
        expected_worker_id: Optional[str] = None,
        expected_fencing_token: Optional[int] = None,
    ) -> bool:
        """Durably persists captured before-images for verified rollback."""
        raise NotImplementedError

    def update_before_image_step_state_atomic(
        self,
        transaction_id: str,
        tenant_id: str,
        step_index: int,
        rollback_state: str,
        restored_at: Optional[str] = None,
        error: Optional[str] = None,
        expected_worker_id: Optional[str] = None,
        expected_fencing_token: Optional[int] = None,
    ) -> bool:
        """Durably checkpoints per-step rollback progress inside before_images_json."""
        raise NotImplementedError

    def verify_lease_fence_atomic(
        self,
        transaction_id: str,
        tenant_id: str,
        worker_id: str,
        fencing_token: int,
        expected_status: Optional[str] = None,
    ) -> tuple:
        """Verifies worker still holds the authoritative monotonic fencing token."""
        raise NotImplementedError

    def begin_stale_lease_reconciliation_atomic(
        self,
        transaction_id: str,
        tenant_id: str,
        workspace_id: str,
        stale_after_seconds: int,
        reconciler_id: str,
        now_utc: Optional[datetime] = None,
    ) -> tuple:
        """Atomically verifies lease staleness, bumps fencing_token, and claims reconciler lease."""
        raise NotImplementedError

    def reclaim_stale_lease_atomic(
        self,
        transaction_id: str,
        tenant_id: str,
        workspace_id: str,
        stale_after_seconds: int,
        target_status: TransactionStatus,
        failure_reason: Optional[str] = None,
        failure_code: Optional[str] = None,
        rollback_status: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> tuple:
        """Safely transitions a crashed worker's stale EXECUTING/ROLLING_BACK lease."""
        raise NotImplementedError

    def record_approval_atomic(
        self,
        transaction_id: str,
        tenant_id: str,
        workspace_id: str,
        approved_by: str,
        approved_at: str,
        approval_reference: str,
        expected_plan_hash: str,
        now_utc: Optional[datetime] = None,
    ) -> Optional[Transaction]:
        """Atomically records human approval binding to plan_hash and transitions to READY."""
        raise NotImplementedError

    def record_execution_outcome_atomic(
        self,
        transaction_id: str,
        tenant_id: str,
        status: TransactionStatus,
        result_json: Optional[str] = None,
        failure_reason: Optional[str] = None,
        failure_code: Optional[str] = None,
        rollback_status: Optional[str] = None,
        expected_worker_id: Optional[str] = None,
        expected_fencing_token: Optional[int] = None,
    ) -> bool:
        """Atomically persists final outcome and releases execution lease."""
        raise NotImplementedError

    def get_idempotency_record(
        self,
        tenant_id: str,
        workspace_id: str,
        idempotency_key: str,
    ) -> Optional[Dict[str, Any]]:
        return None

    def save_idempotency_record(
        self,
        tenant_id: str,
        workspace_id: str,
        idempotency_key: str,
        scope_hash: str,
        action_id: Optional[str],
        transaction_id: Optional[str],
        user_id: str,
        session_id: str,
        result_json: str,
    ) -> None:
        return None


class SQLiteTransactionRepository(TransactionRepository):
    """
    Thread-safe SQLite implementation of TransactionRepository.
    Stores transactions in the `transactions_v3` table.
    """

    def __init__(self, db_path: str = SAGE_TRANSACTIONS_DB_PATH):
        self.db_path = db_path
        self._lock = threading.RLock()
        self._is_memory = (db_path == ":memory:")
        self._shared_conn: Optional[sqlite3.Connection] = None
        if self._is_memory:
            self._shared_conn = sqlite3.connect(":memory:", check_same_thread=False)
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        if self._is_memory and self._shared_conn:
            return self._shared_conn
        conn = sqlite3.connect(self.db_path, timeout=15.0, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=15000;")
        return conn

    def _get_tx_connection(self) -> sqlite3.Connection:
        if self._is_memory and self._shared_conn:
            return self._shared_conn
        conn = sqlite3.connect(self.db_path, timeout=15.0, check_same_thread=False, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=15000;")
        return conn

    def _init_db(self):
        with self._lock:
            conn = self._get_connection()
            try:
                # transactions_v3 coordinates multi-worker execution leases, monotonic fencing tokens,
                # plan hashes, approval evidence, and captured before-images for recovery.
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS transactions_v3 (
                        transaction_id TEXT PRIMARY KEY,
                        tenant_id TEXT NOT NULL,
                        workspace_id TEXT NOT NULL,
                        session_id TEXT NOT NULL,
                        plant_id TEXT,
                        action_id TEXT NOT NULL,
                        action_version TEXT NOT NULL,
                        status TEXT NOT NULL,
                        transaction_type TEXT NOT NULL,
                        data_mode TEXT NOT NULL,
                        access_mode TEXT NOT NULL,
                        idempotency_key TEXT,
                        transaction_plan_hash TEXT NOT NULL,
                        plan_json TEXT NOT NULL,
                        failure_reason TEXT,
                        failure_code TEXT,
                        created_at TEXT NOT NULL,
                        expires_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        requested_by TEXT DEFAULT '',
                        approved_by TEXT,
                        approved_at TEXT,
                        approval_reference TEXT,
                        approval_plan_hash TEXT,
                        before_images_json TEXT DEFAULT '[]',
                        execution_result_json TEXT,
                        rollback_status TEXT DEFAULT 'NOT_INITIATED',
                        lease_owner TEXT,
                        lease_acquired_at TEXT,
                        fencing_token INTEGER NOT NULL DEFAULT 0
                    );
                """)
                # Backward-compatible migration adds new columns to pre-existing SQLite files
                # in place without discarding historical transaction records.
                existing_cols = {
                    r[1] for r in conn.execute("PRAGMA table_info(transactions_v3);").fetchall()
                }
                migrations = [
                    ("requested_by", "TEXT DEFAULT ''"),
                    ("approved_by", "TEXT"),
                    ("approved_at", "TEXT"),
                    ("approval_reference", "TEXT"),
                    ("approval_plan_hash", "TEXT"),
                    ("before_images_json", "TEXT DEFAULT '[]'"),
                    ("execution_result_json", "TEXT"),
                    ("rollback_status", "TEXT DEFAULT 'NOT_INITIATED'"),
                    ("lease_owner", "TEXT"),
                    ("lease_acquired_at", "TEXT"),
                    ("fencing_token", "INTEGER NOT NULL DEFAULT 0"),
                ]
                for col, col_def in migrations:
                    if col not in existing_cols:
                        conn.execute(f"ALTER TABLE transactions_v3 ADD COLUMN {col} {col_def};")

                # Persistent idempotency cache scoped per (tenant_id, workspace_id, key) and
                # bound to scope_hash so reusing a key for a different action is rejected.
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS execution_idempotency_v3 (
                        tenant_id TEXT NOT NULL,
                        workspace_id TEXT NOT NULL,
                        idempotency_key TEXT NOT NULL,
                        scope_hash TEXT NOT NULL,
                        action_id TEXT,
                        transaction_id TEXT,
                        user_id TEXT NOT NULL,
                        session_id TEXT NOT NULL,
                        result_json TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        PRIMARY KEY (tenant_id, workspace_id, idempotency_key)
                    );
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_tx_tenant_id ON transactions_v3(tenant_id);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_tx_action_id ON transactions_v3(action_id);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_tx_idempotency ON transactions_v3(tenant_id, workspace_id, idempotency_key);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_tx_status ON transactions_v3(status);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_tx_created_at ON transactions_v3(created_at);")
                conn.commit()
            finally:
                if not self._is_memory:
                    conn.close()

    def save(self, transaction: Transaction) -> Transaction:
        with self._lock:
            conn = self._get_tx_connection()
            in_tx = False
            try:
                plan_json = transaction.plan.model_dump_json()
                if len(plan_json.encode("utf-8")) > SAGE_TRANSACTION_MAX_PAYLOAD_SIZE:
                    raise ValueError(f"Transaction plan payload exceeds max limit {SAGE_TRANSACTION_MAX_PAYLOAD_SIZE}")

                now_iso = datetime.now(timezone.utc).isoformat()
                transaction.updated_at = now_iso
                before_images_json = json.dumps(transaction.before_images or [], default=str)

                # Explicit ownership check inside BEGIN IMMEDIATE prevents cross-tenant
                # or cross-workspace overwrites on conflicting transaction_id.
                conn.execute("BEGIN IMMEDIATE")
                in_tx = True
                existing = conn.execute(
                    "SELECT tenant_id, workspace_id FROM transactions_v3 WHERE transaction_id = ?;",
                    (transaction.transaction_id,),
                ).fetchone()
                if existing and (existing[0] != transaction.tenant_id or existing[1] != transaction.workspace_id):
                    conn.execute("ROLLBACK")
                    in_tx = False
                    raise PermissionError("Cross-tenant or cross-workspace transaction overwrite denied.")

                conn.execute("""
                    INSERT INTO transactions_v3 (
                        transaction_id, tenant_id, workspace_id, session_id, plant_id,
                        action_id, action_version, status, transaction_type, data_mode,
                        access_mode, idempotency_key, transaction_plan_hash, plan_json,
                        failure_reason, failure_code, created_at, expires_at, updated_at,
                        requested_by, approved_by, approved_at, approval_reference,
                        approval_plan_hash, before_images_json, execution_result_json, rollback_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(transaction_id) DO UPDATE SET
                        status = excluded.status,
                        plan_json = excluded.plan_json,
                        transaction_plan_hash = excluded.transaction_plan_hash,
                        failure_reason = excluded.failure_reason,
                        failure_code = excluded.failure_code,
                        updated_at = excluded.updated_at,
                        requested_by = excluded.requested_by,
                        approved_by = excluded.approved_by,
                        approved_at = excluded.approved_at,
                        approval_reference = excluded.approval_reference,
                        approval_plan_hash = excluded.approval_plan_hash,
                        before_images_json = excluded.before_images_json,
                        execution_result_json = excluded.execution_result_json,
                        rollback_status = excluded.rollback_status,
                        expires_at = excluded.expires_at;
                """, (
                    transaction.transaction_id,
                    transaction.tenant_id,
                    transaction.workspace_id,
                    transaction.session_id,
                    transaction.plant_id,
                    transaction.action_id,
                    transaction.action_version,
                    transaction.status.value if hasattr(transaction.status, "value") else str(transaction.status),
                    transaction.transaction_type.value if hasattr(transaction.transaction_type, "value") else str(transaction.transaction_type),
                    transaction.data_mode,
                    transaction.access_mode,
                    transaction.idempotency_key,
                    transaction.plan.transaction_plan_hash or transaction.plan.compute_hash(),
                    plan_json,
                    transaction.failure_reason,
                    transaction.failure_code,
                    transaction.created_at,
                    transaction.expires_at,
                    transaction.updated_at,
                    transaction.requested_by,
                    transaction.approved_by,
                    transaction.approved_at,
                    transaction.approval_reference,
                    transaction.approval_plan_hash,
                    before_images_json,
                    transaction.execution_result_json,
                    transaction.rollback_status,
                ))
                conn.execute("COMMIT")
                in_tx = False
                return transaction
            except Exception:
                if in_tx:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                raise
            finally:
                if not self._is_memory:
                    conn.close()

    _SELECT_COLS = """
        transaction_id, tenant_id, workspace_id, session_id, plant_id,
        action_id, action_version, status, transaction_type, data_mode,
        access_mode, idempotency_key, transaction_plan_hash, plan_json,
        failure_reason, failure_code, created_at, expires_at, updated_at,
        requested_by, approved_by, approved_at, approval_reference,
        approval_plan_hash, before_images_json, execution_result_json, rollback_status
    """

    def get_by_id(self, transaction_id: str, tenant_id: str) -> Optional[Transaction]:
        with self._lock:
            conn = self._get_connection()
            try:
                cursor = conn.execute(f"""
                    SELECT {self._SELECT_COLS}
                    FROM transactions_v3
                    WHERE transaction_id = ? AND tenant_id = ?;
                """, (transaction_id, tenant_id))
                row = cursor.fetchone()
                if not row:
                    return None
                return self._row_to_transaction(row)
            finally:
                if not self._is_memory:
                    conn.close()

    def get_by_idempotency_key(self, idempotency_key: str, tenant_id: str, workspace_id: Optional[str] = None) -> Optional[Transaction]:
        if not idempotency_key:
            return None
        with self._lock:
            conn = self._get_connection()
            try:
                if workspace_id:
                    cursor = conn.execute(f"""
                        SELECT {self._SELECT_COLS}
                        FROM transactions_v3
                        WHERE idempotency_key = ? AND tenant_id = ? AND workspace_id = ?;
                    """, (idempotency_key, tenant_id, workspace_id))
                else:
                    cursor = conn.execute(f"""
                        SELECT {self._SELECT_COLS}
                        FROM transactions_v3
                        WHERE idempotency_key = ? AND tenant_id = ?;
                    """, (idempotency_key, tenant_id))
                row = cursor.fetchone()
                if not row:
                    return None
                return self._row_to_transaction(row)
            finally:
                if not self._is_memory:
                    conn.close()

    def list_transactions(
        self,
        tenant_id: str,
        workspace_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 50,
        offset: int = 0
    ) -> List[Transaction]:
        with self._lock:
            conn = self._get_connection()
            try:
                query = f"""
                    SELECT {self._SELECT_COLS}
                    FROM transactions_v3
                    WHERE tenant_id = ?
                """
                params: List[Any] = [tenant_id]

                if workspace_id:
                    query += " AND workspace_id = ?"
                    params.append(workspace_id)
                if status:
                    query += " AND status = ?"
                    params.append(status)

                query += " ORDER BY created_at DESC LIMIT ? OFFSET ?;"
                params.extend([max(1, min(limit, 200)), max(0, offset)])

                cursor = conn.execute(query, params)
                return [self._row_to_transaction(row) for row in cursor.fetchall()]
            finally:
                if not self._is_memory:
                    conn.close()

    def update_status(
        self,
        transaction_id: str,
        tenant_id: str,
        status: TransactionStatus,
        failure_reason: Optional[str] = None,
        failure_code: Optional[str] = None
    ) -> bool:
        with self._lock:
            conn = self._get_connection()
            try:
                now_iso = datetime.now(timezone.utc).isoformat()
                cursor = conn.execute("""
                    UPDATE transactions_v3
                    SET status = ?, failure_reason = ?, failure_code = ?, updated_at = ?
                    WHERE transaction_id = ? AND tenant_id = ?;
                """, (
                    status.value if hasattr(status, "value") else str(status),
                    failure_reason,
                    failure_code,
                    now_iso,
                    transaction_id,
                    tenant_id
                ))
                conn.commit()
                return cursor.rowcount > 0
            finally:
                if not self._is_memory:
                    conn.close()

    def claim_for_execution_atomic(
        self,
        transaction_id: str,
        tenant_id: str,
        workspace_id: str,
        allowed_statuses: List[TransactionStatus],
        worker_id: str,
        now_utc: Optional[datetime] = None,
    ) -> tuple:
        """Atomically validates expiry & state and claims EXECUTING inside BEGIN IMMEDIATE."""
        now_dt = now_utc or datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        allowed_vals = {s.value if hasattr(s, "value") else str(s) for s in allowed_statuses}
        with self._lock:
            conn = self._get_tx_connection()
            in_tx = False
            try:
                conn.execute("BEGIN IMMEDIATE")
                in_tx = True
                row = conn.execute(
                    "SELECT status, expires_at, workspace_id, plan_json, action_id, plant_id, data_mode, fencing_token FROM transactions_v3 WHERE transaction_id = ? AND tenant_id = ?;",
                    (transaction_id, tenant_id),
                ).fetchone()
                if not row:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False, "NOT_FOUND", None, None
                cur_status, exp_raw, row_ws, plan_json_raw, row_action_id, row_plant_id, row_data_mode, cur_tok = row
                if workspace_id and row_ws != workspace_id:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False, "WORKSPACE_MISMATCH", cur_status, None
                if cur_status not in allowed_vals:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False, "INVALID_STATUS", cur_status, None
                # Enforce envelope-vs-plan consistency and check BOTH expiry fields atomically
                # so modifying only the outer column or inner JSON cannot bypass expiry.
                exp_candidates = []
                if exp_raw:
                    exp_candidates.append(exp_raw)
                try:
                    plan_obj = json.loads(plan_json_raw) if plan_json_raw else {}
                except Exception:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False, "INVALID_PLAN_JSON", cur_status, None
                if plan_obj:
                    if (
                        plan_obj.get("tenant_id") != tenant_id
                        or plan_obj.get("workspace_id") != row_ws
                        or plan_obj.get("action_id") != row_action_id
                        or plan_obj.get("plant_id") != row_plant_id
                        or str(plan_obj.get("data_mode", "")).upper() != str(row_data_mode or "").upper()
                        or plan_obj.get("expires_at") != exp_raw
                    ):
                        conn.execute(
                            "UPDATE transactions_v3 SET status = ?, failure_reason = ?, failure_code = ?, updated_at = ? WHERE transaction_id = ? AND tenant_id = ?;",
                            (TransactionStatus.FAILED.value, "Envelope-to-plan field mismatch", "ENVELOPE_PLAN_MISMATCH", now_iso, transaction_id, tenant_id),
                        )
                        conn.execute("COMMIT")
                        in_tx = False
                        return False, "ENVELOPE_PLAN_MISMATCH", TransactionStatus.FAILED.value, None
                    plan_exp = plan_obj.get("expires_at")
                    if plan_exp and plan_exp != exp_raw:
                        exp_candidates.append(plan_exp)
                for cand in exp_candidates:
                    try:
                        exp_dt = datetime.fromisoformat(str(cand).replace("Z", "+00:00"))
                        if exp_dt.tzinfo is None:
                            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                    except (ValueError, TypeError):
                        conn.execute(
                            "UPDATE transactions_v3 SET status = ?, failure_reason = ?, failure_code = ?, updated_at = ? WHERE transaction_id = ? AND tenant_id = ?;",
                            (TransactionStatus.FAILED.value, "Invalid expiration timestamp", "INVALID_EXPIRATION", now_iso, transaction_id, tenant_id),
                        )
                        conn.execute("COMMIT")
                        in_tx = False
                        return False, "INVALID_EXPIRATION", TransactionStatus.FAILED.value, None
                    if now_dt > exp_dt:
                        conn.execute(
                            "UPDATE transactions_v3 SET status = ?, failure_reason = ?, failure_code = ?, updated_at = ? WHERE transaction_id = ? AND tenant_id = ?;",
                            (TransactionStatus.EXPIRED.value, "TTL expired", "TRANSACTION_EXPIRED", now_iso, transaction_id, tenant_id),
                        )
                        conn.execute("COMMIT")
                        in_tx = False
                        return False, "EXPIRED", TransactionStatus.EXPIRED.value, None

                # Increment fencing_token atomically on every claim so any previously paused
                # worker holding an older token cannot commit late writes or outcomes.
                new_tok = int(cur_tok or 0) + 1
                res = conn.execute(
                    """
                    UPDATE transactions_v3
                    SET status = ?, lease_owner = ?, lease_acquired_at = ?, fencing_token = ?, updated_at = ?
                    WHERE transaction_id = ? AND tenant_id = ? AND status = ? AND COALESCE(fencing_token, 0) = ?;
                    """,
                    (TransactionStatus.EXECUTING.value, worker_id, now_iso, new_tok, now_iso, transaction_id, tenant_id, cur_status, int(cur_tok or 0)),
                )
                if res.rowcount != 1:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False, "RACE_CONFLICT", cur_status, None
                conn.execute("COMMIT")
                in_tx = False
                return True, "CLAIMED", TransactionStatus.EXECUTING.value, new_tok
            except Exception:
                if in_tx:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                raise
            finally:
                if not self._is_memory:
                    conn.close()

    def claim_for_rollback_atomic(
        self,
        transaction_id: str,
        tenant_id: str,
        workspace_id: str,
        worker_id: str,
        now_utc: Optional[datetime] = None,
    ) -> tuple:
        now_dt = now_utc or datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        allowed_vals = {
            TransactionStatus.COMMITTED.value,
            TransactionStatus.FAILED.value,
            TransactionStatus.FAILED_OR_UNKNOWN.value,
            TransactionStatus.ROLLBACK_PENDING.value,
            TransactionStatus.PARTIALLY_RECOVERED.value,
        }
        with self._lock:
            conn = self._get_tx_connection()
            in_tx = False
            try:
                conn.execute("BEGIN IMMEDIATE")
                in_tx = True
                row = conn.execute(
                    "SELECT status, workspace_id, fencing_token FROM transactions_v3 WHERE transaction_id = ? AND tenant_id = ?;",
                    (transaction_id, tenant_id),
                ).fetchone()
                if not row:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False, "NOT_FOUND", None, None
                cur_status, row_ws, cur_tok = row
                if workspace_id and row_ws != workspace_id:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False, "WORKSPACE_MISMATCH", cur_status, None
                if cur_status not in allowed_vals:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False, "INVALID_STATUS", cur_status, None
                new_tok = int(cur_tok or 0) + 1
                res = conn.execute(
                    """
                    UPDATE transactions_v3
                    SET status = ?, lease_owner = ?, lease_acquired_at = ?, fencing_token = ?, updated_at = ?
                    WHERE transaction_id = ? AND tenant_id = ? AND status = ? AND COALESCE(fencing_token, 0) = ?;
                    """,
                    (TransactionStatus.ROLLING_BACK.value, worker_id, now_iso, new_tok, now_iso, transaction_id, tenant_id, cur_status, int(cur_tok or 0)),
                )
                if res.rowcount != 1:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False, "RACE_CONFLICT", cur_status, None
                conn.execute("COMMIT")
                in_tx = False
                return True, "CLAIMED", TransactionStatus.ROLLING_BACK.value, new_tok
            except Exception:
                if in_tx:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                raise
            finally:
                if not self._is_memory:
                    conn.close()

    def save_before_images_atomic(
        self,
        transaction_id: str,
        tenant_id: str,
        before_images: List[Dict[str, Any]],
        expected_worker_id: Optional[str] = None,
        expected_fencing_token: Optional[int] = None,
    ) -> bool:
        with self._lock:
            conn = self._get_tx_connection()
            in_tx = False
            try:
                now_iso = datetime.now(timezone.utc).isoformat()
                conn.execute("BEGIN IMMEDIATE")
                in_tx = True
                # Compare-and-swap on lease_owner + fencing_token fences out stale workers
                # when persisting captured before-images for rollback recovery.
                if expected_fencing_token is not None:
                    res = conn.execute(
                        """
                        UPDATE transactions_v3
                        SET before_images_json = ?, updated_at = ?
                        WHERE transaction_id = ? AND tenant_id = ?
                          AND lease_owner = ? AND COALESCE(fencing_token, 0) = ?;
                        """,
                        (
                            json.dumps(before_images or [], default=str),
                            now_iso,
                            transaction_id,
                            tenant_id,
                            expected_worker_id,
                            int(expected_fencing_token),
                        ),
                    )
                else:
                    res = conn.execute(
                        "UPDATE transactions_v3 SET before_images_json = ?, updated_at = ? WHERE transaction_id = ? AND tenant_id = ?;",
                        (json.dumps(before_images or [], default=str), now_iso, transaction_id, tenant_id),
                    )
                conn.execute("COMMIT")
                in_tx = False
                return res.rowcount == 1
            except Exception:
                if in_tx:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                raise
            finally:
                if not self._is_memory:
                    conn.close()

    def record_approval_atomic(
        self,
        transaction_id: str,
        tenant_id: str,
        workspace_id: str,
        approved_by: str,
        approved_at: str,
        approval_reference: str,
        expected_plan_hash: str,
        now_utc: Optional[datetime] = None,
    ) -> Optional[Transaction]:
        now_dt = now_utc or datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        with self._lock:
            conn = self._get_tx_connection()
            in_tx = False
            try:
                conn.execute("BEGIN IMMEDIATE")
                in_tx = True
                row = conn.execute(
                    f"SELECT {self._SELECT_COLS} FROM transactions_v3 WHERE transaction_id = ? AND tenant_id = ?;",
                    (transaction_id, tenant_id),
                ).fetchone()
                if not row:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return None
                tx = self._row_to_transaction(row)
                if workspace_id and tx.workspace_id != workspace_id:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    raise PermissionError("Cross-workspace transaction approval denied.")
                if tx.status not in (TransactionStatus.AWAITING_EXECUTION, TransactionStatus.PLANNED):
                    if tx.status == TransactionStatus.READY and tx.approved_by:
                        conn.execute("ROLLBACK")
                        in_tx = False
                        raise ValueError(f"Transaction '{transaction_id}' is already approved.")
                    if tx.status != TransactionStatus.READY:
                        conn.execute("ROLLBACK")
                        in_tx = False
                        raise ValueError(f"Transaction '{transaction_id}' cannot be approved in status '{tx.status.value}'.")
                # Enforce two-person rule atomically inside BEGIN IMMEDIATE so concurrent
                # requester/approver updates cannot violate separation of duties.
                if tx.plan.requires_approval and tx.requested_by and tx.requested_by == approved_by:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    raise PermissionError("TWO_PERSON_RULE_VIOLATION: Requester cannot approve their own transaction.")
                # Enforce envelope-to-plan consistency
                if (
                    tx.tenant_id != tx.plan.tenant_id
                    or tx.workspace_id != tx.plan.workspace_id
                    or tx.action_id != tx.plan.action_id
                    or tx.plant_id != tx.plan.plant_id
                    or tx.data_mode.upper() != tx.plan.data_mode.upper()
                    or tx.expires_at != tx.plan.expires_at
                ):
                    conn.execute("ROLLBACK")
                    in_tx = False
                    raise ValueError("ENVELOPE_PLAN_MISMATCH: Transaction envelope does not match bound plan.")
                for exp_raw in {tx.expires_at, tx.plan.expires_at}:
                    if not exp_raw:
                        continue
                    try:
                        exp_dt = datetime.fromisoformat(exp_raw.replace("Z", "+00:00"))
                        if exp_dt.tzinfo is None:
                            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                    except (ValueError, TypeError):
                        conn.execute("ROLLBACK")
                        in_tx = False
                        raise ValueError("INVALID_EXPIRATION: Transaction has invalid expiration timestamp.")
                    if now_dt > exp_dt:
                        conn.execute(
                            "UPDATE transactions_v3 SET status = ?, failure_reason = ?, failure_code = ?, updated_at = ? WHERE transaction_id = ? AND tenant_id = ?;",
                            (TransactionStatus.EXPIRED.value, "TTL expired before approval", "TRANSACTION_EXPIRED", now_iso, transaction_id, tenant_id),
                        )
                        conn.execute("COMMIT")
                        in_tx = False
                        raise ValueError("TRANSACTION_EXPIRED: Cannot approve an expired transaction.")
                # Bind approval_plan_hash to the recomputed canonical plan hash so any
                # post-approval tampering of safety-relevant fields is detected at execution.
                actual_hash = tx.plan.compute_hash()
                if tx.plan.transaction_plan_hash and tx.plan.transaction_plan_hash != actual_hash:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    raise ValueError("INTEGRITY_VIOLATION: Transaction plan hash mismatch.")
                if expected_plan_hash and expected_plan_hash != actual_hash:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    raise ValueError("INTEGRITY_VIOLATION: Caller expected_plan_hash does not match persisted plan hash.")

                conn.execute(
                    """
                    UPDATE transactions_v3
                    SET status = ?, approved_by = ?, approved_at = ?, approval_reference = ?,
                        approval_plan_hash = ?, updated_at = ?
                    WHERE transaction_id = ? AND tenant_id = ?;
                    """,
                    (
                        TransactionStatus.READY.value,
                        approved_by,
                        approved_at,
                        approval_reference,
                        actual_hash,
                        now_iso,
                        transaction_id,
                        tenant_id,
                    ),
                )
                updated_row = conn.execute(
                    f"SELECT {self._SELECT_COLS} FROM transactions_v3 WHERE transaction_id = ? AND tenant_id = ?;",
                    (transaction_id, tenant_id),
                ).fetchone()
                conn.execute("COMMIT")
                in_tx = False
                return self._row_to_transaction(updated_row)
            except Exception:
                if in_tx:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                raise
            finally:
                if not self._is_memory:
                    conn.close()

    def update_before_image_step_state_atomic(
        self,
        transaction_id: str,
        tenant_id: str,
        step_index: int,
        rollback_state: str,
        restored_at: Optional[str] = None,
        error: Optional[str] = None,
        expected_worker_id: Optional[str] = None,
        expected_fencing_token: Optional[int] = None,
    ) -> bool:
        with self._lock:
            conn = self._get_tx_connection()
            in_tx = False
            try:
                now_iso = datetime.now(timezone.utc).isoformat()
                conn.execute("BEGIN IMMEDIATE")
                in_tx = True
                row = conn.execute(
                    "SELECT before_images_json, lease_owner, fencing_token FROM transactions_v3 WHERE transaction_id = ? AND tenant_id = ?;",
                    (transaction_id, tenant_id),
                ).fetchone()
                if not row:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False
                raw_imgs, lease_owner, cur_tok = row
                if expected_fencing_token is not None and (
                    lease_owner != expected_worker_id or int(cur_tok or 0) != int(expected_fencing_token)
                ):
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False
                images = json.loads(raw_imgs) if raw_imgs else []
                if not isinstance(images, list) or step_index < 0 or step_index >= len(images):
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False
                images[step_index]["rollback_state"] = rollback_state
                if restored_at is not None:
                    images[step_index]["restored_at"] = restored_at
                if error is not None:
                    images[step_index]["rollback_error"] = error
                if expected_fencing_token is not None:
                    res = conn.execute(
                        """
                        UPDATE transactions_v3 SET before_images_json = ?, updated_at = ?
                        WHERE transaction_id = ? AND tenant_id = ?
                          AND lease_owner = ? AND COALESCE(fencing_token, 0) = ?;
                        """,
                        (json.dumps(images, default=str), now_iso, transaction_id, tenant_id, expected_worker_id, int(expected_fencing_token)),
                    )
                else:
                    res = conn.execute(
                        "UPDATE transactions_v3 SET before_images_json = ?, updated_at = ? WHERE transaction_id = ? AND tenant_id = ?;",
                        (json.dumps(images, default=str), now_iso, transaction_id, tenant_id),
                    )
                if res.rowcount != 1:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False
                conn.execute("COMMIT")
                in_tx = False
                return True
            except Exception:
                if in_tx:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                raise
            finally:
                if not self._is_memory:
                    conn.close()

    def verify_lease_fence_atomic(
        self,
        transaction_id: str,
        tenant_id: str,
        worker_id: str,
        fencing_token: int,
        expected_status: Optional[str] = None,
    ) -> tuple:
        with self._lock:
            conn = self._get_tx_connection()
            in_tx = False
            try:
                conn.execute("BEGIN IMMEDIATE")
                in_tx = True
                row = conn.execute(
                    "SELECT status, lease_owner, fencing_token FROM transactions_v3 WHERE transaction_id = ? AND tenant_id = ?;",
                    (transaction_id, tenant_id),
                ).fetchone()
                conn.execute("COMMIT")
                in_tx = False
                if not row:
                    return False, "NOT_FOUND"
                cur_status, lease_owner, cur_tok = row
                if lease_owner != worker_id or int(cur_tok or 0) != int(fencing_token):
                    return False, "LEASE_FENCED_OUT"
                if expected_status and cur_status != expected_status:
                    return False, "LEASE_FENCED_OUT"
                return True, "OK"
            except Exception:
                if in_tx:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                raise
            finally:
                if not self._is_memory:
                    conn.close()

    def begin_stale_lease_reconciliation_atomic(
        self,
        transaction_id: str,
        tenant_id: str,
        workspace_id: str,
        stale_after_seconds: int,
        reconciler_id: str,
        now_utc: Optional[datetime] = None,
    ) -> tuple:
        now_dt = now_utc or datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        with self._lock:
            conn = self._get_tx_connection()
            in_tx = False
            try:
                conn.execute("BEGIN IMMEDIATE")
                in_tx = True
                row = conn.execute(
                    "SELECT status, workspace_id, lease_acquired_at, updated_at, fencing_token FROM transactions_v3 WHERE transaction_id = ? AND tenant_id = ?;",
                    (transaction_id, tenant_id),
                ).fetchone()
                if not row:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False, "NOT_FOUND", None, None
                cur_status, row_ws, lease_ts, updated_ts, cur_tok = row
                if workspace_id and row_ws != workspace_id:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False, "WORKSPACE_MISMATCH", cur_status, None
                if cur_status not in (TransactionStatus.EXECUTING.value, TransactionStatus.ROLLING_BACK.value):
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False, "NOT_STUCK", cur_status, None
                ref_ts = lease_ts or updated_ts
                if not ref_ts:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False, "INVALID_LEASE_TIMESTAMP", cur_status, None
                try:
                    ref_dt = datetime.fromisoformat(str(ref_ts).replace("Z", "+00:00"))
                    if ref_dt.tzinfo is None:
                        ref_dt = ref_dt.replace(tzinfo=timezone.utc)
                except (ValueError, TypeError):
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False, "INVALID_LEASE_TIMESTAMP", cur_status, None
                age_s = (now_dt - ref_dt).total_seconds()
                if age_s < stale_after_seconds:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False, "LEASE_STILL_ACTIVE", cur_status, None
                # Reconciler claims ownership by bumping fencing_token without changing status,
                # permanently fencing the original stalled worker before inspecting operational DB state.
                new_tok = int(cur_tok or 0) + 1
                res = conn.execute(
                    """
                    UPDATE transactions_v3
                    SET fencing_token = ?, lease_owner = ?, lease_acquired_at = ?, updated_at = ?
                    WHERE transaction_id = ? AND tenant_id = ? AND status = ? AND COALESCE(fencing_token, 0) = ?;
                    """,
                    (new_tok, reconciler_id, now_iso, now_iso, transaction_id, tenant_id, cur_status, int(cur_tok or 0)),
                )
                if res.rowcount != 1:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False, "RACE_CONFLICT", cur_status, None
                conn.execute("COMMIT")
                in_tx = False
                return True, "RECONCILING", cur_status, new_tok
            except Exception:
                if in_tx:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                raise
            finally:
                if not self._is_memory:
                    conn.close()

    def reclaim_stale_lease_atomic(
        self,
        transaction_id: str,
        tenant_id: str,
        workspace_id: str,
        stale_after_seconds: int,
        target_status: TransactionStatus,
        failure_reason: Optional[str] = None,
        failure_code: Optional[str] = None,
        rollback_status: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> tuple:
        now_dt = now_utc or datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        with self._lock:
            conn = self._get_tx_connection()
            in_tx = False
            try:
                conn.execute("BEGIN IMMEDIATE")
                in_tx = True
                row = conn.execute(
                    "SELECT status, workspace_id, lease_acquired_at, updated_at, fencing_token FROM transactions_v3 WHERE transaction_id = ? AND tenant_id = ?;",
                    (transaction_id, tenant_id),
                ).fetchone()
                if not row:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False, "NOT_FOUND", None, None
                cur_status, row_ws, lease_ts, updated_ts, cur_tok = row
                if workspace_id and row_ws != workspace_id:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False, "WORKSPACE_MISMATCH", cur_status, None
                if cur_status not in (TransactionStatus.EXECUTING.value, TransactionStatus.ROLLING_BACK.value):
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False, "NOT_STUCK", cur_status, None
                ref_ts = lease_ts or updated_ts
                if not ref_ts:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False, "INVALID_LEASE_TIMESTAMP", cur_status, None
                try:
                    ref_dt = datetime.fromisoformat(str(ref_ts).replace("Z", "+00:00"))
                    if ref_dt.tzinfo is None:
                        ref_dt = ref_dt.replace(tzinfo=timezone.utc)
                except (ValueError, TypeError):
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False, "INVALID_LEASE_TIMESTAMP", cur_status, None
                age_s = (now_dt - ref_dt).total_seconds()
                if age_s < stale_after_seconds:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False, "LEASE_STILL_ACTIVE", cur_status, None
                # Reclaim transitions a stale lease to a terminal/recovery state while bumping
                # fencing_token and clearing lease_owner so the crashed worker cannot resume.
                new_tok = int(cur_tok or 0) + 1
                res = conn.execute(
                    """
                    UPDATE transactions_v3
                    SET status = ?, failure_reason = ?, failure_code = ?,
                        rollback_status = COALESCE(?, rollback_status),
                        fencing_token = ?, lease_owner = NULL, lease_acquired_at = NULL, updated_at = ?
                    WHERE transaction_id = ? AND tenant_id = ? AND status = ? AND COALESCE(fencing_token, 0) = ?;
                    """,
                    (
                        target_status.value if hasattr(target_status, "value") else str(target_status),
                        failure_reason,
                        failure_code,
                        rollback_status,
                        new_tok,
                        now_iso,
                        transaction_id,
                        tenant_id,
                        cur_status,
                        int(cur_tok or 0),
                    ),
                )
                if res.rowcount != 1:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return False, "RACE_CONFLICT", cur_status, None
                conn.execute("COMMIT")
                in_tx = False
                return True, "RECLAIMED", target_status.value if hasattr(target_status, "value") else str(target_status), new_tok
            except Exception:
                if in_tx:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                raise
            finally:
                if not self._is_memory:
                    conn.close()

    def record_execution_outcome_atomic(
        self,
        transaction_id: str,
        tenant_id: str,
        status: TransactionStatus,
        result_json: Optional[str] = None,
        failure_reason: Optional[str] = None,
        failure_code: Optional[str] = None,
        rollback_status: Optional[str] = None,
        expected_worker_id: Optional[str] = None,
        expected_fencing_token: Optional[int] = None,
    ) -> bool:
        with self._lock:
            conn = self._get_tx_connection()
            in_tx = False
            try:
                now_iso = datetime.now(timezone.utc).isoformat()
                conn.execute("BEGIN IMMEDIATE")
                in_tx = True
                # Persist final execution outcome and release lease atomically; when fenced,
                # rowcount == 0 proves a newer worker superseded this attempt.
                if expected_fencing_token is not None:
                    res = conn.execute(
                        """
                        UPDATE transactions_v3
                        SET status = ?, execution_result_json = COALESCE(?, execution_result_json),
                            failure_reason = ?, failure_code = ?,
                            rollback_status = COALESCE(?, rollback_status),
                            lease_owner = NULL, lease_acquired_at = NULL, updated_at = ?
                        WHERE transaction_id = ? AND tenant_id = ?
                          AND lease_owner = ? AND COALESCE(fencing_token, 0) = ?;
                        """,
                        (
                            status.value if hasattr(status, "value") else str(status),
                            result_json,
                            failure_reason,
                            failure_code,
                            rollback_status,
                            now_iso,
                            transaction_id,
                            tenant_id,
                            expected_worker_id,
                            int(expected_fencing_token),
                        ),
                    )
                else:
                    res = conn.execute(
                        """
                        UPDATE transactions_v3
                        SET status = ?, execution_result_json = COALESCE(?, execution_result_json),
                            failure_reason = ?, failure_code = ?,
                            rollback_status = COALESCE(?, rollback_status),
                            lease_owner = NULL, lease_acquired_at = NULL, updated_at = ?
                        WHERE transaction_id = ? AND tenant_id = ?;
                        """,
                        (
                            status.value if hasattr(status, "value") else str(status),
                            result_json,
                            failure_reason,
                            failure_code,
                            rollback_status,
                            now_iso,
                            transaction_id,
                            tenant_id,
                        ),
                    )
                conn.execute("COMMIT")
                in_tx = False
                return res.rowcount == 1
            except Exception:
                if in_tx:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                raise
            finally:
                if not self._is_memory:
                    conn.close()

    def get_idempotency_record(
        self,
        tenant_id: str,
        workspace_id: str,
        idempotency_key: str,
    ) -> Optional[Dict[str, Any]]:
        if not idempotency_key:
            return None
        with self._lock:
            conn = self._get_connection()
            try:
                row = conn.execute(
                    """
                    SELECT scope_hash, action_id, transaction_id, user_id, session_id, result_json, created_at
                    FROM execution_idempotency_v3
                    WHERE tenant_id = ? AND workspace_id = ? AND idempotency_key = ?;
                    """,
                    (tenant_id, workspace_id, idempotency_key),
                ).fetchone()
                if not row:
                    return None
                return {
                    "scope_hash": row[0],
                    "action_id": row[1],
                    "transaction_id": row[2],
                    "user_id": row[3],
                    "session_id": row[4],
                    "result_json": row[5],
                    "created_at": row[6],
                }
            finally:
                if not self._is_memory:
                    conn.close()

    def save_idempotency_record(
        self,
        tenant_id: str,
        workspace_id: str,
        idempotency_key: str,
        scope_hash: str,
        action_id: Optional[str],
        transaction_id: Optional[str],
        user_id: str,
        session_id: str,
        result_json: str,
    ) -> None:
        if not idempotency_key:
            return
        with self._lock:
            conn = self._get_tx_connection()
            in_tx = False
            try:
                now_iso = datetime.now(timezone.utc).isoformat()
                conn.execute("BEGIN IMMEDIATE")
                in_tx = True
                existing = conn.execute(
                    "SELECT scope_hash FROM execution_idempotency_v3 WHERE tenant_id = ? AND workspace_id = ? AND idempotency_key = ?;",
                    (tenant_id, workspace_id, idempotency_key),
                ).fetchone()
                # Reject idempotency key reuse when the payload/action scope_hash differs.
                if existing:
                    if existing[0] != scope_hash:
                        conn.execute("ROLLBACK")
                        in_tx = False
                        raise ValueError("IDEMPOTENCY_CONFLICT: Key already bound to a different operation scope.")
                    conn.execute("COMMIT")
                    in_tx = False
                    return
                conn.execute(
                    """
                    INSERT INTO execution_idempotency_v3 (
                        tenant_id, workspace_id, idempotency_key, scope_hash,
                        action_id, transaction_id, user_id, session_id, result_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (tenant_id, workspace_id, idempotency_key, scope_hash, action_id, transaction_id, user_id, session_id, result_json, now_iso),
                )
                conn.execute("COMMIT")
                in_tx = False
            except Exception:
                if in_tx:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                raise
            finally:
                if not self._is_memory:
                    conn.close()

    def clear(self) -> None:
        """Clears all records from transactions_v3 and execution_idempotency_v3. Intended for testing."""
        with self._lock:
            conn = self._get_connection()
            try:
                conn.execute("DELETE FROM transactions_v3;")
                conn.execute("DELETE FROM execution_idempotency_v3;")
                conn.commit()
            finally:
                if not self._is_memory:
                    conn.close()

    def _row_to_transaction(self, row: tuple) -> Transaction:
        (
            tx_id, tenant_id, workspace_id, session_id, plant_id,
            action_id, action_version, status, tx_type, data_mode,
            access_mode, idempotency_key, plan_hash, plan_json,
            failure_reason, failure_code, created_at, expires_at, updated_at,
            requested_by, approved_by, approved_at, approval_reference,
            approval_plan_hash, before_images_json, execution_result_json, rollback_status
        ) = row

        plan = TransactionPlan.model_validate_json(plan_json)
        try:
            before_images = json.loads(before_images_json) if before_images_json else []
        except Exception:
            before_images = []

        return Transaction(
            transaction_id=tx_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            session_id=session_id,
            plant_id=plant_id,
            action_id=action_id,
            action_version=action_version,
            status=TransactionStatus(status),
            transaction_type=TransactionType(tx_type) if tx_type in TransactionType.__members__ else TransactionType.DATABASE,
            data_mode=data_mode,
            access_mode=access_mode,
            plan=plan,
            failure_reason=failure_reason,
            failure_code=failure_code,
            idempotency_key=idempotency_key,
            created_at=created_at,
            expires_at=expires_at,
            updated_at=updated_at,
            requested_by=requested_by or "",
            approved_by=approved_by,
            approved_at=approved_at,
            approval_reference=approval_reference,
            approval_plan_hash=approval_plan_hash,
            before_images=before_images if isinstance(before_images, list) else [],
            execution_result_json=execution_result_json,
            rollback_status=rollback_status or "NOT_INITIATED",
            rollback_supported=plan.rollback_plan.capability if plan.rollback_plan else RollbackCapability.UNKNOWN
        )


# Canonical singleton repository instance
transaction_repository = SQLiteTransactionRepository()
