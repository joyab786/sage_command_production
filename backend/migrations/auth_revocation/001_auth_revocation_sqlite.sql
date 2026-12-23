-- SageCommand V3 — Persistent JWT & Session Revocation Schema (SQLite dev/test single-node only)
-- Version: 001
-- Invariant: NEVER store raw JWTs or raw refresh tokens in any table.
-- Timestamps are stored as fixed-width ISO-8601 UTC TEXT (YYYY-MM-DDTHH:MM:SS.ffffff+00:00).

CREATE TABLE IF NOT EXISTS auth_users (
    user_id            TEXT    PRIMARY KEY,
    email_hash         TEXT    NULL,
    status             TEXT    NOT NULL CHECK (status IN ('PENDING', 'ACTIVE', 'SUSPENDED', 'REVOKED')),
    security_epoch     INTEGER NOT NULL DEFAULT 1,
    tokens_valid_after TEXT    NULL,
    created_at         TEXT    NOT NULL,
    updated_at         TEXT    NOT NULL,
    status_reason      TEXT    NULL
);

CREATE TABLE IF NOT EXISTS auth_memberships (
    membership_id        TEXT    PRIMARY KEY,
    user_id              TEXT    NOT NULL REFERENCES auth_users(user_id) ON DELETE RESTRICT,
    tenant_id            TEXT    NOT NULL,
    workspace_id         TEXT    NOT NULL,
    status               TEXT    NOT NULL CHECK (status IN ('ACTIVE', 'SUSPENDED', 'REVOKED')),
    roles_json           TEXT    NOT NULL DEFAULT '[]',
    assigned_plants_json TEXT    NOT NULL DEFAULT '[]',
    clearance_level      INTEGER NOT NULL DEFAULT 1 CHECK (clearance_level BETWEEN 1 AND 5),
    membership_version   INTEGER NOT NULL DEFAULT 1,
    created_at           TEXT    NOT NULL,
    updated_at           TEXT    NOT NULL,
    UNIQUE (user_id, tenant_id, workspace_id)
);

CREATE INDEX IF NOT EXISTS idx_auth_memberships_scope
    ON auth_memberships (tenant_id, workspace_id, user_id)
    WHERE status = 'ACTIVE';

CREATE TABLE IF NOT EXISTS auth_sessions (
    session_id          TEXT    PRIMARY KEY,
    user_id             TEXT    NOT NULL REFERENCES auth_users(user_id) ON DELETE RESTRICT,
    tenant_id           TEXT    NOT NULL,
    workspace_id        TEXT    NOT NULL,
    status              TEXT    NOT NULL CHECK (status IN ('ACTIVE', 'REVOKED', 'EXPIRED')),
    auth_method         TEXT    NOT NULL,
    issued_at           TEXT    NOT NULL,
    last_seen_at        TEXT    NOT NULL,
    expires_at          TEXT    NOT NULL,
    idle_expires_at     TEXT    NOT NULL,
    revoked_at          TEXT    NULL,
    revoked_by          TEXT    NULL,
    revocation_reason   TEXT    NULL,
    client_fingerprint  TEXT    NULL,
    user_security_epoch INTEGER NOT NULL,
    membership_version  INTEGER NOT NULL,
    CHECK ((status = 'REVOKED' AND revoked_at IS NOT NULL) OR status <> 'REVOKED')
);

CREATE INDEX IF NOT EXISTS idx_auth_sessions_user_active
    ON auth_sessions (user_id, status, expires_at);

CREATE INDEX IF NOT EXISTS idx_auth_sessions_tenant_ws_active
    ON auth_sessions (tenant_id, workspace_id, user_id)
    WHERE status = 'ACTIVE';

CREATE INDEX IF NOT EXISTS idx_auth_sessions_expiry_cleanup
    ON auth_sessions (expires_at)
    WHERE status IN ('REVOKED', 'EXPIRED');

CREATE TABLE IF NOT EXISTS auth_revoked_tokens (
    jti          TEXT PRIMARY KEY,
    session_id   TEXT NOT NULL,
    user_id      TEXT NOT NULL,
    tenant_id    TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    token_exp    TEXT NOT NULL,
    retain_until TEXT NOT NULL,
    revoked_at   TEXT NOT NULL,
    revoked_by   TEXT NOT NULL,
    reason       TEXT NOT NULL,
    token_sha256 TEXT NULL CHECK (token_sha256 IS NULL OR length(token_sha256) = 64)
);

CREATE INDEX IF NOT EXISTS idx_auth_revoked_tokens_retain_until
    ON auth_revoked_tokens (retain_until);

CREATE INDEX IF NOT EXISTS idx_auth_revoked_tokens_session
    ON auth_revoked_tokens (session_id);

CREATE TABLE IF NOT EXISTS auth_refresh_tokens (
    token_id       TEXT PRIMARY KEY,
    family_id      TEXT NOT NULL,
    session_id     TEXT NOT NULL REFERENCES auth_sessions(session_id) ON DELETE CASCADE,
    token_sha256   TEXT NOT NULL UNIQUE CHECK (length(token_sha256) = 64),
    status         TEXT NOT NULL CHECK (status IN ('ACTIVE', 'ROTATED', 'REVOKED')),
    expires_at     TEXT NOT NULL,
    rotated_at     TEXT NULL,
    replaced_by_id TEXT NULL,
    created_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_auth_refresh_family
    ON auth_refresh_tokens (family_id);

CREATE INDEX IF NOT EXISTS idx_auth_refresh_cleanup
    ON auth_refresh_tokens (expires_at);

CREATE TABLE IF NOT EXISTS auth_audit_outbox (
    outbox_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id       TEXT    NOT NULL UNIQUE,
    event_type     TEXT    NOT NULL,
    tenant_id      TEXT    NOT NULL,
    workspace_id   TEXT    NOT NULL,
    actor_user_id  TEXT    NOT NULL,
    target_user_id TEXT    NULL,
    session_id     TEXT    NULL,
    jti            TEXT    NULL,
    payload_json   TEXT    NOT NULL,
    created_at     TEXT    NOT NULL,
    published_at   TEXT    NULL,
    attempts       INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_auth_audit_outbox_pending
    ON auth_audit_outbox (created_at)
    WHERE published_at IS NULL;

CREATE TABLE IF NOT EXISTS auth_issued_jti (
    jti        TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES auth_sessions(session_id) ON DELETE CASCADE,
    issued_at  TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_auth_issued_jti_expiry
    ON auth_issued_jti (expires_at);
