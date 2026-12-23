-- SageCommand V3 — Persistent JWT & Session Revocation Schema (PostgreSQL)
-- Version: 001
-- Invariant: NEVER store raw JWTs or raw refresh tokens in any table.

CREATE TABLE IF NOT EXISTS auth_users (
    user_id            TEXT        PRIMARY KEY,
    email_hash         TEXT        NULL,
    status             TEXT        NOT NULL CHECK (status IN ('PENDING', 'ACTIVE', 'SUSPENDED', 'REVOKED')),
    security_epoch     BIGINT      NOT NULL DEFAULT 1,
    tokens_valid_after TIMESTAMPTZ NULL,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    status_reason      TEXT        NULL
);

CREATE TABLE IF NOT EXISTS auth_memberships (
    membership_id        TEXT        PRIMARY KEY,
    user_id              TEXT        NOT NULL REFERENCES auth_users(user_id) ON DELETE RESTRICT,
    tenant_id            TEXT        NOT NULL,
    workspace_id         TEXT        NOT NULL,
    status               TEXT        NOT NULL CHECK (status IN ('ACTIVE', 'SUSPENDED', 'REVOKED')),
    roles_json           JSONB       NOT NULL DEFAULT '[]'::jsonb,
    assigned_plants_json JSONB       NOT NULL DEFAULT '[]'::jsonb,
    clearance_level      SMALLINT    NOT NULL DEFAULT 1 CHECK (clearance_level BETWEEN 1 AND 5),
    membership_version   BIGINT      NOT NULL DEFAULT 1,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (user_id, tenant_id, workspace_id)
);

CREATE INDEX IF NOT EXISTS idx_auth_memberships_scope
    ON auth_memberships (tenant_id, workspace_id, user_id)
    WHERE status = 'ACTIVE';

CREATE TABLE IF NOT EXISTS auth_sessions (
    session_id          TEXT        PRIMARY KEY,
    user_id             TEXT        NOT NULL REFERENCES auth_users(user_id) ON DELETE RESTRICT,
    tenant_id           TEXT        NOT NULL,
    workspace_id        TEXT        NOT NULL,
    status              TEXT        NOT NULL CHECK (status IN ('ACTIVE', 'REVOKED', 'EXPIRED')),
    auth_method         TEXT        NOT NULL,
    issued_at           TIMESTAMPTZ NOT NULL,
    last_seen_at        TIMESTAMPTZ NOT NULL,
    expires_at          TIMESTAMPTZ NOT NULL,
    idle_expires_at     TIMESTAMPTZ NOT NULL,
    revoked_at          TIMESTAMPTZ NULL,
    revoked_by          TEXT        NULL,
    revocation_reason   TEXT        NULL,
    client_fingerprint  TEXT        NULL,
    user_security_epoch BIGINT      NOT NULL,
    membership_version  BIGINT      NOT NULL,
    CONSTRAINT chk_session_revoked_fields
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
    jti          TEXT        PRIMARY KEY,
    session_id   TEXT        NOT NULL,
    user_id      TEXT        NOT NULL,
    tenant_id    TEXT        NOT NULL,
    workspace_id TEXT        NOT NULL,
    token_exp    TIMESTAMPTZ NOT NULL,
    retain_until TIMESTAMPTZ NOT NULL,
    revoked_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    revoked_by   TEXT        NOT NULL,
    reason       TEXT        NOT NULL,
    token_sha256 CHAR(64)    NULL
);

CREATE INDEX IF NOT EXISTS idx_auth_revoked_tokens_retain_until
    ON auth_revoked_tokens (retain_until);

CREATE INDEX IF NOT EXISTS idx_auth_revoked_tokens_session
    ON auth_revoked_tokens (session_id);

CREATE TABLE IF NOT EXISTS auth_refresh_tokens (
    token_id       TEXT        PRIMARY KEY,
    family_id      TEXT        NOT NULL,
    session_id     TEXT        NOT NULL REFERENCES auth_sessions(session_id) ON DELETE CASCADE,
    token_sha256   CHAR(64)    NOT NULL UNIQUE,
    status         TEXT        NOT NULL CHECK (status IN ('ACTIVE', 'ROTATED', 'REVOKED')),
    expires_at     TIMESTAMPTZ NOT NULL,
    rotated_at     TIMESTAMPTZ NULL,
    replaced_by_id TEXT        NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_auth_refresh_family
    ON auth_refresh_tokens (family_id);

CREATE INDEX IF NOT EXISTS idx_auth_refresh_cleanup
    ON auth_refresh_tokens (expires_at);

CREATE TABLE IF NOT EXISTS auth_audit_outbox (
    outbox_id      BIGSERIAL   PRIMARY KEY,
    event_id       TEXT        NOT NULL UNIQUE,
    event_type     TEXT        NOT NULL,
    tenant_id      TEXT        NOT NULL,
    workspace_id   TEXT        NOT NULL,
    actor_user_id  TEXT        NOT NULL,
    target_user_id TEXT        NULL,
    session_id     TEXT        NULL,
    jti            TEXT        NULL,
    payload_json   JSONB       NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    published_at   TIMESTAMPTZ NULL,
    attempts       INTEGER     NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_auth_audit_outbox_pending
    ON auth_audit_outbox (created_at)
    WHERE published_at IS NULL;

CREATE TABLE IF NOT EXISTS auth_issued_jti (
    jti        TEXT        PRIMARY KEY,
    session_id TEXT        NOT NULL REFERENCES auth_sessions(session_id) ON DELETE CASCADE,
    issued_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_auth_issued_jti_expiry
    ON auth_issued_jti (expires_at);
