# backend/services/auth_session_service.py
"""
SageCommand V3 — Persistent JWT & Session Revocation Service (Phase P2)

Coordinates:
- Authoritative DB-backed access verification (via AuthSessionRepository)
- Optional rigorously bounded L1 positive cache (default TTL=0 = DISABLED / direct primary DB read)
- Mandatory cache bypass for all mutating & privileged permissions
- HS256 session-bound token issuance & external IdP session exchange
- Single-token, session, user-suspension, and membership revocation
- Refresh-token rotation with replay-compromise family revocation
- Transactional audit outbox drainer into AuditLedgerService
- Batched grace-window cleanup sweeper
- PostgreSQL LISTEN/NOTIFY invalidation subscriber & live WebSocket disconnect registry
- Constant-time CSRF double-submit token generation & verification

Security Invariant:
Process-local caches are strictly non-authoritative and NEVER serve as fallback on DB outage.
"""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hmac
import json
import logging
import secrets
import select
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple
import uuid

import jwt

# Fallback import block lets modules load whether executed from `backend/` or repo root.
try:
    from core import config as cfg
    from data.schemas.auth_session_contract import (
        AuthAccessReason,
        AuthMembershipRecord,
        AuthSessionRecord,
        AuthStoreUnavailableError,
        AuthUserStatus,
        MembershipStatus,
        SessionValidationResult,
        ensure_utc,
        hash_secret_sha256,
        validate_jti,
    )
    from repositories.auth_session_repository import (
        AuthSessionRepository,
        PG_REVOCATION_NOTIFY_CHANNEL,
        SQLAlchemyAuthSessionRepository,
        create_auth_session_repository,
    )
    from services.audit_ledger import audit_ledger
except ModuleNotFoundError:
    from backend.core import config as cfg
    from backend.data.schemas.auth_session_contract import (
        AuthAccessReason,
        AuthMembershipRecord,
        AuthSessionRecord,
        AuthStoreUnavailableError,
        AuthUserStatus,
        MembershipStatus,
        SessionValidationResult,
        ensure_utc,
        hash_secret_sha256,
        validate_jti,
    )
    from backend.repositories.auth_session_repository import (
        AuthSessionRepository,
        PG_REVOCATION_NOTIFY_CHANNEL,
        SQLAlchemyAuthSessionRepository,
        create_auth_session_repository,
    )
    from backend.services.audit_ledger import audit_ledger

logger = logging.getLogger("sagecommand.auth_session")

# Permissions that ALWAYS bypass L1 cache and read the authoritative primary DB.
# Mutating, approval, rollback, admin, and credential operations must never rely
# on even a short-lived cached "allowed" decision.
SENSITIVE_PERMISSIONS: Set[str] = frozenset({
    "action.create",
    "action.approve",
    "action.execute",
    "action.cancel",
    "transaction.plan",
    "transaction.approve",
    "transaction.execute",
    "transaction.rollback",
    "transaction.cancel",
    "policy.manage",
    "database.connection.create",
    "database.connection.admin",
    "autonomy.grant",
    "autonomy.admin",
    "user.manage",
    "user.suspend",
    "role.assign",
    "role.manage",
    "session.admin",
    "session.revoke",
    "digital_twin.manage",
    "memory.verify",
    "sop_rag.admin",
})

# Operational cookie names (Phase P3 / P5 / P6)
ACCESS_COOKIE_NAME = "sage_access_token"
REFRESH_COOKIE_NAME = "sage_refresh_token"
CSRF_COOKIE_NAME = "sage_csrf_token"
CSRF_HEADER_NAME = "X-CSRF-Token"

# Hard upper bound so misconfiguration cannot turn the optional L1 positive
# cache into a long-lived revocation blind spot.
MAX_ALLOWED_CACHE_TTL_SECONDS = 5


def generate_csrf_token() -> str:
    """Generates a cryptographically random URL-safe CSRF double-submit token."""
    return secrets.token_urlsafe(32)


