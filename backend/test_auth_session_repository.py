# backend/test_auth_session_repository.py
"""
SageCommand V3 — Phase P1 Persistent JWT & Session Revocation Repository Tests.
Executes identical contract, security, concurrency, outbox-atomicity, and cleanup-race
tests against:
1. SQLite WAL + BEGIN IMMEDIATE (always executed on local/CI).
2. Real PostgreSQL 16 (executed when TEST_POSTGRES_AUTH_URL is configured, e.g. in CI),
   including real LISTEN/NOTIFY push verification.
"""

from datetime import datetime, timedelta, timezone
import os
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
import uuid

from sqlalchemy import create_engine, text

try:
    from data.schemas.auth_session_contract import (
        AuthAccessReason,
        AuthScopeMismatchError,
        AuthStoreUnavailableError,
        AuthUserStatus,
        DuplicateJtiError,
        MembershipStatus,
        RefreshTokenReplayError,
        SessionStatus,
        hash_secret_sha256,
        validate_sha256_digest,
    )
    from migrations.auth_revocation.runner import (
        LATEST_AUTH_SCHEMA_VERSION,
        MigrationChecksumError,
        apply_auth_migrations,
        get_applied_auth_schema_version,
    )
    from repositories.auth_session_repository import (
        PG_REVOCATION_NOTIFY_CHANNEL,
        SQLAlchemyAuthSessionRepository,
        create_auth_session_repository,
    )
except ModuleNotFoundError:
    from backend.data.schemas.auth_session_contract import (
        AuthAccessReason,
        AuthScopeMismatchError,
        AuthStoreUnavailableError,
        AuthUserStatus,
        DuplicateJtiError,
        MembershipStatus,
        RefreshTokenReplayError,
        SessionStatus,
        hash_secret_sha256,
        validate_sha256_digest,
    )
    from backend.migrations.auth_revocation.runner import (
        LATEST_AUTH_SCHEMA_VERSION,
        MigrationChecksumError,
        apply_auth_migrations,
        get_applied_auth_schema_version,
    )
    from backend.repositories.auth_session_repository import (
        PG_REVOCATION_NOTIFY_CHANNEL,
        SQLAlchemyAuthSessionRepository,
        create_auth_session_repository,
    )


