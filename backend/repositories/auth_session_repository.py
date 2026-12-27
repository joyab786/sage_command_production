# backend/repositories/auth_session_repository.py
"""
SageCommand V3 — Persistent JWT & Session Revocation Repository (Phase P1)

Provides a dialect-neutral AuthSessionRepository interface backed by SQLAlchemy 2.0:
- Production (multi-worker / multi-node): PostgreSQL with row locks (FOR UPDATE),
  transactional pg_notify('sage_auth_revoked', ...), advisory-locked cleanup sweeper,
  pool_pre_ping, and strict statement_timeout.
- Development / single-node tests: SQLite with WAL, busy_timeout=15000, foreign_keys=ON,
  and explicit BEGIN IMMEDIATE write transactions.

Security Invariants:
- Process-local memory is NEVER authoritative for revocation state.
- Raw JWTs and raw refresh token secrets are NEVER persisted (only jti and SHA-256 digests).
- All DB/connectivity/timeout errors raise AuthStoreUnavailableError (fail closed).
- Revocation mutations and audit outbox rows commit atomically in ONE transaction.
"""

from abc import ABC, abstractmethod
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import sqlite3
import threading
import uuid
from typing import Any, Dict, Iterator, List, Optional, Tuple

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError as SAIntegrityError, SQLAlchemyError

try:
    from data.schemas.auth_session_contract import (
        AuthAccessReason,
        AuthAuditOutboxRecord,
        AuthMembershipRecord,
        AuthScopeMismatchError,
        AuthSessionRecord,
        AuthStoreUnavailableError,
        AuthUserRecord,
        AuthUserStatus,
        DuplicateJtiError,
        MembershipStatus,
        RefreshTokenReplayError,
        RefreshTokenStatus,
        SessionStatus,
        SessionValidationResult,
        ensure_utc,
        format_utc_iso,
        parse_utc_iso,
        validate_jti,
        validate_sha256_digest,
    )
    from migrations.auth_revocation.runner import (
        apply_auth_migrations,
        get_applied_auth_schema_version,
    )
except ModuleNotFoundError:
    from backend.data.schemas.auth_session_contract import (
        AuthAccessReason,
        AuthAuditOutboxRecord,
        AuthMembershipRecord,
        AuthScopeMismatchError,
        AuthSessionRecord,
        AuthStoreUnavailableError,
        AuthUserRecord,
        AuthUserStatus,
        DuplicateJtiError,
        MembershipStatus,
        RefreshTokenReplayError,
        RefreshTokenStatus,
        SessionStatus,
        SessionValidationResult,
        ensure_utc,
        format_utc_iso,
        parse_utc_iso,
        validate_jti,
        validate_sha256_digest,
    )
    from backend.migrations.auth_revocation.runner import (
        apply_auth_migrations,
        get_applied_auth_schema_version,
    )


# PostgreSQL pub/sub channel and fixed advisory lock ID coordinating multi-worker
# cache invalidation and single-runner cleanup sweeps across replicas.
PG_REVOCATION_NOTIFY_CHANNEL = "sage_auth_revoked"
PG_CLEANUP_ADVISORY_LOCK_ID = 739104216

# Case-insensitive substrings stripped before writing revocation event payloads to auth_audit_outbox.
_SENSITIVE_KEY_MARKERS = ("token", "secret", "password", "authorization", "cookie", "api_key")


