# backend/data/schemas/auth_session_contract.py
"""
SageCommand V3 — Canonical Auth Session & Revocation Domain Contracts (Phase P1)
Defines typed models, status enums, safe-hash validators, and fail-closed exceptions.
Invariant: Raw JWTs and raw refresh token secrets must NEVER be persisted.
"""

import hashlib
import re
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field


# Strict allowlist formats for JWT identifiers (`jti`) and SHA-256 hex digests stored in DB.
JTI_PATTERN = re.compile(r"^[A-Za-z0-9._:\-]{1,128}$")
SHA256_HEX_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class AuthUserStatus(str, Enum):
    PENDING = "PENDING"
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    REVOKED = "REVOKED"


class MembershipStatus(str, Enum):
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    REVOKED = "REVOKED"


class SessionStatus(str, Enum):
    ACTIVE = "ACTIVE"
    REVOKED = "REVOKED"
    EXPIRED = "EXPIRED"


class RefreshTokenStatus(str, Enum):
    ACTIVE = "ACTIVE"
    ROTATED = "ROTATED"
    REVOKED = "REVOKED"


class AuthAccessReason(str, Enum):
    ACTIVE = "ACTIVE"
    TOKEN_REVOKED = "TOKEN_REVOKED"
    SESSION_NOT_FOUND = "SESSION_NOT_FOUND"
    SESSION_REVOKED = "SESSION_REVOKED"
    SESSION_EXPIRED = "SESSION_EXPIRED"
    SESSION_IDLE_EXPIRED = "SESSION_IDLE_EXPIRED"
    SESSION_SCOPE_MISMATCH = "SESSION_SCOPE_MISMATCH"
    USER_NOT_FOUND = "USER_NOT_FOUND"
    USER_NOT_ACTIVE = "USER_NOT_ACTIVE"
    TOKEN_BEFORE_VALID_AFTER = "TOKEN_BEFORE_VALID_AFTER"
    MEMBERSHIP_NOT_FOUND = "MEMBERSHIP_NOT_FOUND"
    MEMBERSHIP_NOT_ACTIVE = "MEMBERSHIP_NOT_ACTIVE"
    INVALID_JTI = "INVALID_JTI"
    STORE_UNAVAILABLE = "STORE_UNAVAILABLE"


class AuthStoreUnavailableError(RuntimeError):
    """Raised when the authoritative auth/revocation store fails or times out (fail closed -> 503)."""


class DuplicateJtiError(ValueError):
    """Raised when attempting to register or collide on an existing jti."""


class RefreshTokenReplayError(PermissionError):
    """Raised when a previously rotated or revoked refresh token is replayed; family is revoked."""


class AuthScopeMismatchError(PermissionError):
    """Raised when an operation attempts to act across tenant/workspace/user boundaries."""


def validate_jti(jti: str) -> str:
    if not isinstance(jti, str):
        raise ValueError("jti must be a non-empty ASCII string.")
    cleaned = jti.strip()
    if not JTI_PATTERN.fullmatch(cleaned):
        raise ValueError("jti must be 1..128 characters matching [A-Za-z0-9._:-].")
    return cleaned


def validate_sha256_digest(digest: Optional[str], field_name: str = "token_sha256") -> Optional[str]:
    """Ensures only a 64-char lowercase hex SHA-256 digest is ever accepted (never a raw JWT)."""
    if digest is None:
        return None
    if not isinstance(digest, str):
        raise ValueError(f"{field_name} must be a 64-char lowercase hex SHA-256 digest.")
    cleaned = digest.strip().lower()
    if not SHA256_HEX_PATTERN.fullmatch(cleaned):
        raise ValueError(
            f"{field_name} must be a 64-char lowercase hex SHA-256 digest; raw tokens are prohibited."
        )
    return cleaned


def hash_secret_sha256(raw_secret: str) -> str:
    """Computes SHA-256 hex digest of a high-entropy secret or token fingerprint."""
    if not isinstance(raw_secret, str) or not raw_secret:
        raise ValueError("Non-empty secret string is required for hashing.")
    return hashlib.sha256(raw_secret.encode("utf-8")).hexdigest()


def ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_utc_iso(dt: datetime) -> str:
    """Fixed-width ISO-8601 UTC string for exact lexicographic ordering in SQLite."""
    return ensure_utc(dt).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def parse_utc_iso(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return ensure_utc(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        return ensure_utc(datetime.fromisoformat(text))
    raise ValueError(f"Unsupported timestamp value type: {type(value).__name__}")


class AuthUserRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")

    user_id: str
    email_hash: Optional[str] = None
    status: AuthUserStatus
    security_epoch: int = Field(ge=1)
    tokens_valid_after: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime
    status_reason: Optional[str] = None


class AuthMembershipRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")

    membership_id: str
    user_id: str
    tenant_id: str
    workspace_id: str
    status: MembershipStatus
    roles: List[str] = Field(default_factory=list)
    assigned_plants: List[str] = Field(default_factory=list)
    clearance_level: int = Field(default=1, ge=1, le=5)
    membership_version: int = Field(ge=1)
    created_at: datetime
    updated_at: datetime


class AuthSessionRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")

    session_id: str
    user_id: str
    tenant_id: str
    workspace_id: str
    status: SessionStatus
    auth_method: str
    issued_at: datetime
    last_seen_at: datetime
    expires_at: datetime
    idle_expires_at: datetime
    revoked_at: Optional[datetime] = None
    revoked_by: Optional[str] = None
    revocation_reason: Optional[str] = None
    client_fingerprint: Optional[str] = None
    user_security_epoch: int = Field(ge=1)
    membership_version: int = Field(ge=1)


class AuthAuditOutboxRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")

    outbox_id: int
    event_id: str
    event_type: str
    tenant_id: str
    workspace_id: str
    actor_user_id: str
    target_user_id: Optional[str] = None
    session_id: Optional[str] = None
    jti: Optional[str] = None
    payload: Dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    published_at: Optional[datetime] = None
    attempts: int = 0


class SessionValidationResult(BaseModel):
    """Result returned by AuthSessionRepository.verify_active_access()."""
    model_config = ConfigDict(extra="ignore")

    allowed: bool
    reason: AuthAccessReason
    user_id: Optional[str] = None
    tenant_id: Optional[str] = None
    workspace_id: Optional[str] = None
    session_id: Optional[str] = None
    roles: List[str] = Field(default_factory=list)
    assigned_plants: List[str] = Field(default_factory=list)
    clearance_level: int = 1
    user_security_epoch: Optional[int] = None
    membership_version: Optional[int] = None