def verify_csrf_double_submit(cookie_value: Optional[str], header_value: Optional[str]) -> bool:
    """Constant-time validation of CSRF cookie vs X-CSRF-Token request header."""
    if not cookie_value or not header_value:
        return False
    c = cookie_value.strip()
    h = header_value.strip()
    # Reject empty or trivially short tokens before comparing digests.
    if len(c) < 16 or len(h) < 16:
        return False
    # compare_digest avoids timing side channels when checking the header token.
    return hmac.compare_digest(c.encode("utf-8"), h.encode("utf-8"))


class BoundedPositiveCache:
    """Thread-safe bounded TTL cache for non-sensitive positive access checks.

    - ttl_seconds == 0 completely disables caching (default, strict linearizable mode).
    - ttl_seconds is strictly clamped to [0, 5].
    - Never caches errors, outages, or negative fallback grants.
    """

    def __init__(self, ttl_seconds: int = 0, maxsize: int = 10000):
        self._ttl_seconds = max(0, min(int(ttl_seconds), MAX_ALLOWED_CACHE_TTL_SECONDS))
        self._maxsize = max(1, int(maxsize))
        self._lock = threading.RLock()
        self._entries: "OrderedDict[Tuple[str, str, str, str, str], Tuple[float, SessionValidationResult]]" = OrderedDict()

    @property
    def ttl_seconds(self) -> int:
        return self._ttl_seconds

    def get(self, key: Tuple[str, str, str, str, str]) -> Optional[SessionValidationResult]:
        if self._ttl_seconds <= 0:
            return None
        # Use monotonic time so NTP/wall-clock jumps cannot extend cached grants.
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, result = entry
            if now >= expires_at:
                self._entries.pop(key, None)
                return None
            # Promote hit to MRU end so active sessions stay warm under eviction.
            self._entries.move_to_end(key)
            return result

    def set(self, key: Tuple[str, str, str, str, str], result: SessionValidationResult) -> None:
        # Positive-only cache: denials and errors are never stored here.
        if self._ttl_seconds <= 0 or not result.allowed:
            return
        with self._lock:
            self._entries[key] = (time.monotonic() + self._ttl_seconds, result)
            self._entries.move_to_end(key)
            # Evict least-recently-used entries once the bounded capacity is exceeded.
            while len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)

    def evict_by_event(self, kind: str, entity_id: str) -> int:
        """Evicts matching cache entries immediately upon local or PG NOTIFY revocation."""
        removed = 0
        with self._lock:
            to_delete = []
            for key in self._entries:
                jti, sid, uid, tenant, ws = key
                if kind == "jti" and jti == entity_id:
                    to_delete.append(key)
                elif kind == "session" and sid == entity_id:
                    to_delete.append(key)
                elif kind == "user" and uid == entity_id:
                    to_delete.append(key)
                elif kind == "membership" and f"{uid}:{tenant}:{ws}" == entity_id:
                    to_delete.append(key)
            for key in to_delete:
                self._entries.pop(key, None)
                removed += 1
        return removed

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


@dataclass
class _WSHandle:
    conn_id: str
    session_id: str
    jti: str
    user_id: str
    tenant_id: str
    workspace_id: str
    loop: asyncio.AbstractEventLoop
    revoke_event: asyncio.Event


class WSConnectionRegistry:
    """In-process registry holding live WebSocket handles strictly for prompt disconnect signaling."""

    def __init__(self):
        self._lock = threading.RLock()
        self._handles: Dict[str, _WSHandle] = {}

    def register(
        self,
        conn_id: str,
        session_id: str,
        jti: str,
        user_id: str,
        tenant_id: str,
        workspace_id: str,
        loop: asyncio.AbstractEventLoop,
        revoke_event: asyncio.Event,
    ) -> None:
        with self._lock:
            self._handles[conn_id] = _WSHandle(
                conn_id=conn_id,
                session_id=session_id,
                jti=jti,
                user_id=user_id,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                loop=loop,
                revoke_event=revoke_event,
            )

    def unregister(self, conn_id: str) -> None:
        with self._lock:
            self._handles.pop(conn_id, None)

    def notify_revoked(self, kind: str, entity_id: str) -> int:
        signaled = 0
        with self._lock:
            targets = list(self._handles.values())
        for h in targets:
            match = (
                (kind == "jti" and h.jti == entity_id)
                or (kind == "session" and h.session_id == entity_id)
                or (kind == "user" and h.user_id == entity_id)
                or (kind == "membership" and f"{h.user_id}:{h.tenant_id}:{h.workspace_id}" == entity_id)
                or (kind == "all")
            )
            if match:
                try:
                    # Revocation can run on a sync worker or PG listener thread, so
                    # marshal event.set() back onto the WebSocket's own event loop.
                    h.loop.call_soon_threadsafe(h.revoke_event.set)
                    signaled += 1
                except RuntimeError:
                    # Event loop already closed (connection tearing down).
                    pass
        return signaled