def _redact_outbox_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Strips any secret-bearing keys before writing to auth_audit_outbox."""
    cleaned: Dict[str, Any] = {}
    for key, val in (payload or {}).items():
        if any(marker in str(key).lower() for marker in _SENSITIVE_KEY_MARKERS):
            cleaned[key] = "[REDACTED]"
        elif isinstance(val, dict):
            cleaned[key] = _redact_outbox_payload(val)
        else:
            cleaned[key] = val
    return cleaned


def _parse_json_value(value: Any, default: Any) -> Any:
    # Handles both native JSON/JSONB values (PostgreSQL) and serialized strings (SQLite).
    if value is None:
        return default
    if isinstance(value, (list, dict)):
        return value
    if isinstance(value, str):
        return json.loads(value) if value.strip() else default
    return default


def _require_non_empty(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Non-empty {name} is required.")
    return value.strip()


class _SQLiteTxExecutor:
    """Thin adapter exposing execute(sql, params) with :name binding on a raw sqlite3 connection."""

    def __init__(self, cur: sqlite3.Cursor):
        self._cur = cur

    def execute(self, sql: str, params: Optional[Dict[str, Any]] = None) -> sqlite3.Cursor:
        return self._cur.execute(sql, params or {})


class _SATxExecutor:
    """Thin adapter exposing execute(text(sql), params) on a SQLAlchemy Connection."""

    def __init__(self, conn: Any):
        self._conn = conn

    def execute(self, sql: str, params: Optional[Dict[str, Any]] = None) -> Any:
        return self._conn.execute(text(sql), params or {})


class AuthSessionRepository(ABC):
    """Abstract persistent repository for users, memberships, sessions, and revocation state."""

    @abstractmethod
    def ping(self) -> bool:
        pass

    @abstractmethod
    def get_schema_version(self) -> Optional[str]:
        pass

    @abstractmethod
    def upsert_user(
        self,
        user_id: str,
        status: AuthUserStatus = AuthUserStatus.ACTIVE,
        email_hash: Optional[str] = None,
        status_reason: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> AuthUserRecord:
        pass

    @abstractmethod
    def get_user(self, user_id: str) -> Optional[AuthUserRecord]:
        pass

    @abstractmethod
    def suspend_user_atomic(
        self,
        user_id: str,
        actor_user_id: str,
        tenant_id: str,
        workspace_id: str,
        reason: str,
        new_status: AuthUserStatus = AuthUserStatus.SUSPENDED,
        now_utc: Optional[datetime] = None,
    ) -> int:
        pass

    @abstractmethod
    def upsert_membership(
        self,
        membership_id: str,
        user_id: str,
        tenant_id: str,
        workspace_id: str,
        roles: List[str],
        assigned_plants: List[str],
        clearance_level: int = 1,
        status: MembershipStatus = MembershipStatus.ACTIVE,
        now_utc: Optional[datetime] = None,
    ) -> AuthMembershipRecord:
        pass

    @abstractmethod
    def get_membership(self, user_id: str, tenant_id: str, workspace_id: str) -> Optional[AuthMembershipRecord]:
        pass

    @abstractmethod
    def revoke_membership_atomic(
        self,
        membership_id: str,
        actor_user_id: str,
        tenant_id: str,
        workspace_id: str,
        reason: str,
        now_utc: Optional[datetime] = None,
    ) -> int:
        pass

    @abstractmethod
    def create_session(
        self,
        session_id: str,
        user_id: str,
        tenant_id: str,
        workspace_id: str,
        auth_method: str,
        expires_at: datetime,
        idle_expires_at: datetime,
        client_fingerprint: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> AuthSessionRecord:
        pass

    @abstractmethod
    def get_session(self, session_id: str) -> Optional[AuthSessionRecord]:
        pass

    @abstractmethod
    def list_user_sessions(
        self,
        user_id: str,
        tenant_id: str,
        workspace_id: str,
        active_only: bool = True,
    ) -> List[AuthSessionRecord]:
        pass

    @abstractmethod
    def touch_session(
        self,
        session_id: str,
        idle_expires_at: datetime,
        now_utc: Optional[datetime] = None,
    ) -> bool:
        pass

    @abstractmethod
    def register_issued_jti(
        self,
        jti: str,
        session_id: str,
        expires_at: datetime,
        now_utc: Optional[datetime] = None,
    ) -> None:
        pass

    @abstractmethod
    def revoke_token_atomic(
        self,
        jti: str,
        session_id: str,
        user_id: str,
        tenant_id: str,
        workspace_id: str,
        token_exp: datetime,
        retain_until: datetime,
        revoked_by: str,
        reason: str,
        token_sha256: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> None:
        pass

    @abstractmethod
    def revoke_session_atomic(
        self,
        session_id: str,
        actor_user_id: str,
        tenant_id: str,
        workspace_id: str,
        reason: str,
        jti: Optional[str] = None,
        token_exp: Optional[datetime] = None,
        retain_until: Optional[datetime] = None,
        token_sha256: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> bool:
        pass

    @abstractmethod
    def verify_active_access(
        self,
        jti: str,
        session_id: str,
        user_id: str,
        tenant_id: str,
        workspace_id: str,
        token_iat: datetime,
        now_utc: Optional[datetime] = None,
    ) -> SessionValidationResult:
        pass

    @abstractmethod
    def issue_refresh_token(
        self,
        token_id: str,
        family_id: str,
        session_id: str,
        token_sha256: str,
        expires_at: datetime,
        now_utc: Optional[datetime] = None,
    ) -> None:
        pass

    @abstractmethod
    def rotate_refresh_token_atomic(
        self,
        old_token_sha256: str,
        new_token_id: str,
        new_token_sha256: str,
        new_expires_at: datetime,
        tenant_id: str,
        workspace_id: str,
        actor_user_id: str,
        now_utc: Optional[datetime] = None,
    ) -> Tuple[str, str, str]:
        pass

    @abstractmethod
    def list_pending_outbox(self, limit: int = 100) -> List[AuthAuditOutboxRecord]:
        pass

    @abstractmethod
    def mark_outbox_published(self, outbox_ids: List[int], now_utc: Optional[datetime] = None) -> int:
        pass

    @abstractmethod
    def increment_outbox_attempt(self, outbox_id: int) -> None:
        pass

    @abstractmethod
    def cleanup_expired_records(
        self,
        now_utc: Optional[datetime] = None,
        batch_size: int = 1000,
    ) -> Dict[str, int]:
        pass


class SQLAlchemyAuthSessionRepository(AuthSessionRepository):
    """Dual-dialect SQLAlchemy 2.0 repository (PostgreSQL production / SQLite single-node dev/test)."""

    def __init__(self, engine: Engine):
        self._engine = engine
        self._dialect = engine.dialect.name
        if self._dialect not in ("postgresql", "sqlite"):
            raise ValueError(f"Unsupported database dialect: '{self._dialect}'.")
        self._lock = threading.RLock()

    @property
    def dialect(self) -> str:
        return self._dialect

    @property
    def engine(self) -> Engine:
        return self._engine

    def _ts(self, dt: datetime) -> Any:
        utc_dt = ensure_utc(dt)
        return format_utc_iso(utc_dt) if self._dialect == "sqlite" else utc_dt

    def _now(self, now_utc: Optional[datetime]) -> datetime:
        return ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)

    def _json_bind(self, value: Any) -> str:
        return json.dumps(value, sort_keys=True)

    def _json_cast(self, placeholder: str) -> str:
        return f"CAST({placeholder} AS jsonb)" if self._dialect == "postgresql" else placeholder

    def _for_update(self) -> str:
        return " FOR UPDATE" if self._dialect == "postgresql" else ""

    @contextmanager
    def _read_tx(self) -> Iterator[Any]:
        try:
            with self._engine.connect() as conn:
                if self._dialect == "sqlite":
                    conn.execute(text("PRAGMA busy_timeout=15000"))
                    conn.execute(text("PRAGMA foreign_keys=ON"))
                yield _SATxExecutor(conn)
        except (AuthStoreUnavailableError, AuthScopeMismatchError, DuplicateJtiError, RefreshTokenReplayError, ValueError):
            raise
        except (SQLAlchemyError, sqlite3.Error) as exc:
            raise AuthStoreUnavailableError(f"Auth store read failed: {type(exc).__name__}") from exc

    @contextmanager
    def _write_tx(self) -> Iterator[Any]:
        if self._dialect == "sqlite":
            with self._lock:
                raw_conn = None
                prev_iso = None
                try:
                    raw_conn = self._engine.raw_connection()
                    prev_iso = raw_conn.isolation_level
                    raw_conn.isolation_level = None
                    cur = raw_conn.cursor()
                    cur.execute("PRAGMA journal_mode=WAL")
                    cur.execute("PRAGMA busy_timeout=15000")
                    cur.execute("PRAGMA foreign_keys=ON")
                    cur.execute("BEGIN IMMEDIATE")
                    yield _SQLiteTxExecutor(cur)
                    cur.execute("COMMIT")
                except (AuthStoreUnavailableError, AuthScopeMismatchError, DuplicateJtiError, RefreshTokenReplayError, ValueError):
                    if raw_conn is not None:
                        try:
                            raw_conn.execute("ROLLBACK")
                        except Exception:
                            pass
                    raise
                except (SQLAlchemyError, sqlite3.Error) as exc:
                    if raw_conn is not None:
                        try:
                            raw_conn.execute("ROLLBACK")
                        except Exception:
                            pass
                    raise AuthStoreUnavailableError(f"Auth store write failed: {type(exc).__name__}") from exc
                finally:
                    if raw_conn is not None:
                        try:
                            raw_conn.isolation_level = prev_iso
                        except Exception:
                            pass
                        raw_conn.close()
        else:
            try:
                with self._engine.begin() as conn:
                    yield _SATxExecutor(conn)
            except (AuthStoreUnavailableError, AuthScopeMismatchError, DuplicateJtiError, RefreshTokenReplayError, ValueError):
                raise
            except (SQLAlchemyError, sqlite3.Error) as exc:
                raise AuthStoreUnavailableError(f"Auth store write failed: {type(exc).__name__}") from exc

    def _insert_outbox(
        self,
        ex: Any,
        event_type: str,
        tenant_id: str,
        workspace_id: str,
        actor_user_id: str,
        now_dt: datetime,
        target_user_id: Optional[str] = None,
        session_id: Optional[str] = None,
        jti: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        safe_payload = _redact_outbox_payload(payload or {})
        ex.execute(
            f"""
            INSERT INTO auth_audit_outbox (
                event_id, event_type, tenant_id, workspace_id,
                actor_user_id, target_user_id, session_id, jti,
                payload_json, created_at, published_at, attempts
            ) VALUES (
                :event_id, :event_type, :tenant_id, :workspace_id,
                :actor_user_id, :target_user_id, :session_id, :jti,
                {self._json_cast(':payload_json')}, :created_at, NULL, 0
            )
            """,
            {
                "event_id": f"evt_auth_{uuid.uuid4().hex[:16]}",
                "event_type": event_type,
                "tenant_id": tenant_id,
                "workspace_id": workspace_id,
                "actor_user_id": actor_user_id,
                "target_user_id": target_user_id,
                "session_id": session_id,
                "jti": jti,
                "payload_json": self._json_bind(safe_payload),
                "created_at": self._ts(now_dt),
            },
        )

    def _notify_revocation(self, ex: Any, kind: str, entity_id: str, tenant_id: str, workspace_id: str) -> None:
        """PostgreSQL transactional pg_notify — delivered ONLY after COMMIT succeeds."""
        if self._dialect != "postgresql":
            return
        msg = json.dumps(
            {
                "kind": kind,
                "id": entity_id,
                "tenant_id": tenant_id,
                "workspace_id": workspace_id,
            },
            sort_keys=True,
        )
        ex.execute(
            "SELECT pg_notify(:channel, :payload)",
            {"channel": PG_REVOCATION_NOTIFY_CHANNEL, "payload": msg},
        )

    @staticmethod
    def _row_to_user(row: Any) -> AuthUserRecord:
        return AuthUserRecord(
            user_id=row[0],
            email_hash=row[1],
            status=AuthUserStatus(row[2]),
            security_epoch=int(row[3]),
            tokens_valid_after=parse_utc_iso(row[4]),
            created_at=parse_utc_iso(row[5]),
            updated_at=parse_utc_iso(row[6]),
            status_reason=row[7],
        )

    @staticmethod
    def _row_to_membership(row: Any) -> AuthMembershipRecord:
        return AuthMembershipRecord(
            membership_id=row[0],
            user_id=row[1],
            tenant_id=row[2],
            workspace_id=row[3],
            status=MembershipStatus(row[4]),
            roles=_parse_json_value(row[5], []),
            assigned_plants=_parse_json_value(row[6], []),
            clearance_level=int(row[7]),
            membership_version=int(row[8]),
            created_at=parse_utc_iso(row[9]),
            updated_at=parse_utc_iso(row[10]),
        )

    @staticmethod
    def _row_to_session(row: Any) -> AuthSessionRecord:
        return AuthSessionRecord(
            session_id=row[0],
            user_id=row[1],
            tenant_id=row[2],
            workspace_id=row[3],
            status=SessionStatus(row[4]),
            auth_method=row[5],
            issued_at=parse_utc_iso(row[6]),
            last_seen_at=parse_utc_iso(row[7]),
            expires_at=parse_utc_iso(row[8]),
            idle_expires_at=parse_utc_iso(row[9]),
            revoked_at=parse_utc_iso(row[10]),
            revoked_by=row[11],
            revocation_reason=row[12],
            client_fingerprint=row[13],
            user_security_epoch=int(row[14]),
            membership_version=int(row[15]),
        )

    # ------------------------------------------------------------------
    # Health & schema
    # ------------------------------------------------------------------

    def ping(self) -> bool:
        try:
            with self._read_tx() as ex:
                return ex.execute("SELECT 1").scalar() == 1
        except AuthStoreUnavailableError:
            return False

    def get_schema_version(self) -> Optional[str]:
        try:
            return get_applied_auth_schema_version(self._engine)
        except (SQLAlchemyError, sqlite3.Error) as exc:
            raise AuthStoreUnavailableError(f"Failed to read auth schema version: {type(exc).__name__}") from exc

    # ------------------------------------------------------------------
    # Users
    # ------------------------------------------------------------------

    def upsert_user(
        self,
        user_id: str,
        status: AuthUserStatus = AuthUserStatus.ACTIVE,
        email_hash: Optional[str] = None,
        status_reason: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> AuthUserRecord:
        uid = _require_non_empty(user_id, "user_id")
        clean_email_hash = validate_sha256_digest(email_hash, "email_hash")
        now_dt = self._now(now_utc)
        with self._write_tx() as ex:
            ex.execute(
                """
                INSERT INTO auth_users (
                    user_id, email_hash, status, security_epoch,
                    tokens_valid_after, created_at, updated_at, status_reason
                ) VALUES (
                    :user_id, :email_hash, :status, 1,
                    NULL, :created_at, :updated_at, :status_reason
                )
                ON CONFLICT (user_id) DO UPDATE SET
                    email_hash = COALESCE(excluded.email_hash, auth_users.email_hash),
                    status = excluded.status,
                    updated_at = excluded.updated_at,
                    status_reason = excluded.status_reason
                """,
                {
                    "user_id": uid,
                    "email_hash": clean_email_hash,
                    "status": status.value,
                    "created_at": self._ts(now_dt),
                    "updated_at": self._ts(now_dt),
                    "status_reason": status_reason,
                },
            )
            row = ex.execute(
                """
                SELECT user_id, email_hash, status, security_epoch,
                       tokens_valid_after, created_at, updated_at, status_reason
                FROM auth_users WHERE user_id = :user_id
                """,
                {"user_id": uid},
            ).fetchone()
            return self._row_to_user(row)

    def get_user(self, user_id: str) -> Optional[AuthUserRecord]:
        uid = _require_non_empty(user_id, "user_id")
        with self._read_tx() as ex:
            row = ex.execute(
                """
                SELECT user_id, email_hash, status, security_epoch,
                       tokens_valid_after, created_at, updated_at, status_reason
                FROM auth_users WHERE user_id = :user_id
                """,
                {"user_id": uid},
            ).fetchone()
            return self._row_to_user(row) if row else None

    def suspend_user_atomic(
        self,
        user_id: str,
        actor_user_id: str,
        tenant_id: str,
        workspace_id: str,
        reason: str,
        new_status: AuthUserStatus = AuthUserStatus.SUSPENDED,
        now_utc: Optional[datetime] = None,
    ) -> int:
        if new_status not in (AuthUserStatus.SUSPENDED, AuthUserStatus.REVOKED):
            raise ValueError("suspend_user_atomic status must be SUSPENDED or REVOKED.")
        uid = _require_non_empty(user_id, "user_id")
        actor = _require_non_empty(actor_user_id, "actor_user_id")
        tenant = _require_non_empty(tenant_id, "tenant_id")
        ws = _require_non_empty(workspace_id, "workspace_id")
        clean_reason = _require_non_empty(reason, "reason")
        now_dt = self._now(now_utc)

        with self._write_tx() as ex:
            # Verify target user has membership in actor's tenant (prevent cross-tenant suspension)
            mem_row = ex.execute(
                f"SELECT membership_id FROM auth_memberships WHERE user_id = :uid AND tenant_id = :tenant{self._for_update()}",
                {"uid": uid, "tenant": tenant},
            ).fetchone()
            if not mem_row:
                raise AuthScopeMismatchError(
                    f"User '{uid}' is not accessible in tenant '{tenant}'."
                )

            cur_user = ex.execute(
                """
                UPDATE auth_users
                SET status = :status,
                    security_epoch = security_epoch + 1,
                    tokens_valid_after = :now,
                    updated_at = :now,
                    status_reason = :reason
                WHERE user_id = :uid
                """,
                {"status": new_status.value, "now": self._ts(now_dt), "reason": clean_reason, "uid": uid},
            )
            if cur_user.rowcount != 1:
                raise AuthScopeMismatchError(f"User '{uid}' not found.")

            cur_sess = ex.execute(
                """
                UPDATE auth_sessions
                SET status = 'REVOKED',
                    revoked_at = :now,
                    revoked_by = :actor,
                    revocation_reason = :reason
                WHERE user_id = :uid AND status = 'ACTIVE'
                """,
                {"now": self._ts(now_dt), "actor": actor, "reason": clean_reason, "uid": uid},
            )
            revoked_sessions = int(cur_sess.rowcount or 0)

            ex.execute(
                """
                UPDATE auth_refresh_tokens
                SET status = 'REVOKED'
                WHERE status IN ('ACTIVE', 'ROTATED')
                  AND session_id IN (SELECT session_id FROM auth_sessions WHERE user_id = :uid)
                """,
                {"uid": uid},
            )

            self._insert_outbox(
                ex,
                event_type="USER_SUSPENDED" if new_status == AuthUserStatus.SUSPENDED else "USER_REVOKED",
                tenant_id=tenant,
                workspace_id=ws,
                actor_user_id=actor,
                target_user_id=uid,
                now_dt=now_dt,
                payload={"reason": clean_reason, "revoked_sessions": revoked_sessions, "new_status": new_status.value},
            )
            self._notify_revocation(ex, "user", uid, tenant, ws)
            return revoked_sessions

    # ------------------------------------------------------------------
    # Memberships
    # ------------------------------------------------------------------

    def upsert_membership(
        self,
        membership_id: str,
        user_id: str,
        tenant_id: str,
        workspace_id: str,
        roles: List[str],
        assigned_plants: List[str],
        clearance_level: int = 1,
        status: MembershipStatus = MembershipStatus.ACTIVE,
        now_utc: Optional[datetime] = None,
    ) -> AuthMembershipRecord:
        mid = _require_non_empty(membership_id, "membership_id")
        uid = _require_non_empty(user_id, "user_id")
        tenant = _require_non_empty(tenant_id, "tenant_id")
        ws = _require_non_empty(workspace_id, "workspace_id")
        if clearance_level < 1 or clearance_level > 5:
            raise ValueError("clearance_level must be between 1 and 5.")
        norm_roles = sorted({r.strip().upper() for r in (roles or []) if isinstance(r, str) and r.strip()})
        norm_plants = sorted({p.strip() for p in (assigned_plants or []) if isinstance(p, str) and p.strip()})
        now_dt = self._now(now_utc)

        with self._write_tx() as ex:
            ex.execute(
                f"""
                INSERT INTO auth_memberships (
                    membership_id, user_id, tenant_id, workspace_id, status,
                    roles_json, assigned_plants_json, clearance_level,
                    membership_version, created_at, updated_at
                ) VALUES (
                    :mid, :uid, :tenant, :ws, :status,
                    {self._json_cast(':roles_json')}, {self._json_cast(':plants_json')}, :clearance,
                    1, :now, :now
                )
                ON CONFLICT (user_id, tenant_id, workspace_id) DO UPDATE SET
                    status = excluded.status,
                    roles_json = excluded.roles_json,
                    assigned_plants_json = excluded.assigned_plants_json,
                    clearance_level = excluded.clearance_level,
                    membership_version = auth_memberships.membership_version + 1,
                    updated_at = excluded.updated_at
                """,
                {
                    "mid": mid,
                    "uid": uid,
                    "tenant": tenant,
                    "ws": ws,
                    "status": status.value,
                    "roles_json": self._json_bind(norm_roles),
                    "plants_json": self._json_bind(norm_plants),
                    "clearance": int(clearance_level),
                    "now": self._ts(now_dt),
                },
            )
            row = ex.execute(
                """
                SELECT membership_id, user_id, tenant_id, workspace_id, status,
                       roles_json, assigned_plants_json, clearance_level,
                       membership_version, created_at, updated_at
                FROM auth_memberships
                WHERE user_id = :uid AND tenant_id = :tenant AND workspace_id = :ws
                """,
                {"uid": uid, "tenant": tenant, "ws": ws},
            ).fetchone()
            return self._row_to_membership(row)

    def get_membership(self, user_id: str, tenant_id: str, workspace_id: str) -> Optional[AuthMembershipRecord]:
        uid = _require_non_empty(user_id, "user_id")
        tenant = _require_non_empty(tenant_id, "tenant_id")
        ws = _require_non_empty(workspace_id, "workspace_id")
        with self._read_tx() as ex:
            row = ex.execute(
                """
                SELECT membership_id, user_id, tenant_id, workspace_id, status,
                       roles_json, assigned_plants_json, clearance_level,
                       membership_version, created_at, updated_at
                FROM auth_memberships
                WHERE user_id = :uid AND tenant_id = :tenant AND workspace_id = :ws
                """,
                {"uid": uid, "tenant": tenant, "ws": ws},
            ).fetchone()
            return self._row_to_membership(row) if row else None

    def revoke_membership_atomic(
        self,
        membership_id: str,
        actor_user_id: str,
        tenant_id: str,
        workspace_id: str,
        reason: str,
        now_utc: Optional[datetime] = None,
    ) -> int:
        mid = _require_non_empty(membership_id, "membership_id")
        actor = _require_non_empty(actor_user_id, "actor_user_id")
        tenant = _require_non_empty(tenant_id, "tenant_id")
        ws = _require_non_empty(workspace_id, "workspace_id")
        clean_reason = _require_non_empty(reason, "reason")
        now_dt = self._now(now_utc)

        with self._write_tx() as ex:
            row = ex.execute(
                f"""
                SELECT user_id, tenant_id, workspace_id, status
                FROM auth_memberships
                WHERE membership_id = :mid{self._for_update()}
                """,
                {"mid": mid},
            ).fetchone()
            if not row or row[1] != tenant or row[2] != ws:
                raise AuthScopeMismatchError(
                    f"Membership '{mid}' is not accessible in scope '{tenant}/{ws}'."
                )
            target_uid = row[0]

            ex.execute(
                """
                UPDATE auth_memberships
                SET status = 'REVOKED',
                    membership_version = membership_version + 1,
                    updated_at = :now
                WHERE membership_id = :mid AND tenant_id = :tenant AND workspace_id = :ws
                """,
                {"mid": mid, "tenant": tenant, "ws": ws, "now": self._ts(now_dt)},
            )
            cur_sess = ex.execute(
                """
                UPDATE auth_sessions
                SET status = 'REVOKED',
                    revoked_at = :now,
                    revoked_by = :actor,
                    revocation_reason = :reason
                WHERE user_id = :uid AND tenant_id = :tenant AND workspace_id = :ws AND status = 'ACTIVE'
                """,
                {"now": self._ts(now_dt), "actor": actor, "reason": clean_reason, "uid": target_uid, "tenant": tenant, "ws": ws},
            )
            revoked_sessions = int(cur_sess.rowcount or 0)

            self._insert_outbox(
                ex,
                event_type="USER_MEMBERSHIP_REVOKED",
                tenant_id=tenant,
                workspace_id=ws,
                actor_user_id=actor,
                target_user_id=target_uid,
                now_dt=now_dt,
                payload={"membership_id": mid, "reason": clean_reason, "revoked_sessions": revoked_sessions},
            )
            self._notify_revocation(ex, "membership", f"{target_uid}:{tenant}:{ws}", tenant, ws)
            return revoked_sessions

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------

    def create_session(
        self,
        session_id: str,
        user_id: str,
        tenant_id: str,
        workspace_id: str,
        auth_method: str,
        expires_at: datetime,
        idle_expires_at: datetime,
        client_fingerprint: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> AuthSessionRecord:
        sid = _require_non_empty(session_id, "session_id")
        uid = _require_non_empty(user_id, "user_id")
        tenant = _require_non_empty(tenant_id, "tenant_id")
        ws = _require_non_empty(workspace_id, "workspace_id")
        method = _require_non_empty(auth_method, "auth_method")
        clean_fp = validate_sha256_digest(client_fingerprint, "client_fingerprint")
        now_dt = self._now(now_utc)
        exp_dt = ensure_utc(expires_at)
        idle_dt = ensure_utc(idle_expires_at)
        if exp_dt <= now_dt or idle_dt <= now_dt:
            raise ValueError("Session expiration timestamps must be in the future.")

        with self._write_tx() as ex:
            u_row = ex.execute(
                f"SELECT status, security_epoch FROM auth_users WHERE user_id = :uid{self._for_update()}",
                {"uid": uid},
            ).fetchone()
            if not u_row or u_row[0] != AuthUserStatus.ACTIVE.value:
                raise AuthScopeMismatchError(f"User '{uid}' is not ACTIVE and cannot start a session.")
            m_row = ex.execute(
                f"""
                SELECT status, membership_version FROM auth_memberships
                WHERE user_id = :uid AND tenant_id = :tenant AND workspace_id = :ws{self._for_update()}
                """,
                {"uid": uid, "tenant": tenant, "ws": ws},
            ).fetchone()
            if not m_row or m_row[0] != MembershipStatus.ACTIVE.value:
                raise AuthScopeMismatchError(
                    f"User '{uid}' lacks ACTIVE membership in '{tenant}/{ws}'."
                )

            ex.execute(
                """
                INSERT INTO auth_sessions (
                    session_id, user_id, tenant_id, workspace_id, status, auth_method,
                    issued_at, last_seen_at, expires_at, idle_expires_at,
                    revoked_at, revoked_by, revocation_reason, client_fingerprint,
                    user_security_epoch, membership_version
                ) VALUES (
                    :sid, :uid, :tenant, :ws, 'ACTIVE', :method,
                    :now, :now, :exp, :idle_exp,
                    NULL, NULL, NULL, :fp,
                    :epoch, :mem_ver
                )
                """,
                {
                    "sid": sid,
                    "uid": uid,
                    "tenant": tenant,
                    "ws": ws,
                    "method": method,
                    "now": self._ts(now_dt),
                    "exp": self._ts(exp_dt),
                    "idle_exp": self._ts(idle_dt),
                    "fp": clean_fp,
                    "epoch": int(u_row[1]),
                    "mem_ver": int(m_row[1]),
                },
            )
            self._insert_outbox(
                ex,
                event_type="SESSION_CREATED",
                tenant_id=tenant,
                workspace_id=ws,
                actor_user_id=uid,
                target_user_id=uid,
                session_id=sid,
                now_dt=now_dt,
                payload={"auth_method": method, "expires_at": format_utc_iso(exp_dt)},
            )
            row = ex.execute(
                """
                SELECT session_id, user_id, tenant_id, workspace_id, status, auth_method,
                       issued_at, last_seen_at, expires_at, idle_expires_at,
                       revoked_at, revoked_by, revocation_reason, client_fingerprint,
                       user_security_epoch, membership_version
                FROM auth_sessions WHERE session_id = :sid
                """,
                {"sid": sid},
            ).fetchone()
            return self._row_to_session(row)

    def get_session(self, session_id: str) -> Optional[AuthSessionRecord]:
        sid = _require_non_empty(session_id, "session_id")
        with self._read_tx() as ex:
            row = ex.execute(
                """
                SELECT session_id, user_id, tenant_id, workspace_id, status, auth_method,
                       issued_at, last_seen_at, expires_at, idle_expires_at,
                       revoked_at, revoked_by, revocation_reason, client_fingerprint,
                       user_security_epoch, membership_version
                FROM auth_sessions WHERE session_id = :sid
                """,
                {"sid": sid},
            ).fetchone()
            return self._row_to_session(row) if row else None

    def list_user_sessions(
        self,
        user_id: str,
        tenant_id: str,
        workspace_id: str,
        active_only: bool = True,
    ) -> List[AuthSessionRecord]:
        uid = _require_non_empty(user_id, "user_id")
        tenant = _require_non_empty(tenant_id, "tenant_id")
        ws = _require_non_empty(workspace_id, "workspace_id")
        status_clause = " AND status = 'ACTIVE'" if active_only else ""
        with self._read_tx() as ex:
            rows = ex.execute(
                f"""
                SELECT session_id, user_id, tenant_id, workspace_id, status, auth_method,
                       issued_at, last_seen_at, expires_at, idle_expires_at,
                       revoked_at, revoked_by, revocation_reason, client_fingerprint,
                       user_security_epoch, membership_version
                FROM auth_sessions
                WHERE user_id = :uid AND tenant_id = :tenant AND workspace_id = :ws{status_clause}
                ORDER BY issued_at DESC
                """,
                {"uid": uid, "tenant": tenant, "ws": ws},
            ).fetchall()
            return [self._row_to_session(r) for r in rows]

    def touch_session(
        self,
        session_id: str,
        idle_expires_at: datetime,
        now_utc: Optional[datetime] = None,
    ) -> bool:
        sid = _require_non_empty(session_id, "session_id")
        now_dt = self._now(now_utc)
        idle_dt = ensure_utc(idle_expires_at)
        with self._write_tx() as ex:
            cur = ex.execute(
                """
                UPDATE auth_sessions
                SET last_seen_at = :now,
                    idle_expires_at = CASE WHEN :idle_exp < expires_at THEN :idle_exp ELSE expires_at END
                WHERE session_id = :sid AND status = 'ACTIVE' AND expires_at > :now
                """,
                {"sid": sid, "now": self._ts(now_dt), "idle_exp": self._ts(idle_dt)},
            )
            return int(cur.rowcount or 0) == 1

    # ------------------------------------------------------------------
    # Issued & Revoked JTIs (NO raw JWTs)
    # ------------------------------------------------------------------

    def register_issued_jti(
        self,
        jti: str,
        session_id: str,
        expires_at: datetime,
        now_utc: Optional[datetime] = None,
    ) -> None:
        clean_jti = validate_jti(jti)
        sid = _require_non_empty(session_id, "session_id")
        now_dt = self._now(now_utc)
        exp_dt = ensure_utc(expires_at)
        try:
            with self._write_tx() as ex:
                ex.execute(
                    """
                    INSERT INTO auth_issued_jti (jti, session_id, issued_at, expires_at)
                    VALUES (:jti, :sid, :issued_at, :expires_at)
                    """,
                    {
                        "jti": clean_jti,
                        "sid": sid,
                        "issued_at": self._ts(now_dt),
                        "expires_at": self._ts(exp_dt),
                    },
                )
        except AuthStoreUnavailableError as exc:
            cause = exc.__cause__
            if isinstance(cause, (SAIntegrityError, sqlite3.IntegrityError)):
                err_s = str(cause).lower()
                if "unique" in err_s or "primary key" in err_s or "duplicate key" in err_s:
                    raise DuplicateJtiError(f"Duplicate jti '{clean_jti}' rejected.") from cause
            raise

    def revoke_token_atomic(
        self,
        jti: str,
        session_id: str,
        user_id: str,
        tenant_id: str,
        workspace_id: str,
        token_exp: datetime,
        retain_until: datetime,
        revoked_by: str,
        reason: str,
        token_sha256: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> None:
        clean_jti = validate_jti(jti)
        sid = _require_non_empty(session_id, "session_id")
        uid = _require_non_empty(user_id, "user_id")
        tenant = _require_non_empty(tenant_id, "tenant_id")
        ws = _require_non_empty(workspace_id, "workspace_id")
        actor = _require_non_empty(revoked_by, "revoked_by")
        clean_reason = _require_non_empty(reason, "reason")
        clean_sha = validate_sha256_digest(token_sha256, "token_sha256")
        now_dt = self._now(now_utc)
        exp_dt = ensure_utc(token_exp)
        ret_dt = ensure_utc(retain_until)
        if ret_dt < exp_dt:
            raise ValueError("retain_until must be greater than or equal to token_exp.")

        with self._write_tx() as ex:
            existing = ex.execute(
                f"SELECT tenant_id, workspace_id, user_id, session_id FROM auth_revoked_tokens WHERE jti = :jti{self._for_update()}",
                {"jti": clean_jti},
            ).fetchone()
            if existing:
                if existing[0] != tenant or existing[1] != ws or existing[2] != uid:
                    raise AuthScopeMismatchError(
                        f"jti '{clean_jti}' collision across tenant/workspace/user boundary."
                    )
                return  # Idempotent duplicate revoke by same owner

            ex.execute(
                """
                INSERT INTO auth_revoked_tokens (
                    jti, session_id, user_id, tenant_id, workspace_id,
                    token_exp, retain_until, revoked_at, revoked_by, reason, token_sha256
                ) VALUES (
                    :jti, :sid, :uid, :tenant, :ws,
                    :exp, :retain_until, :now, :actor, :reason, :sha
                )
                """,
                {
                    "jti": clean_jti,
                    "sid": sid,
                    "uid": uid,
                    "tenant": tenant,
                    "ws": ws,
                    "exp": self._ts(exp_dt),
                    "retain_until": self._ts(ret_dt),
                    "now": self._ts(now_dt),
                    "actor": actor,
                    "reason": clean_reason,
                    "sha": clean_sha,
                },
            )
            self._insert_outbox(
                ex,
                event_type="TOKEN_REVOKED",
                tenant_id=tenant,
                workspace_id=ws,
                actor_user_id=actor,
                target_user_id=uid,
                session_id=sid,
                jti=clean_jti,
                now_dt=now_dt,
                payload={"reason": clean_reason, "retain_until": format_utc_iso(ret_dt)},
            )
            self._notify_revocation(ex, "jti", clean_jti, tenant, ws)

    def revoke_session_atomic(
        self,
        session_id: str,
        actor_user_id: str,
        tenant_id: str,
        workspace_id: str,
        reason: str,
        jti: Optional[str] = None,
        token_exp: Optional[datetime] = None,
        retain_until: Optional[datetime] = None,
        token_sha256: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> bool:
        sid = _require_non_empty(session_id, "session_id")
        actor = _require_non_empty(actor_user_id, "actor_user_id")
        tenant = _require_non_empty(tenant_id, "tenant_id")
        ws = _require_non_empty(workspace_id, "workspace_id")
        clean_reason = _require_non_empty(reason, "reason")
        clean_jti = validate_jti(jti) if jti is not None else None
        clean_sha = validate_sha256_digest(token_sha256, "token_sha256")
        now_dt = self._now(now_utc)

        if clean_jti is not None and (token_exp is None or retain_until is None):
            raise ValueError("token_exp and retain_until are required when revoking a jti.")

        with self._write_tx() as ex:
            row = ex.execute(
                f"""
                SELECT user_id, tenant_id, workspace_id, status
                FROM auth_sessions WHERE session_id = :sid{self._for_update()}
                """,
                {"sid": sid},
            ).fetchone()
            if not row:
                return False
            if row[1] != tenant or row[2] != ws:
                raise AuthScopeMismatchError(
                    f"Session '{sid}' is not accessible in scope '{tenant}/{ws}'."
                )
            target_uid = row[0]

            changed = False
            if row[3] != SessionStatus.REVOKED.value:
                ex.execute(
                    """
                    UPDATE auth_sessions
                    SET status = 'REVOKED',
                        revoked_at = :now,
                        revoked_by = :actor,
                        revocation_reason = :reason
                    WHERE session_id = :sid AND tenant_id = :tenant AND workspace_id = :ws
                    """,
                    {"sid": sid, "tenant": tenant, "ws": ws, "now": self._ts(now_dt), "actor": actor, "reason": clean_reason},
                )
                changed = True

            ex.execute(
                """
                UPDATE auth_refresh_tokens
                SET status = 'REVOKED'
                WHERE session_id = :sid AND status IN ('ACTIVE', 'ROTATED')
                """,
                {"sid": sid},
            )

            if clean_jti is not None:
                exp_dt = ensure_utc(token_exp)
                ret_dt = ensure_utc(retain_until)
                if ret_dt < exp_dt:
                    raise ValueError("retain_until must be greater than or equal to token_exp.")
                existing_jti = ex.execute(
                    f"SELECT tenant_id, workspace_id, user_id FROM auth_revoked_tokens WHERE jti = :jti{self._for_update()}",
                    {"jti": clean_jti},
                ).fetchone()
                if existing_jti:
                    if existing_jti[0] != tenant or existing_jti[1] != ws or existing_jti[2] != target_uid:
                        raise AuthScopeMismatchError(
                            f"jti '{clean_jti}' collision across tenant/workspace/user boundary."
                        )
                else:
                    ex.execute(
                        """
                        INSERT INTO auth_revoked_tokens (
                            jti, session_id, user_id, tenant_id, workspace_id,
                            token_exp, retain_until, revoked_at, revoked_by, reason, token_sha256
                        ) VALUES (
                            :jti, :sid, :uid, :tenant, :ws,
                            :exp, :retain_until, :now, :actor, :reason, :sha
                        )
                        """,
                        {
                            "jti": clean_jti,
                            "sid": sid,
                            "uid": target_uid,
                            "tenant": tenant,
                            "ws": ws,
                            "exp": self._ts(exp_dt),
                            "retain_until": self._ts(ret_dt),
                            "now": self._ts(now_dt),
                            "actor": actor,
                            "reason": clean_reason,
                            "sha": clean_sha,
                        },
                    )
                    changed = True

            if changed:
                self._insert_outbox(
                    ex,
                    event_type="SESSION_REVOKED",
                    tenant_id=tenant,
                    workspace_id=ws,
                    actor_user_id=actor,
                    target_user_id=target_uid,
                    session_id=sid,
                    jti=clean_jti,
                    now_dt=now_dt,
                    payload={"reason": clean_reason},
                )
                self._notify_revocation(ex, "session", sid, tenant, ws)
            return changed

    # ------------------------------------------------------------------
    # Authoritative hot-path verification (single indexed query)
    # ------------------------------------------------------------------

    def verify_active_access(
        self,
        jti: str,
        session_id: str,
        user_id: str,
        tenant_id: str,
        workspace_id: str,
        token_iat: datetime,
        now_utc: Optional[datetime] = None,
    ) -> SessionValidationResult:
        try:
            clean_jti = validate_jti(jti)
        except ValueError:
            return SessionValidationResult(allowed=False, reason=AuthAccessReason.INVALID_JTI)

        sid = (session_id or "").strip() if isinstance(session_id, str) else ""
        uid = (user_id or "").strip() if isinstance(user_id, str) else ""
        tenant = (tenant_id or "").strip() if isinstance(tenant_id, str) else ""
        ws = (workspace_id or "").strip() if isinstance(workspace_id, str) else ""
        if not sid or not uid or not tenant or not ws:
            return SessionValidationResult(allowed=False, reason=AuthAccessReason.SESSION_SCOPE_MISMATCH)

        now_dt = self._now(now_utc)
        iat_dt = ensure_utc(token_iat)

        with self._read_tx() as ex:
            rev_row = ex.execute(
                "SELECT jti FROM auth_revoked_tokens WHERE jti = :jti",
                {"jti": clean_jti},
            ).fetchone()
            if rev_row is not None:
                return SessionValidationResult(allowed=False, reason=AuthAccessReason.TOKEN_REVOKED)

            row = ex.execute(
                """
                SELECT
                    s.session_id, s.user_id, s.tenant_id, s.workspace_id,
                    s.status, s.expires_at, s.idle_expires_at, s.user_security_epoch,
                    u.status, u.security_epoch, u.tokens_valid_after,
                    m.status, m.roles_json, m.assigned_plants_json,
                    m.clearance_level, m.membership_version
                FROM auth_sessions s
                LEFT JOIN auth_users u ON u.user_id = s.user_id
                LEFT JOIN auth_memberships m
                    ON m.user_id = s.user_id
                   AND m.tenant_id = s.tenant_id
                   AND m.workspace_id = s.workspace_id
                WHERE s.session_id = :sid
                """,
                {"sid": sid},
            ).fetchone()

        if row is None:
            return SessionValidationResult(allowed=False, reason=AuthAccessReason.SESSION_NOT_FOUND)

        if row[1] != uid or row[2] != tenant or row[3] != ws:
            return SessionValidationResult(allowed=False, reason=AuthAccessReason.SESSION_SCOPE_MISMATCH)

        sess_status = row[4]
        if sess_status == SessionStatus.EXPIRED.value:
            return SessionValidationResult(allowed=False, reason=AuthAccessReason.SESSION_EXPIRED)
        if sess_status != SessionStatus.ACTIVE.value:
            return SessionValidationResult(allowed=False, reason=AuthAccessReason.SESSION_REVOKED)

        sess_exp = parse_utc_iso(row[5])
        sess_idle_exp = parse_utc_iso(row[6])
        if sess_exp is None or sess_exp <= now_dt:
            return SessionValidationResult(allowed=False, reason=AuthAccessReason.SESSION_EXPIRED)
        if sess_idle_exp is None or sess_idle_exp <= now_dt:
            return SessionValidationResult(allowed=False, reason=AuthAccessReason.SESSION_IDLE_EXPIRED)

        sess_epoch = int(row[7])
        user_status = row[8]
        if user_status is None:
            return SessionValidationResult(allowed=False, reason=AuthAccessReason.USER_NOT_FOUND)
        user_epoch = int(row[9])
        if user_status != AuthUserStatus.ACTIVE.value or user_epoch != sess_epoch:
            return SessionValidationResult(allowed=False, reason=AuthAccessReason.USER_NOT_ACTIVE)

        valid_after = parse_utc_iso(row[10])
        if valid_after is not None and iat_dt < valid_after:
            return SessionValidationResult(allowed=False, reason=AuthAccessReason.TOKEN_BEFORE_VALID_AFTER)

        mem_status = row[11]
        if mem_status is None:
            return SessionValidationResult(allowed=False, reason=AuthAccessReason.MEMBERSHIP_NOT_FOUND)
        if mem_status != MembershipStatus.ACTIVE.value:
            return SessionValidationResult(allowed=False, reason=AuthAccessReason.MEMBERSHIP_NOT_ACTIVE)

        return SessionValidationResult(
            allowed=True,
            reason=AuthAccessReason.ACTIVE,
            user_id=uid,
            tenant_id=tenant,
            workspace_id=ws,
            session_id=sid,
            roles=_parse_json_value(row[12], []),
            assigned_plants=_parse_json_value(row[13], []),
            clearance_level=int(row[14]),
            user_security_epoch=user_epoch,
            membership_version=int(row[15]),
        )

    # ------------------------------------------------------------------
    # Refresh token rotation & replay detection
    # ------------------------------------------------------------------

    def issue_refresh_token(
        self,
        token_id: str,
        family_id: str,
        session_id: str,
        token_sha256: str,
        expires_at: datetime,
        now_utc: Optional[datetime] = None,
    ) -> None:
        tid = validate_jti(token_id)
        fam = _require_non_empty(family_id, "family_id")
        sid = _require_non_empty(session_id, "session_id")
        clean_sha = validate_sha256_digest(token_sha256, "token_sha256")
        if clean_sha is None:
            raise ValueError("token_sha256 is required.")
        now_dt = self._now(now_utc)
        exp_dt = ensure_utc(expires_at)

        with self._write_tx() as ex:
            ex.execute(
                """
                INSERT INTO auth_refresh_tokens (
                    token_id, family_id, session_id, token_sha256,
                    status, expires_at, rotated_at, replaced_by_id, created_at
                ) VALUES (
                    :tid, :fam, :sid, :sha,
                    'ACTIVE', :exp, NULL, NULL, :now
                )
                """,
                {"tid": tid, "fam": fam, "sid": sid, "sha": clean_sha, "exp": self._ts(exp_dt), "now": self._ts(now_dt)},
            )

    def rotate_refresh_token_atomic(
        self,
        old_token_sha256: str,
        new_token_id: str,
        new_token_sha256: str,
        new_expires_at: datetime,
        tenant_id: str,
        workspace_id: str,
        actor_user_id: str,
        now_utc: Optional[datetime] = None,
    ) -> Tuple[str, str, str]:
        old_sha = validate_sha256_digest(old_token_sha256, "old_token_sha256")
        new_sha = validate_sha256_digest(new_token_sha256, "new_token_sha256")
        if old_sha is None or new_sha is None:
            raise ValueError("Both old_token_sha256 and new_token_sha256 are required.")
        new_tid = validate_jti(new_token_id)
        tenant = _require_non_empty(tenant_id, "tenant_id")
        ws = _require_non_empty(workspace_id, "workspace_id")
        actor = _require_non_empty(actor_user_id, "actor_user_id")
        now_dt = self._now(now_utc)
        new_exp = ensure_utc(new_expires_at)

        replay_detected = False
        replay_info: Optional[Tuple[str, str, str]] = None

        with self._write_tx() as ex:
            row = ex.execute(
                f"""
                SELECT
                    r.token_id, r.family_id, r.session_id, r.status, r.expires_at,
                    s.user_id, s.tenant_id, s.workspace_id, s.status, s.expires_at
                FROM auth_refresh_tokens r
                INNER JOIN auth_sessions s ON s.session_id = r.session_id
                WHERE r.token_sha256 = :old_sha{self._for_update()}
                """,
                {"old_sha": old_sha},
            ).fetchone()

            if row is None:
                raise AuthScopeMismatchError("Refresh token not recognized.")

            old_tid, fam_id, sid, rt_status, rt_exp, target_uid, s_tenant, s_ws, s_status, s_exp = row
            if s_tenant != tenant or s_ws != ws:
                raise AuthScopeMismatchError("Refresh token scope mismatch.")

            if rt_status in (RefreshTokenStatus.ROTATED.value, RefreshTokenStatus.REVOKED.value):
                # Commit family + session compromise revocation before raising RefreshTokenReplayError!
                ex.execute(
                    "UPDATE auth_refresh_tokens SET status = 'REVOKED' WHERE family_id = :fam",
                    {"fam": fam_id},
                )
                ex.execute(
                    """
                    UPDATE auth_sessions
                    SET status = 'REVOKED',
                        revoked_at = :now,
                        revoked_by = :actor,
                        revocation_reason = 'REFRESH_REPLAY_DETECTED'
                    WHERE session_id = :sid AND status = 'ACTIVE'
                    """,
                    {"sid": sid, "now": self._ts(now_dt), "actor": actor},
                )
                self._insert_outbox(
                    ex,
                    event_type="REFRESH_REPLAY_DETECTED",
                    tenant_id=tenant,
                    workspace_id=ws,
                    actor_user_id=actor,
                    target_user_id=target_uid,
                    session_id=sid,
                    jti=old_tid,
                    now_dt=now_dt,
                    payload={"family_id": fam_id, "prior_status": rt_status},
                )
                self._notify_revocation(ex, "session", sid, tenant, ws)
                replay_detected = True
                replay_info = (sid, fam_id, old_tid)
            else:
                rt_exp_dt = parse_utc_iso(rt_exp)
                s_exp_dt = parse_utc_iso(s_exp)
                if s_status != SessionStatus.ACTIVE.value or s_exp_dt is None or s_exp_dt <= now_dt:
                    raise AuthScopeMismatchError("Parent session is not active.")
                if rt_exp_dt is None or rt_exp_dt <= now_dt:
                    raise AuthScopeMismatchError("Refresh token has expired.")

                cur = ex.execute(
                    """
                    UPDATE auth_refresh_tokens
                    SET status = 'ROTATED', rotated_at = :now, replaced_by_id = :new_tid
                    WHERE token_id = :old_tid AND status = 'ACTIVE'
                    """,
                    {"now": self._ts(now_dt), "new_tid": new_tid, "old_tid": old_tid},
                )
                if int(cur.rowcount or 0) != 1:
                    raise RefreshTokenReplayError("Concurrent refresh token rotation conflict.")

                ex.execute(
                    """
                    INSERT INTO auth_refresh_tokens (
                        token_id, family_id, session_id, token_sha256,
                        status, expires_at, rotated_at, replaced_by_id, created_at
                    ) VALUES (
                        :tid, :fam, :sid, :sha,
                        'ACTIVE', :exp, NULL, NULL, :now
                    )
                    """,
                    {
                        "tid": new_tid,
                        "fam": fam_id,
                        "sid": sid,
                        "sha": new_sha,
                        "exp": self._ts(new_exp),
                        "now": self._ts(now_dt),
                    },
                )
                self._insert_outbox(
                    ex,
                    event_type="REFRESH_TOKEN_ROTATED",
                    tenant_id=tenant,
                    workspace_id=ws,
                    actor_user_id=actor,
                    target_user_id=target_uid,
                    session_id=sid,
                    jti=new_tid,
                    now_dt=now_dt,
                    payload={"family_id": fam_id},
                )

        if replay_detected and replay_info is not None:
            raise RefreshTokenReplayError(
                f"Replay detected for refresh token '{replay_info[2]}' in family '{replay_info[1]}'; session '{replay_info[0]}' revoked."
            )
        return sid, fam_id, new_tid

    # ------------------------------------------------------------------
    # Transactional audit outbox
    # ------------------------------------------------------------------

    def list_pending_outbox(self, limit: int = 100) -> List[AuthAuditOutboxRecord]:
        safe_limit = min(max(1, int(limit)), 1000)
        with self._read_tx() as ex:
            rows = ex.execute(
                """
                SELECT outbox_id, event_id, event_type, tenant_id, workspace_id,
                       actor_user_id, target_user_id, session_id, jti,
                       payload_json, created_at, published_at, attempts
                FROM auth_audit_outbox
                WHERE published_at IS NULL
                ORDER BY outbox_id ASC
                LIMIT :limit
                """,
                {"limit": safe_limit},
            ).fetchall()
            return [
                AuthAuditOutboxRecord(
                    outbox_id=int(r[0]),
                    event_id=r[1],
                    event_type=r[2],
                    tenant_id=r[3],
                    workspace_id=r[4],
                    actor_user_id=r[5],
                    target_user_id=r[6],
                    session_id=r[7],
                    jti=r[8],
                    payload=_parse_json_value(r[9], {}),
                    created_at=parse_utc_iso(r[10]),
                    published_at=parse_utc_iso(r[11]),
                    attempts=int(r[12]),
                )
                for r in rows
            ]

    def mark_outbox_published(self, outbox_ids: List[int], now_utc: Optional[datetime] = None) -> int:
        if not outbox_ids:
            return 0
        now_dt = self._now(now_utc)
        total = 0
        with self._write_tx() as ex:
            for oid in outbox_ids:
                cur = ex.execute(
                    "UPDATE auth_audit_outbox SET published_at = :now WHERE outbox_id = :oid AND published_at IS NULL",
                    {"now": self._ts(now_dt), "oid": int(oid)},
                )
                total += int(cur.rowcount or 0)
        return total

    def increment_outbox_attempt(self, outbox_id: int) -> None:
        with self._write_tx() as ex:
            ex.execute(
                "UPDATE auth_audit_outbox SET attempts = attempts + 1 WHERE outbox_id = :oid",
                {"oid": int(outbox_id)},
            )

    # ------------------------------------------------------------------
    # Grace-window batched cleanup sweeper
    # ------------------------------------------------------------------

    def cleanup_expired_records(
        self,
        now_utc: Optional[datetime] = None,
        batch_size: int = 1000,
    ) -> Dict[str, int]:
        safe_batch = min(max(1, int(batch_size)), 10000)
        now_dt = self._now(now_utc)
        counts = {"revoked_tokens": 0, "issued_jti": 0, "refresh_tokens": 0, "sessions": 0}

        with self._write_tx() as ex:
            if self._dialect == "postgresql":
                got_lock = ex.execute(
                    "SELECT pg_try_advisory_xact_lock(:lock_id)",
                    {"lock_id": PG_CLEANUP_ADVISORY_LOCK_ID},
                ).scalar()
                if not got_lock:
                    return counts

                counts["revoked_tokens"] = int(
                    ex.execute(
                        """
                        DELETE FROM auth_revoked_tokens
                        WHERE jti IN (
                            SELECT jti FROM auth_revoked_tokens
                            WHERE retain_until < :now
                            LIMIT :limit
                        )
                        """,
                        {"now": self._ts(now_dt), "limit": safe_batch},
                    ).rowcount or 0
                )
                counts["issued_jti"] = int(
                    ex.execute(
                        """
                        DELETE FROM auth_issued_jti
                        WHERE jti IN (
                            SELECT jti FROM auth_issued_jti
                            WHERE expires_at < :now
                            LIMIT :limit
                        )
                        """,
                        {"now": self._ts(now_dt), "limit": safe_batch},
                    ).rowcount or 0
                )
                counts["refresh_tokens"] = int(
                    ex.execute(
                        """
                        DELETE FROM auth_refresh_tokens
                        WHERE token_id IN (
                            SELECT token_id FROM auth_refresh_tokens
                            WHERE expires_at < :now
                            LIMIT :limit
                        )
                        """,
                        {"now": self._ts(now_dt), "limit": safe_batch},
                    ).rowcount or 0
                )
                counts["sessions"] = int(
                    ex.execute(
                        """
                        DELETE FROM auth_sessions
                        WHERE session_id IN (
                            SELECT s.session_id FROM auth_sessions s
                            WHERE s.status IN ('REVOKED', 'EXPIRED')
                              AND s.expires_at < :now
                              AND NOT EXISTS (
                                  SELECT 1 FROM auth_audit_outbox o
                                  WHERE o.session_id = s.session_id AND o.published_at IS NULL
                              )
                            LIMIT :limit
                        )
                        """,
                        {"now": self._ts(now_dt), "limit": safe_batch},
                    ).rowcount or 0
                )
            else:
                counts["revoked_tokens"] = int(
                    ex.execute(
                        """
                        DELETE FROM auth_revoked_tokens
                        WHERE jti IN (
                            SELECT jti FROM auth_revoked_tokens
                            WHERE retain_until < :now
                            LIMIT :limit
                        )
                        """,
                        {"now": self._ts(now_dt), "limit": safe_batch},
                    ).rowcount or 0
                )
                counts["issued_jti"] = int(
                    ex.execute(
                        """
                        DELETE FROM auth_issued_jti
                        WHERE jti IN (
                            SELECT jti FROM auth_issued_jti
                            WHERE expires_at < :now
                            LIMIT :limit
                        )
                        """,
                        {"now": self._ts(now_dt), "limit": safe_batch},
                    ).rowcount or 0
                )
                counts["refresh_tokens"] = int(
                    ex.execute(
                        """
                        DELETE FROM auth_refresh_tokens
                        WHERE token_id IN (
                            SELECT token_id FROM auth_refresh_tokens
                            WHERE expires_at < :now
                            LIMIT :limit
                        )
                        """,
                        {"now": self._ts(now_dt), "limit": safe_batch},
                    ).rowcount or 0
                )
                counts["sessions"] = int(
                    ex.execute(
                        """
                        DELETE FROM auth_sessions
                        WHERE session_id IN (
                            SELECT s.session_id FROM auth_sessions s
                            WHERE s.status IN ('REVOKED', 'EXPIRED')
                              AND s.expires_at < :now
                              AND NOT EXISTS (
                                  SELECT 1 FROM auth_audit_outbox o
                                  WHERE o.session_id = s.session_id AND o.published_at IS NULL
                              )
                            LIMIT :limit
                        )
                        """,
                        {"now": self._ts(now_dt), "limit": safe_batch},
                    ).rowcount or 0
                )
        return counts


def create_auth_session_repository(
    db_url: str,
    timeout_ms: int = 2000,
    auto_migrate: bool = False,
) -> SQLAlchemyAuthSessionRepository:
    """Factory building a hardened SQLAlchemyAuthSessionRepository for PostgreSQL or SQLite."""
    clean_url = _require_non_empty(db_url, "db_url")
    safe_timeout_ms = max(250, min(int(timeout_ms), 30000))
    timeout_s = max(1, (safe_timeout_ms + 999) // 1000)

    if clean_url.startswith("postgresql") or clean_url.startswith("postgres://"):
        if clean_url.startswith("postgres://"):
            clean_url = "postgresql+psycopg2://" + clean_url[len("postgres://"):]
        engine = create_engine(
            clean_url,
            pool_pre_ping=True,
            future=True,
            connect_args={
                "connect_timeout": timeout_s,
                "options": f"-c statement_timeout={safe_timeout_ms}",
            },
        )
    elif clean_url.startswith("sqlite"):
        engine = create_engine(
            clean_url,
            future=True,
            connect_args={"timeout": 15.0, "check_same_thread": False},
        )
    else:
        raise ValueError(
            "Unsupported auth revocation database URL scheme; expected 'postgresql://' or 'sqlite:///'."
        )

    if auto_migrate:
        apply_auth_migrations(engine)
    return SQLAlchemyAuthSessionRepository(engine)
