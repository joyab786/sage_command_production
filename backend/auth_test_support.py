# backend/auth_test_support.py
"""
Test-only helper utilities for seeding real SQLite-backed AuthSessionService rows
matching HS256 JWTs in production-mode test suites.
NEVER imported by production runtime code.
"""

from datetime import datetime, timedelta, timezone
import os
import tempfile
import uuid
from typing import Dict, Any, Optional

import jwt

try:
    from data.schemas.auth_session_contract import AuthUserStatus, MembershipStatus
    from repositories.auth_session_repository import create_auth_session_repository
    from services.auth_session_service import AuthSessionService
except ModuleNotFoundError:
    from backend.data.schemas.auth_session_contract import AuthUserStatus, MembershipStatus
    from backend.repositories.auth_session_repository import create_auth_session_repository
    from backend.services.auth_session_service import AuthSessionService


def create_temp_auth_service(db_url: Optional[str] = None):
    """Creates an isolated AuthSessionService backed by a temp SQLite file (or supplied URL).

    Returns (service, tmpdir_or_none).
    """
    if db_url:
        repo = create_auth_session_repository(db_url, auto_migrate=True)
        return AuthSessionService(repository=repo, cache_ttl_seconds=0), None
    tmpdir = tempfile.TemporaryDirectory()
    db_path = os.path.join(tmpdir.name, "test_auth_rev.sqlite")
    repo = create_auth_session_repository(f"sqlite:///{db_path}", auto_migrate=True)
    return AuthSessionService(repository=repo, cache_ttl_seconds=0), tmpdir


def seed_active_session_from_claims(service: AuthSessionService, claims: Dict[str, Any]) -> None:
    """Seeds ACTIVE user, membership, session, and issued jti rows for a test JWT payload."""
    user_id = claims.get("sub")
    tenant_id = claims.get("tenant_id")
    workspace_id = claims.get("workspace_id")
    session_id = claims.get("session_id") or claims.get("sid")
    jti = claims.get("jti")
    if not (user_id and tenant_id and workspace_id and session_id):
        return
    now = datetime.now(timezone.utc)
    raw_roles = claims.get("roles", [])
    roles = [raw_roles] if isinstance(raw_roles, str) else list(raw_roles or [])
    raw_plants = claims.get("assigned_plants", [])
    plants = [raw_plants] if isinstance(raw_plants, str) else list(raw_plants or [])
    clearance = int(claims.get("clearance_level", 1)) if isinstance(claims.get("clearance_level", 1), int) else 1

    raw_status = str(claims.get("status", "ACTIVE")).strip().upper()
    try:
        u_status = AuthUserStatus(raw_status)
    except ValueError:
        u_status = AuthUserStatus.REVOKED

    service.repository.upsert_user(user_id=user_id, status=u_status, now_utc=now)
    service.repository.upsert_membership(
        membership_id=f"mem_{uuid.uuid4().hex[:12]}",
        user_id=user_id,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        roles=roles,
        assigned_plants=plants,
        clearance_level=min(max(1, clearance), 5),
        status=MembershipStatus.ACTIVE,
        now_utc=now,
    )
    if u_status == AuthUserStatus.ACTIVE and service.repository.get_session(session_id) is None:
        exp_ts = claims.get("exp")
        exp_dt = datetime.fromtimestamp(int(exp_ts), tz=timezone.utc) if exp_ts else (now + timedelta(minutes=15))
        if exp_dt <= now:
            exp_dt = now + timedelta(minutes=15)
        service.repository.create_session(
            session_id=session_id,
            user_id=user_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            auth_method="jwt",
            expires_at=exp_dt + timedelta(hours=1),
            idle_expires_at=exp_dt + timedelta(minutes=30),
            now_utc=now,
        )
    if jti and u_status == AuthUserStatus.ACTIVE:
        exp_ts = claims.get("exp")
        exp_dt = datetime.fromtimestamp(int(exp_ts), tz=timezone.utc) if exp_ts else (now + timedelta(minutes=15))
        try:
            service.repository.register_issued_jti(jti, session_id, exp_dt, now_utc=now)
        except Exception:
            pass