class AuthSessionService:
    """High-level orchestration service for persistent JWT/session lifecycle and revocation."""

    def __init__(
        self,
        repository: Optional[AuthSessionRepository] = None,
        cache_ttl_seconds: Optional[int] = None,
        cache_maxsize: Optional[int] = None,
        clock_skew_grace_seconds: Optional[int] = None,
        max_access_ttl_seconds: Optional[int] = None,
    ):
        self._repository = repository
        self._repo_lock = threading.RLock()
        ttl = cfg.SAGE_AUTH_CACHE_TTL_SECONDS if cache_ttl_seconds is None else cache_ttl_seconds
        maxsize = cfg.SAGE_AUTH_CACHE_MAXSIZE if cache_maxsize is None else cache_maxsize
        self.cache = BoundedPositiveCache(ttl_seconds=ttl, maxsize=maxsize)
        self.ws_registry = WSConnectionRegistry()
        self.clock_skew_grace_seconds = (
            cfg.SAGE_AUTH_CLOCK_SKEW_GRACE_SECONDS
            if clock_skew_grace_seconds is None
            else max(60, int(clock_skew_grace_seconds))
        )
        self.max_access_ttl_seconds = (
            cfg.SAGE_JWT_MAX_TTL_SECONDS
            if max_access_ttl_seconds is None
            else int(max_access_ttl_seconds)
        )
        self._stop_event = threading.Event()
        self._threads: List[threading.Thread] = []

    @property
    def repository(self) -> AuthSessionRepository:
        # Lazily construct the DB repository on first use so importing this module
        # never opens database connections or fails during test collection.
        with self._repo_lock:
            if self._repository is None:
                db_url = cfg.SAGE_AUTH_REVOCATION_DB_URL
                if not db_url:
                    raise AuthStoreUnavailableError(
                        "SAGE_AUTH_REVOCATION_DB_URL is not configured."
                    )
                # Production requires explicit pre-applied migrations; dev/test may auto-migrate.
                auto_mig = not cfg.IS_PRODUCTION
                self._repository = create_auth_session_repository(
                    db_url=db_url,
                    timeout_ms=cfg.SAGE_AUTH_DB_TIMEOUT_MS,
                    auto_migrate=auto_mig,
                )
            return self._repository

    def ping(self) -> bool:
        try:
            return self.repository.ping()
        except AuthStoreUnavailableError:
            return False

    def get_schema_version(self) -> Optional[str]:
        return self.repository.get_schema_version()

    # ------------------------------------------------------------------
    # Token / Session Issuance & External IdP Exchange
    # ------------------------------------------------------------------

    def issue_session_tokens(
        self,
        user_id: str,
        tenant_id: str,
        workspace_id: str,
        secret_key: str,
        issuer: str,
        audience: str,
        auth_method: str = "jwt",
        access_ttl_seconds: Optional[int] = None,
        session_ttl_seconds: int = 86400,
        idle_ttl_seconds: int = 1800,
        include_refresh_token: bool = True,
        client_fingerprint: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Creates a persisted session + unique jti + HS256 JWT (+ optional rotating refresh secret).

        NEVER persists raw JWT or raw refresh secret.
        """
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        eff_access_ttl = min(
            int(access_ttl_seconds or self.max_access_ttl_seconds),
            int(self.max_access_ttl_seconds),
        )
        if eff_access_ttl <= 0:
            raise ValueError("access_ttl_seconds must be positive.")

        # Require an active server-side membership before creating any session.
        membership = self.repository.get_membership(user_id, tenant_id, workspace_id)
        if not membership or membership.status != MembershipStatus.ACTIVE:
            raise PermissionError("User lacks ACTIVE membership for requested tenant/workspace.")

        session_id = f"sess_{uuid.uuid4().hex}"
        access_jti = f"jti_{uuid.uuid4().hex}"
        access_exp_dt = now_dt + timedelta(seconds=eff_access_ttl)
        sess_exp_dt = now_dt + timedelta(seconds=max(eff_access_ttl, session_ttl_seconds))
        # Idle timeout is clamped between the access token TTL and absolute session TTL.
        idle_exp_dt = now_dt + timedelta(seconds=max(eff_access_ttl, min(idle_ttl_seconds, session_ttl_seconds)))

        # Persist session metadata and issued jti before signing the JWT so every
        # accepted token already has an authoritative row in the revocation store.
        self.repository.create_session(
            session_id=session_id,
            user_id=user_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            auth_method=auth_method,
            expires_at=sess_exp_dt,
            idle_expires_at=idle_exp_dt,
            client_fingerprint=client_fingerprint,
            now_utc=now_dt,
        )
        self.repository.register_issued_jti(access_jti, session_id, access_exp_dt, now_utc=now_dt)

        raw_refresh: Optional[str] = None
        if include_refresh_token:
            # Store only the SHA-256 digest of the opaque refresh secret; the raw
            # token is returned once to the caller.
            raw_refresh = secrets.token_urlsafe(48)
            refresh_id = f"rt_{uuid.uuid4().hex}"
            family_id = f"fam_{uuid.uuid4().hex}"
            self.repository.issue_refresh_token(
                token_id=refresh_id,
                family_id=family_id,
                session_id=session_id,
                token_sha256=hash_secret_sha256(raw_refresh),
                expires_at=sess_exp_dt,
                now_utc=now_dt,
            )

        iat_i = int(now_dt.timestamp())
        exp_i = int(access_exp_dt.timestamp())
        claims = {
            "sub": user_id,
            "jti": access_jti,
            "sid": session_id,
            "session_id": session_id,
            "tenant_id": tenant_id,
            "workspace_id": workspace_id,
            "roles": list(membership.roles),
            "assigned_plants": list(membership.assigned_plants),
            "clearance_level": membership.clearance_level,
            "status": "ACTIVE",
            "iss": issuer,
            "aud": audience,
            "iat": iat_i,
            "nbf": iat_i,
            "exp": exp_i,
        }
        access_token = jwt.encode(claims, secret_key, algorithm="HS256")
        return {
            "access_token": access_token,
            "refresh_token": raw_refresh,
            "token_type": "bearer",
            "session_id": session_id,
            "jti": access_jti,
            "expires_in": eff_access_ttl,
            "expires_at": access_exp_dt.isoformat(),
        }

    def exchange_idp_session(
        self,
        user_id: str,
        tenant_id: str,
        workspace_id: str,
        external_session_id: str,
        access_jti: str,
        token_exp: datetime,
        secret_key: str,
        issuer: str,
        audience: str,
        session_ttl_seconds: int = 86400,
        idle_ttl_seconds: int = 1800,
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Binds an already-verified external IdP identity to a server-authoritative persisted session.

        Does NOT auto-activate suspended users or auto-create unauthorized memberships.
        """
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        user = self.repository.get_user(user_id)
        if not user or user.status != AuthUserStatus.ACTIVE:
            raise PermissionError("User account is missing or not ACTIVE.")
        membership = self.repository.get_membership(user_id, tenant_id, workspace_id)
        if not membership or membership.status != MembershipStatus.ACTIVE:
            raise PermissionError("User lacks ACTIVE membership in requested tenant/workspace.")

        # Register session tied to server authority (reuse existing verified sid if present,
        # otherwise fall through to issue_session_tokens() which mints a fresh server sid and jti).
        clean_ext_sid = (external_session_id or "").strip()
        session_id = clean_ext_sid if clean_ext_sid else f"sess_{uuid.uuid4().hex}"
        existing = self.repository.get_session(session_id)
        if existing is not None:
            # Block cross-user, cross-tenant, or cross-workspace hijacking via colliding session IDs.
            if existing.user_id != user_id or existing.tenant_id != tenant_id or existing.workspace_id != workspace_id:
                raise PermissionError("Session identifier collision across identity/scope boundary.")
            if existing.status.value != "ACTIVE":
                raise PermissionError("Referenced session has been revoked or expired.")
            # Rotate into a fresh server-issued session token tied to this active session
            fresh_jti = f"jti_{uuid.uuid4().hex}"
            eff_ttl = min(
                max(60, int((ensure_utc(token_exp) - now_dt).total_seconds())),
                int(self.max_access_ttl_seconds),
            )
            access_exp_dt = now_dt + timedelta(seconds=eff_ttl)
            self.repository.register_issued_jti(fresh_jti, session_id, access_exp_dt, now_utc=now_dt)
            raw_refresh = secrets.token_urlsafe(48)
            self.repository.issue_refresh_token(
                token_id=f"rt_{uuid.uuid4().hex}",
                family_id=f"fam_{uuid.uuid4().hex}",
                session_id=session_id,
                token_sha256=hash_secret_sha256(raw_refresh),
                expires_at=existing.expires_at,
                now_utc=now_dt,
            )
            iat_i = int(now_dt.timestamp())
            claims = {
                "sub": user_id,
                "jti": fresh_jti,
                "sid": session_id,
                "session_id": session_id,
                "tenant_id": tenant_id,
                "workspace_id": workspace_id,
                "roles": list(membership.roles),
                "assigned_plants": list(membership.assigned_plants),
                "clearance_level": membership.clearance_level,
                "status": "ACTIVE",
                "iss": issuer,
                "aud": audience,
                "iat": iat_i,
                "nbf": iat_i,
                "exp": int(access_exp_dt.timestamp()),
            }
            return {
                "access_token": jwt.encode(claims, secret_key, algorithm="HS256"),
                "refresh_token": raw_refresh,
                "token_type": "bearer",
                "session_id": session_id,
                "jti": fresh_jti,
                "expires_in": eff_ttl,
                "expires_at": access_exp_dt.isoformat(),
            }

        # Note: when no existing server session matches, this delegates to
        # issue_session_tokens(), which mints new server-authoritative sid and jti
        # rather than reusing the caller-supplied external_session_id/access_jti.
        eff_ttl = min(
            max(60, int((ensure_utc(token_exp) - now_dt).total_seconds())),
            int(self.max_access_ttl_seconds),
        )
        return self.issue_session_tokens(
            user_id=user_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            secret_key=secret_key,
            issuer=issuer,
            audience=audience,
            auth_method="oidc_exchange",
            access_ttl_seconds=eff_ttl,
            session_ttl_seconds=session_ttl_seconds,
            idle_ttl_seconds=idle_ttl_seconds,
            include_refresh_token=True,
            now_utc=now_dt,
        )

    # ------------------------------------------------------------------
    # Hot-path verification
    # ------------------------------------------------------------------

    def verify_active_access(
        self,
        jti: str,
        session_id: str,
        user_id: str,
        tenant_id: str,
        workspace_id: str,
        token_iat: datetime,
        bypass_cache: bool = False,
        now_utc: Optional[datetime] = None,
    ) -> SessionValidationResult:
        """Checks revocation, session status, user status/epoch, and tenant/workspace membership.

        Raises AuthStoreUnavailableError on DB outage (fail closed — never falls back to cache).
        """
        cache_key = (str(jti or ""), str(session_id or ""), str(user_id or ""), str(tenant_id or ""), str(workspace_id or ""))
        if not bypass_cache:
            cached = self.cache.get(cache_key)
            if cached is not None:
                return cached

        # Authoritative check against DB; AuthStoreUnavailableError propagates fail-closed.
        result = self.repository.verify_active_access(
            jti=jti,
            session_id=session_id,
            user_id=user_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            token_iat=token_iat,
            now_utc=now_utc,
        )
        if result.allowed and not bypass_cache:
            self.cache.set(cache_key, result)
        elif not result.allowed:
            # Immediately drop any stale cached grant for this token on denial.
            self.cache.evict_by_event("jti", str(jti or ""))
        return result

    # ------------------------------------------------------------------
    # Revocation & Rotation Operations (evict cache + signal live WS)
    # ------------------------------------------------------------------

    def logout(
        self,
        session_id: str,
        user_id: str,
        tenant_id: str,
        workspace_id: str,
        jti: Optional[str] = None,
        token_exp: Optional[datetime] = None,
        raw_access_token: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> bool:
        retain_until = None
        if jti and token_exp is not None:
            # Keep the tombstone past token expiry by clock_skew_grace_seconds so
            # slightly skewed nodes still reject the logged-out JWT.
            retain_until = ensure_utc(token_exp) + timedelta(seconds=self.clock_skew_grace_seconds)
        token_sha = hash_secret_sha256(raw_access_token) if raw_access_token else None

        changed = self.repository.revoke_session_atomic(
            session_id=session_id,
            actor_user_id=user_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            reason="user_logout",
            jti=jti,
            token_exp=token_exp,
            retain_until=retain_until,
            token_sha256=token_sha,
            now_utc=now_utc,
        )
        # After DB commit, evict local L1 entries and wake open WebSockets for disconnect.
        self.cache.evict_by_event("session", session_id)
        if jti:
            self.cache.evict_by_event("jti", jti)
        self.ws_registry.notify_revoked("session", session_id)
        return changed

    def revoke_session(
        self,
        session_id: str,
        actor_user_id: str,
        tenant_id: str,
        workspace_id: str,
        reason: str = "admin_revoked",
        now_utc: Optional[datetime] = None,
    ) -> bool:
        changed = self.repository.revoke_session_atomic(
            session_id=session_id,
            actor_user_id=actor_user_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            reason=reason,
            now_utc=now_utc,
        )
        self.cache.evict_by_event("session", session_id)
        self.ws_registry.notify_revoked("session", session_id)
        return changed

    def revoke_token(
        self,
        jti: str,
        session_id: str,
        user_id: str,
        tenant_id: str,
        workspace_id: str,
        token_exp: datetime,
        revoked_by: str,
        reason: str = "token_revoked",
        now_utc: Optional[datetime] = None,
    ) -> None:
        exp_dt = ensure_utc(token_exp)
        retain_until = exp_dt + timedelta(seconds=self.clock_skew_grace_seconds)
        self.repository.revoke_token_atomic(
            jti=jti,
            session_id=session_id,
            user_id=user_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            token_exp=exp_dt,
            retain_until=retain_until,
            revoked_by=revoked_by,
            reason=reason,
            now_utc=now_utc,
        )
        self.cache.evict_by_event("jti", jti)
        self.ws_registry.notify_revoked("jti", jti)

    def suspend_user(
        self,
        user_id: str,
        actor_user_id: str,
        tenant_id: str,
        workspace_id: str,
        reason: str,
        new_status: AuthUserStatus = AuthUserStatus.SUSPENDED,
        now_utc: Optional[datetime] = None,
    ) -> int:
        count = self.repository.suspend_user_atomic(
            user_id=user_id,
            actor_user_id=actor_user_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            reason=reason,
            new_status=new_status,
            now_utc=now_utc,
        )
        self.cache.evict_by_event("user", user_id)
        self.ws_registry.notify_revoked("user", user_id)
        return count

    def revoke_membership(
        self,
        membership_id: str,
        actor_user_id: str,
        tenant_id: str,
        workspace_id: str,
        reason: str,
        target_user_id: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> int:
        count = self.repository.revoke_membership_atomic(
            membership_id=membership_id,
            actor_user_id=actor_user_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            reason=reason,
            now_utc=now_utc,
        )
        if target_user_id:
            self.cache.evict_by_event("membership", f"{target_user_id}:{tenant_id}:{workspace_id}")
            self.ws_registry.notify_revoked("membership", f"{target_user_id}:{tenant_id}:{workspace_id}")
        else:
            self.cache.clear()
            self.ws_registry.notify_revoked("all", "")
        return count

    def refresh_tokens(
        self,
        raw_refresh_token: str,
        tenant_id: str,
        workspace_id: str,
        actor_user_id: str,
        secret_key: str,
        issuer: str,
        audience: str,
        access_ttl_seconds: Optional[int] = None,
        refresh_ttl_seconds: int = 86400,
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Rotates an opaque refresh token and mints a fresh short-lived access JWT."""
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        old_sha = hash_secret_sha256(raw_refresh_token)
        new_raw_refresh = secrets.token_urlsafe(48)
        new_rt_id = f"rt_{uuid.uuid4().hex}"
        new_rt_exp = now_dt + timedelta(seconds=refresh_ttl_seconds)

        try:
            # Atomically consume the old refresh token hash and store the replacement.
            # If the old token was already used, the repository revokes the whole family.
            session_id, family_id, _ = self.repository.rotate_refresh_token_atomic(
                old_token_sha256=old_sha,
                new_token_id=new_rt_id,
                new_token_sha256=hash_secret_sha256(new_raw_refresh),
                new_expires_at=new_rt_exp,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                actor_user_id=actor_user_id,
                now_utc=now_dt,
            )
        except Exception:
            # Ensure local cache clears promptly on replay compromise or rotation denial
            self.cache.clear()
            raise

        sess = self.repository.get_session(session_id)
        if not sess:
            raise PermissionError("Session missing after refresh rotation.")
        membership = self.repository.get_membership(sess.user_id, tenant_id, workspace_id)
        if not membership or membership.status != MembershipStatus.ACTIVE:
            raise PermissionError("Membership is no longer ACTIVE.")

        eff_access_ttl = min(
            int(access_ttl_seconds or self.max_access_ttl_seconds),
            int(self.max_access_ttl_seconds),
        )
        access_jti = f"jti_{uuid.uuid4().hex}"
        access_exp_dt = now_dt + timedelta(seconds=eff_access_ttl)
        self.repository.register_issued_jti(access_jti, session_id, access_exp_dt, now_utc=now_dt)

        iat_i = int(now_dt.timestamp())
        claims = {
            "sub": sess.user_id,
            "jti": access_jti,
            "sid": session_id,
            "session_id": session_id,
            "tenant_id": tenant_id,
            "workspace_id": workspace_id,
            "roles": list(membership.roles),
            "assigned_plants": list(membership.assigned_plants),
            "clearance_level": membership.clearance_level,
            "status": "ACTIVE",
            "iss": issuer,
            "aud": audience,
            "iat": iat_i,
            "nbf": iat_i,
            "exp": int(access_exp_dt.timestamp()),
        }
        return {
            "access_token": jwt.encode(claims, secret_key, algorithm="HS256"),
            "refresh_token": new_raw_refresh,
            "token_type": "bearer",
            "session_id": session_id,
            "family_id": family_id,
            "jti": access_jti,
            "expires_in": eff_access_ttl,
            "expires_at": access_exp_dt.isoformat(),
        }

    # ------------------------------------------------------------------
    # Outbox drainer & grace-window cleanup sweeper
    # ------------------------------------------------------------------

    def drain_outbox_once(self, limit: int = 100) -> int:
        """Publishes pending auth_audit_outbox records to AuditLedgerService (idempotent)."""
        pending = self.repository.list_pending_outbox(limit=limit)
        published_ids: List[int] = []
        for rec in pending:
            try:
                # Forward transactional auth events into the audit ledger; individual
                # failures increment attempt counters so remaining rows still drain.
                audit_ledger.record_security_event_bridge(
                    event_name=rec.event_type,
                    details={
                        **rec.payload,
                        "tenant_id": rec.tenant_id,
                        "workspace_id": rec.workspace_id,
                        "target_user_id": rec.target_user_id,
                        "jti": rec.jti,
                        "outbox_event_id": rec.event_id,
                    },
                    user_id=rec.actor_user_id,
                    severity="WARNING" if "REPLAY" in rec.event_type or "SUSPEND" in rec.event_type else "INFO",
                    tenant_id=rec.tenant_id,
                    session_id=rec.session_id,
                )
                published_ids.append(rec.outbox_id)
            except Exception as exc:
                logger.warning("Failed to drain auth outbox record %s: %s", rec.outbox_id, type(exc).__name__)
                try:
                    self.repository.increment_outbox_attempt(rec.outbox_id)
                except Exception:
                    pass
        if published_ids:
            self.repository.mark_outbox_published(published_ids)
        return len(published_ids)

    def run_cleanup_once(self, batch_size: int = 1000) -> Dict[str, int]:
        return self.repository.cleanup_expired_records(batch_size=batch_size)

    # ------------------------------------------------------------------
    # Background workers (PG LISTEN/NOTIFY, outbox drain, cleanup sweeper)
    # ------------------------------------------------------------------

    def start_background_workers(self) -> None:
        if not cfg.SAGE_AUTH_REVOCATION_DB_URL:
            return
        self._stop_event.clear()

        def _outbox_and_sweep_loop():
            last_sweep = 0.0
            while not self._stop_event.is_set():
                try:
                    self.drain_outbox_once(limit=100)
                except Exception as exc:
                    logger.warning("Auth outbox worker error: %s", type(exc).__name__)
                # Run expired-record cleanup every 5 minutes without blocking outbox draining.
                if time.monotonic() - last_sweep >= 300.0:
                    try:
                        self.run_cleanup_once(batch_size=1000)
                    except Exception as exc:
                        logger.warning("Auth cleanup sweeper error: %s", type(exc).__name__)
                    last_sweep = time.monotonic()
                self._stop_event.wait(5.0)

        t_maint = threading.Thread(target=_outbox_and_sweep_loop, name="auth-outbox-sweeper", daemon=True)
        t_maint.start()
        self._threads.append(t_maint)

        # Cross-worker invalidation listener is PostgreSQL-only (SQLite has no LISTEN/NOTIFY).
        if cfg.SAGE_AUTH_REVOCATION_DB_URL.startswith(("postgresql", "postgres://")):
            t_listen = threading.Thread(target=self._pg_listen_loop, name="auth-pg-notify-listener", daemon=True)
            t_listen.start()
            self._threads.append(t_listen)

    def stop_background_workers(self) -> None:
        self._stop_event.set()
        for t in self._threads:
            t.join(timeout=2.0)
        self._threads.clear()

    def _pg_listen_loop(self) -> None:
        import psycopg2

        dsn = cfg.SAGE_AUTH_REVOCATION_DB_URL.replace("postgresql+psycopg2://", "postgresql://")
        backoff = 1.0
        while not self._stop_event.is_set():
            conn = None
            try:
                conn = psycopg2.connect(dsn, connect_timeout=5)
                conn.set_isolation_level(psycopg2.extensions.ISOLATION_LEVEL_AUTOCOMMIT)
                with conn.cursor() as cur:
                    cur.execute(f"LISTEN {PG_REVOCATION_NOTIFY_CHANNEL};")
                # On initial connect or reconnect, flush L1 cache and re-auth live sockets
                self.cache.clear()
                self.ws_registry.notify_revoked("all", "")
                backoff = 1.0

                # Wait up to 2s so shutdown stays responsive without busy-spinning.
                while not self._stop_event.is_set():
                    ready, _, _ = select.select([conn], [], [], 2.0)
                    if ready:
                        conn.poll()
                        while conn.notifies:
                            note = conn.notifies.pop(0)
                            try:
                                msg = json.loads(note.payload)
                                kind = str(msg.get("kind", "all"))
                                entity_id = str(msg.get("id", ""))
                            except Exception:
                                # Malformed notification payload falls back to a full flush.
                                kind, entity_id = "all", ""
                            self.cache.evict_by_event(kind, entity_id)
                            self.ws_registry.notify_revoked(kind, entity_id)
            except Exception as exc:
                logger.warning("PG auth LISTEN disconnected (%s); reconnecting in %.1fs", type(exc).__name__, backoff)
                # Flush positive cache whenever invalidation channel drops, then backoff.
                self.cache.clear()
                self._stop_event.wait(backoff)
                backoff = min(backoff * 2.0, 30.0)
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass


auth_session_service = AuthSessionService()