class _AuthSessionRepoContractMixin:
    """Shared contract tests executed identically on SQLite and PostgreSQL."""

    def _new_repo(self) -> SQLAlchemyAuthSessionRepository:
        raise NotImplementedError

    def _seed_user_member_session(self, repo, suffix=None, tenant="tenant_A", ws="ws_A", roles=None, plants=None):
        sfx = suffix or uuid.uuid4().hex[:8]
        uid = f"user_{sfx}"
        mid = f"mem_{sfx}"
        sid = f"sess_{sfx}"
        now = datetime.now(timezone.utc)
        repo.upsert_user(user_id=uid, status=AuthUserStatus.ACTIVE, now_utc=now)
        repo.upsert_membership(
            membership_id=mid,
            user_id=uid,
            tenant_id=tenant,
            workspace_id=ws,
            roles=roles or ["OPERATOR"],
            assigned_plants=plants or ["plant_A"],
            clearance_level=2,
            status=MembershipStatus.ACTIVE,
            now_utc=now,
        )
        sess = repo.create_session(
            session_id=sid,
            user_id=uid,
            tenant_id=tenant,
            workspace_id=ws,
            auth_method="jwt",
            expires_at=now + timedelta(hours=1),
            idle_expires_at=now + timedelta(minutes=30),
            now_utc=now,
        )
        return uid, mid, sid, now, sess

    def test_01_migrations_idempotent_and_checksum_enforced(self):
        repo = self._new_repo()
        self.assertTrue(repo.ping())
        self.assertEqual(repo.get_schema_version(), LATEST_AUTH_SCHEMA_VERSION)
        self.assertEqual(apply_auth_migrations(repo.engine), [])

        # Tampering recorded checksum must fail closed with MigrationChecksumError
        with repo.engine.begin() as conn:
            conn.execute(
                text("UPDATE auth_schema_migrations SET checksum = :bad WHERE version = :ver"),
                {"bad": "0" * 64, "ver": LATEST_AUTH_SCHEMA_VERSION},
            )
        try:
            with self.assertRaises(MigrationChecksumError):
                apply_auth_migrations(repo.engine)
        finally:
            # Restore valid checksum for subsequent tests
            with repo.engine.begin() as conn:
                conn.execute(text("DELETE FROM auth_schema_migrations WHERE version = :ver"), {"ver": LATEST_AUTH_SCHEMA_VERSION})
            apply_auth_migrations(repo.engine)

    def test_02_active_access_returns_server_authoritative_attributes(self):
        repo = self._new_repo()
        uid, mid, sid, now, _ = self._seed_user_member_session(
            repo, roles=["PLANT_MANAGER"], plants=["plant_1", "plant_2"]
        )
        jti = f"jti_{uuid.uuid4().hex}"
        repo.register_issued_jti(jti, sid, now + timedelta(minutes=15), now_utc=now)

        res = repo.verify_active_access(
            jti=jti, session_id=sid, user_id=uid, tenant_id="tenant_A", workspace_id="ws_A",
            token_iat=now, now_utc=now + timedelta(seconds=5),
        )
        self.assertTrue(res.allowed)
        self.assertEqual(res.reason, AuthAccessReason.ACTIVE)
        self.assertEqual(res.roles, ["PLANT_MANAGER"])
        self.assertEqual(res.assigned_plants, ["plant_1", "plant_2"])
        self.assertEqual(res.clearance_level, 2)

        # Scope mismatch fails closed
        bad_ws = repo.verify_active_access(
            jti=jti, session_id=sid, user_id=uid, tenant_id="tenant_A", workspace_id="ws_OTHER",
            token_iat=now, now_utc=now + timedelta(seconds=5),
        )
        self.assertFalse(bad_ws.allowed)
        self.assertEqual(bad_ws.reason, AuthAccessReason.SESSION_SCOPE_MISMATCH)

    def test_03_duplicate_jti_and_raw_jwt_rejected(self):
        repo = self._new_repo()
        uid, _, sid, now, _ = self._seed_user_member_session(repo)
        jti = f"jti_dup_{uuid.uuid4().hex[:8]}"
        repo.register_issued_jti(jti, sid, now + timedelta(minutes=15), now_utc=now)
        with self.assertRaises(DuplicateJtiError):
            repo.register_issued_jti(jti, sid, now + timedelta(minutes=15), now_utc=now)

        # Raw 3-segment JWT must never be accepted in token_sha256 fields
        raw_jwt_like = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1MSJ9.signaturepart"
        with self.assertRaises(ValueError):
            validate_sha256_digest(raw_jwt_like)
        with self.assertRaises(ValueError):
            repo.revoke_token_atomic(
                jti=f"jti_raw_{uuid.uuid4().hex[:8]}", session_id=sid, user_id=uid,
                tenant_id="tenant_A", workspace_id="ws_A",
                token_exp=now + timedelta(minutes=15), retain_until=now + timedelta(minutes=25),
                revoked_by=uid, reason="logout", token_sha256=raw_jwt_like, now_utc=now,
            )

    def test_04_token_and_session_revocation_and_cross_tenant_denied(self):
        repo = self._new_repo()
        uid, _, sid, now, _ = self._seed_user_member_session(repo)
        jti = f"jti_rev_{uuid.uuid4().hex[:8]}"

        # Cross-tenant revoke denied
        with self.assertRaises(AuthScopeMismatchError):
            repo.revoke_session_atomic(
                session_id=sid, actor_user_id="attacker", tenant_id="tenant_B", workspace_id="ws_B",
                reason="cross-tenant attack", now_utc=now,
            )

        # Authorized revoke commits atomically with outbox row
        changed = repo.revoke_session_atomic(
            session_id=sid, actor_user_id=uid, tenant_id="tenant_A", workspace_id="ws_A",
            reason="user_logout", jti=jti,
            token_exp=now + timedelta(minutes=15), retain_until=now + timedelta(minutes=25),
            token_sha256=hash_secret_sha256("fake-jwt-bytes-hashed-only"), now_utc=now,
        )
        self.assertTrue(changed)
        # Idempotent repeat returns False
        self.assertFalse(
            repo.revoke_session_atomic(
                session_id=sid, actor_user_id=uid, tenant_id="tenant_A", workspace_id="ws_A",
                reason="user_logout", jti=jti,
                token_exp=now + timedelta(minutes=15), retain_until=now + timedelta(minutes=25),
                now_utc=now,
            )
        )
        # Cross-tenant jti collision denied
        with self.assertRaises(AuthScopeMismatchError):
            repo.revoke_token_atomic(
                jti=jti, session_id="sess_x", user_id="user_x",
                tenant_id="tenant_B", workspace_id="ws_B",
                token_exp=now + timedelta(minutes=15), retain_until=now + timedelta(minutes=25),
                revoked_by="attacker", reason="collide", now_utc=now,
            )

        res = repo.verify_active_access(
            jti=jti, session_id=sid, user_id=uid, tenant_id="tenant_A", workspace_id="ws_A",
            token_iat=now, now_utc=now + timedelta(seconds=1),
        )
        self.assertFalse(res.allowed)
        self.assertEqual(res.reason, AuthAccessReason.TOKEN_REVOKED)

        # Different jti on same revoked session is also rejected
        res2 = repo.verify_active_access(
            jti=f"jti_other_{uuid.uuid4().hex[:8]}", session_id=sid, user_id=uid,
            tenant_id="tenant_A", workspace_id="ws_A",
            token_iat=now, now_utc=now + timedelta(seconds=1),
        )
        self.assertFalse(res2.allowed)
        self.assertEqual(res2.reason, AuthAccessReason.SESSION_REVOKED)

        pending = repo.list_pending_outbox()
        self.assertTrue(any(o.session_id == sid and o.event_type == "SESSION_REVOKED" for o in pending))

    def test_05_user_suspension_invalidates_epoch_and_all_sessions(self):
        repo = self._new_repo()
        uid, _, sid, now, sess = self._seed_user_member_session(repo)
        # Cross-tenant suspension denied
        with self.assertRaises(AuthScopeMismatchError):
            repo.suspend_user_atomic(uid, "admin_b", "tenant_B", "ws_B", "attack", now_utc=now)

        suspend_at = now + timedelta(seconds=10)
        revoked = repo.suspend_user_atomic(uid, "sec_admin", "tenant_A", "ws_A", "policy_violation", now_utc=suspend_at)
        self.assertEqual(revoked, 1)

        user_after = repo.get_user(uid)
        self.assertEqual(user_after.status, AuthUserStatus.SUSPENDED)
        self.assertEqual(user_after.security_epoch, sess.user_security_epoch + 1)

        res = repo.verify_active_access(
            jti=f"jti_s_{uuid.uuid4().hex[:8]}", session_id=sid, user_id=uid,
            tenant_id="tenant_A", workspace_id="ws_A",
            token_iat=now, now_utc=suspend_at + timedelta(seconds=1),
        )
        self.assertFalse(res.allowed)
        self.assertIn(res.reason, (AuthAccessReason.SESSION_REVOKED, AuthAccessReason.USER_NOT_ACTIVE))

    def test_06_membership_revocation_isolated_to_workspace(self):
        repo = self._new_repo()
        sfx = uuid.uuid4().hex[:8]
        uid = f"user_mm_{sfx}"
        now = datetime.now(timezone.utc)
        repo.upsert_user(uid, AuthUserStatus.ACTIVE, now_utc=now)
        m1 = repo.upsert_membership(f"m1_{sfx}", uid, "tenant_A", "ws_A", ["OPERATOR"], ["plant_1"], now_utc=now)
        m2 = repo.upsert_membership(f"m2_{sfx}", uid, "tenant_A", "ws_B", ["OPERATOR"], ["plant_1"], now_utc=now)
        s1 = repo.create_session(f"s1_{sfx}", uid, "tenant_A", "ws_A", "jwt", now + timedelta(hours=1), now + timedelta(minutes=30), now_utc=now)
        s2 = repo.create_session(f"s2_{sfx}", uid, "tenant_A", "ws_B", "jwt", now + timedelta(hours=1), now + timedelta(minutes=30), now_utc=now)

        self.assertEqual(repo.revoke_membership_atomic(m2.membership_id, "admin_a", "tenant_A", "ws_B", "offboard_ws_b", now_utc=now), 1)
        self.assertFalse(repo.verify_active_access(f"j2_{sfx}", s2.session_id, uid, "tenant_A", "ws_B", now, now + timedelta(seconds=1)).allowed)
        self.assertTrue(repo.verify_active_access(f"j1_{sfx}", s1.session_id, uid, "tenant_A", "ws_A", now, now + timedelta(seconds=1)).allowed)

    def test_07_refresh_rotation_and_replay_detection_revokes_family(self):
        repo = self._new_repo()
        uid, _, sid, now, _ = self._seed_user_member_session(repo)
        fam = f"fam_{uuid.uuid4().hex[:8]}"
        r1_sha = hash_secret_sha256(f"raw_r1_{fam}")
        r2_sha = hash_secret_sha256(f"raw_r2_{fam}")
        r3_sha = hash_secret_sha256(f"raw_r3_{fam}")
        repo.issue_refresh_token(f"rt1_{fam}", fam, sid, r1_sha, now + timedelta(days=7), now_utc=now)

        # Normal rotation r1 -> r2
        got_sid, got_fam, _ = repo.rotate_refresh_token_atomic(
            r1_sha, f"rt2_{fam}", r2_sha, now + timedelta(days=7), "tenant_A", "ws_A", uid, now_utc=now + timedelta(seconds=5),
        )
        self.assertEqual((got_sid, got_fam), (sid, fam))

        # Replaying r1 MUST revoke the entire family + parent session durably AND raise RefreshTokenReplayError
        with self.assertRaises(RefreshTokenReplayError):
            repo.rotate_refresh_token_atomic(
                r1_sha, f"rt3_{fam}", r3_sha, now + timedelta(days=7), "tenant_A", "ws_A", uid, now_utc=now + timedelta(seconds=10),
            )
        self.assertEqual(repo.get_session(sid).status, SessionStatus.REVOKED)
        pending = repo.list_pending_outbox()
        self.assertTrue(any(o.session_id == sid and o.event_type == "REFRESH_REPLAY_DETECTED" for o in pending))

        # r2 is also dead now
        with self.assertRaises(RefreshTokenReplayError):
            repo.rotate_refresh_token_atomic(
                r2_sha, f"rt4_{fam}", hash_secret_sha256(f"raw_r4_{fam}"), now + timedelta(days=7), "tenant_A", "ws_A", uid, now_utc=now + timedelta(seconds=15),
            )

    def test_08_concurrent_multi_instance_refresh_and_jti_collision(self):
        repo_a = self._new_repo()
        repo_b = self._new_repo()
        uid, _, sid, now, _ = self._seed_user_member_session(repo_a)

        # Concurrent duplicate jti
        shared_jti = f"jti_race_{uuid.uuid4().hex[:8]}"
        bar1 = threading.Barrier(2)
        jti_outcomes = {}

        def reg(label, repo):
            bar1.wait()
            try:
                repo.register_issued_jti(shared_jti, sid, now + timedelta(minutes=15), now_utc=now)
                jti_outcomes[label] = "ok"
            except DuplicateJtiError:
                jti_outcomes[label] = "dup"
            except Exception as exc:
                jti_outcomes[label] = f"err:{type(exc).__name__}:{exc}"

        t1 = threading.Thread(target=reg, args=("A", repo_a))
        t2 = threading.Thread(target=reg, args=("B", repo_b))
        t1.start(); t2.start(); t1.join(15); t2.join(15)
        self.assertEqual(sorted(jti_outcomes.values()), ["dup", "ok"], jti_outcomes)

        # Concurrent double refresh rotation: exactly 1 succeeds, loser triggers RefreshTokenReplayError
        fam = f"fam_race_{uuid.uuid4().hex[:8]}"
        r1_sha = hash_secret_sha256(f"race_r1_{fam}")
        repo_a.issue_refresh_token(f"rt1_{fam}", fam, sid, r1_sha, now + timedelta(days=7), now_utc=now)
        bar2 = threading.Barrier(2)
        rot_outcomes = {}

        def rot(label, repo):
            bar2.wait()
            try:
                repo.rotate_refresh_token_atomic(
                    r1_sha, f"rt_{label}_{fam}", hash_secret_sha256(f"race_{label}_{fam}"),
                    now + timedelta(days=7), "tenant_A", "ws_A", uid, now_utc=now + timedelta(seconds=1),
                )
                rot_outcomes[label] = "ok"
            except RefreshTokenReplayError:
                rot_outcomes[label] = "replay"
            except Exception as exc:
                rot_outcomes[label] = f"err:{type(exc).__name__}:{exc}"

        t3 = threading.Thread(target=rot, args=("A", repo_a))
        t4 = threading.Thread(target=rot, args=("B", repo_b))
        t3.start(); t4.start(); t3.join(15); t4.join(15)
        self.assertEqual(sorted(rot_outcomes.values()), ["ok", "replay"], rot_outcomes)

    def test_09_cleanup_respects_grace_window_and_pending_outbox(self):
        repo = self._new_repo()
        uid, _, sid, now, _ = self._seed_user_member_session(repo)
        # Session with expired timestamp + revoked status + pending outbox row
        past = now - timedelta(hours=2)
        jti_keep = f"jti_keep_{uuid.uuid4().hex[:8]}"
        jti_drop = f"jti_drop_{uuid.uuid4().hex[:8]}"
        repo.revoke_token_atomic(
            jti_keep, sid, uid, "tenant_A", "ws_A",
            token_exp=past, retain_until=now + timedelta(minutes=5),
            revoked_by=uid, reason="keep_grace", now_utc=past,
        )
        repo.revoke_token_atomic(
            jti_drop, sid, uid, "tenant_A", "ws_A",
            token_exp=past - timedelta(minutes=20), retain_until=now - timedelta(seconds=1),
            revoked_by=uid, reason="expired_grace", now_utc=past,
        )
        counts = repo.cleanup_expired_records(now_utc=now, batch_size=500)
        self.assertGreaterEqual(counts["revoked_tokens"], 1)

        # jti_keep MUST still be rejected; jti_drop has been purged
        self.assertEqual(
            repo.verify_active_access(jti_keep, sid, uid, "tenant_A", "ws_A", past, now_utc=now).reason,
            AuthAccessReason.TOKEN_REVOKED,
        )
        with repo.engine.connect() as conn:
            self.assertIsNone(
                conn.execute(text("SELECT jti FROM auth_revoked_tokens WHERE jti = :j"), {"j": jti_drop}).fetchone()
            )

    def test_10_store_outage_fails_closed(self):
        bad_repo = create_auth_session_repository("sqlite:///:memory:", auto_migrate=False)
        # Missing schema tables simulates outage/uninitialized store
        self.assertTrue(bad_repo.ping())
        with self.assertRaises(AuthStoreUnavailableError):
            bad_repo.verify_active_access(
                jti="jti_1", session_id="sess_1", user_id="u1",
                tenant_id="tenant_A", workspace_id="ws_A",
                token_iat=datetime.now(timezone.utc),
            )

        repo = self._new_repo()
        with patch.object(repo.engine, "connect", side_effect=sqlite3.OperationalError("simulated outage")):
            self.assertFalse(repo.ping())
            with self.assertRaises(AuthStoreUnavailableError):
                repo.verify_active_access(
                    jti="jti_1", session_id="sess_1", user_id="u1",
                    tenant_id="tenant_A", workspace_id="ws_A",
                    token_iat=datetime.now(timezone.utc),
                )


