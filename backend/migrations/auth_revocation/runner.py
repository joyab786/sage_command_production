# backend/migrations/auth_revocation/runner.py
"""
SageCommand V3 — Forward-Only Auth Revocation Schema Migration Runner.
Supports PostgreSQL (canonical multi-node production) and SQLite (single-node dev/test).
Verifies SHA-256 checksums of already-applied migrations to detect tampering/drift.
"""

import hashlib
import os
from datetime import datetime, timezone
from typing import List, Tuple, Optional

from sqlalchemy import text
from sqlalchemy.engine import Engine

MIGRATIONS_DIR = os.path.dirname(os.path.abspath(__file__))

# Ordered list of (version, postgresql_filename, sqlite_filename)
MIGRATIONS: List[Tuple[str, str, str]] = [
    ("001", "001_auth_revocation_postgresql.sql", "001_auth_revocation_sqlite.sql"),
]

LATEST_AUTH_SCHEMA_VERSION = MIGRATIONS[-1][0]


class MigrationChecksumError(RuntimeError):
    """Raised when an applied migration file's SHA-256 checksum no longer matches."""


def _split_sql_statements(sql_text: str) -> List[str]:
    """Splits a plain SQL migration script into individual non-empty statements."""
    lines = []
    for line in sql_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        lines.append(line)
    cleaned = "\n".join(lines)
    return [stmt.strip() for stmt in cleaned.split(";") if stmt.strip()]


# Compute SHA-256 of raw migration file so any post-apply edit (even to comments) triggers MigrationChecksumError.
def _load_migration(filename: str) -> Tuple[str, str]:
    path = os.path.join(MIGRATIONS_DIR, filename)
    with open(path, "r", encoding="utf-8") as fh:
        content = fh.read()
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return content, digest


def _ensure_migrations_table(conn, dialect: str) -> None:
    if dialect == "postgresql":
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS auth_schema_migrations (
                version    TEXT        PRIMARY KEY,
                checksum   CHAR(64)    NOT NULL,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """))
    elif dialect == "sqlite":
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS auth_schema_migrations (
                version    TEXT PRIMARY KEY,
                checksum   TEXT NOT NULL,
                applied_at TEXT NOT NULL
            )
        """))
    else:
        raise ValueError(f"Unsupported database dialect for auth migrations: '{dialect}'.")


def apply_auth_migrations(engine: Engine) -> List[str]:
    """Applies pending forward-only auth revocation migrations atomically.

    Returns the list of migration versions newly applied during this call.
    Raises MigrationChecksumError if an already-applied migration was tampered with.
    """
    dialect = engine.dialect.name
    if dialect not in ("postgresql", "sqlite"):
        raise ValueError(f"Unsupported database dialect for auth migrations: '{dialect}'.")

    newly_applied: List[str] = []

    # SQLite uses BEGIN IMMEDIATE + WAL to serialize concurrent migrators against the same file.
    if dialect == "sqlite":
        raw_conn = engine.raw_connection()
        prev_isolation = raw_conn.isolation_level
        try:
            raw_conn.isolation_level = None
            cur = raw_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=15000")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("BEGIN IMMEDIATE")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS auth_schema_migrations (
                    version    TEXT PRIMARY KEY,
                    checksum   TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                )
            """)
            applied = {
                row[0]: row[1]
                for row in cur.execute("SELECT version, checksum FROM auth_schema_migrations").fetchall()
            }
            for version, _pg_file, sq_file in MIGRATIONS:
                sql_text, checksum = _load_migration(sq_file)
                if version in applied:
                    if applied[version] != checksum:
                        raise MigrationChecksumError(
                            f"Auth migration '{version}' checksum mismatch: "
                            f"db={applied[version]} file={checksum}."
                        )
                    continue
                for stmt in _split_sql_statements(sql_text):
                    cur.execute(stmt)
                now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")
                cur.execute(
                    "INSERT INTO auth_schema_migrations (version, checksum, applied_at) VALUES (?, ?, ?)",
                    (version, checksum, now_iso),
                )
                newly_applied.append(version)
            cur.execute("COMMIT")
        except Exception:
            try:
                raw_conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            try:
                raw_conn.isolation_level = prev_isolation
            except Exception:
                pass
            raw_conn.close()
        return newly_applied

    # PostgreSQL: single atomic transactional DDL block + advisory lock (prevents multi-pod startup races).
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(739104215)"))
        _ensure_migrations_table(conn, dialect)
        rows = conn.execute(text("SELECT version, checksum FROM auth_schema_migrations")).fetchall()
        applied = {row[0]: row[1] for row in rows}
        for version, pg_file, _sq_file in MIGRATIONS:
            sql_text, checksum = _load_migration(pg_file)
            if version in applied:
                if applied[version] != checksum:
                    raise MigrationChecksumError(
                        f"Auth migration '{version}' checksum mismatch: "
                        f"db={applied[version]} file={checksum}."
                    )
                continue
            for stmt in _split_sql_statements(sql_text):
                conn.execute(text(stmt))
            conn.execute(
                text(
                    "INSERT INTO auth_schema_migrations (version, checksum) "
                    "VALUES (:version, :checksum)"
                ),
                {"version": version, "checksum": checksum},
            )
            newly_applied.append(version)
    return newly_applied


def get_applied_auth_schema_version(engine: Engine) -> Optional[str]:
    """Returns the highest applied auth schema migration version, or None if uninitialized."""
    dialect = engine.dialect.name
    with engine.connect() as conn:
        if dialect == "postgresql":
            exists = conn.execute(
                text("SELECT to_regclass('public.auth_schema_migrations')")
            ).scalar()
            if not exists:
                return None
        elif dialect == "sqlite":
            exists = conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table' AND name='auth_schema_migrations'")
            ).scalar()
            if not exists:
                return None
        else:
            raise ValueError(f"Unsupported database dialect: '{dialect}'.")
        return conn.execute(text("SELECT MAX(version) FROM auth_schema_migrations")).scalar()