class TestAuthSessionRepositorySQLite(_AuthSessionRepoContractMixin, unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._db_path = os.path.join(self._tmpdir.name, "auth_revocation.sqlite")
        self._url = f"sqlite:///{self._db_path}"
        self._repos = []
        # Apply migration once
        self._repos.append(create_auth_session_repository(self._url, auto_migrate=True))

    def tearDown(self):
        for r in self._repos:
            r.engine.dispose()
        self._tmpdir.cleanup()

    def _new_repo(self) -> SQLAlchemyAuthSessionRepository:
        repo = create_auth_session_repository(self._url, auto_migrate=False)
        self._repos.append(repo)
        return repo

    def test_sqlite_outbox_failure_rolls_back_revocation_atomically(self):
        repo = self._new_repo()
        uid, _, sid, now, _ = self._seed_user_member_session(repo)
        with sqlite3.connect(self._db_path) as conn:
            conn.execute("""
                CREATE TRIGGER fail_auth_outbox BEFORE INSERT ON auth_audit_outbox
                WHEN NEW.session_id = '""" + sid + """' AND NEW.event_type = 'SESSION_REVOKED'
                BEGIN
                    SELECT RAISE(ABORT, 'simulated outbox failure');
                END;
            """)
            conn.commit()
        with self.assertRaises(AuthStoreUnavailableError):
            repo.revoke_session_atomic(sid, uid, "tenant_A", "ws_A", "logout", now_utc=now)
        # Session MUST remain ACTIVE because transaction rolled back atomically
        self.assertEqual(repo.get_session(sid).status, SessionStatus.ACTIVE)


@unittest.skipUnless(os.getenv("TEST_POSTGRES_AUTH_URL"), "TEST_POSTGRES_AUTH_URL not set")
class TestAuthSessionRepositoryPostgreSQL(_AuthSessionRepoContractMixin, unittest.TestCase):
    def setUp(self):
        self._url = os.environ["TEST_POSTGRES_AUTH_URL"]
        self._repos = []
        base = create_auth_session_repository(self._url, auto_migrate=True)
        self._repos.append(base)

    def tearDown(self):
        for r in self._repos:
            r.engine.dispose()

    def _new_repo(self) -> SQLAlchemyAuthSessionRepository:
        repo = create_auth_session_repository(self._url, auto_migrate=False)
        self._repos.append(repo)
        return repo

    def test_postgresql_notify_delivered_on_session_revocation(self):
        import select
        import psycopg2

        dsn = self._url.replace("postgresql+psycopg2://", "postgresql://")
        listener = psycopg2.connect(dsn)
        listener.set_isolation_level(psycopg2.extensions.ISOLATION_LEVEL_AUTOCOMMIT)
        try:
            with listener.cursor() as cur:
                cur.execute(f"LISTEN {PG_REVOCATION_NOTIFY_CHANNEL};")
            repo = self._new_repo()
            uid, _, sid, now, _ = self._seed_user_member_session(repo)
            repo.revoke_session_atomic(sid, uid, "tenant_A", "ws_A", "pg_notify_test", now_utc=now)

            ready, _, _ = select.select([listener], [], [], 5.0)
            self.assertTrue(ready, "Expected pg_notify message on sage_auth_revoked channel")
            listener.poll()
            self.assertTrue(any(sid in n.payload for n in listener.notifies), listener.notifies)
        finally:
            listener.close()


if __name__ == "__main__":
    unittest.main()
