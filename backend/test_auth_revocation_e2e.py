# backend/test_auth_revocation_e2e.py
"""
SageCommand V3 — End-to-End Persistent JWT & Session Revocation Test Suite (Phases P2–P6).
Covers:
- BoundedPositiveCache TTL=0 disabled, clamping, eviction, clear on reconnect
- Outbox drainer to AuditLedgerService (idempotent & retry-safe)
- Production boot guards 9–11 (missing DB URL, SQLite in cluster mode, cache/leeway/grace/TTL bounds, DB health/schema)
- Mandatory production JWT claims (jti, iat, nbf, sid, max TTL)
- Full /api/v3/auth HTTP flow (session exchange, HttpOnly cookies, CSRF double-submit, logout, refresh replay, session list/revoke, cross-tenant denial, user suspension, membership revocation)
- Server-authoritative override of JWT roles/plants/clearance/status
- Store outage fail-closed (503 AUTH_REVOCATION_STORE_UNAVAILABLE) + /health/live vs /health/ready
- WebSocket hardening (?token= rejected in prod, mid-session revocation disconnects, outage closes 1011)
- Static frontend guard confirming removal of hardcoded bearer token & URL session_id leak
"""

from datetime import datetime, timedelta, timezone
import os
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
import jwt

try:
    import server as server_mod
    from server import app
    from core import auth as auth_mod
    from core.auth import JWTAuthenticationProvider, verify_production_boot_guards
    from data.schemas.auth_session_contract import (
        AuthAccessReason,
        AuthStoreUnavailableError,
        AuthUserStatus,
        MembershipStatus,
        SessionValidationResult,
    )
    from migrations.auth_revocation.runner import LATEST_AUTH_SCHEMA_VERSION
    from services import auth_session_service as auth_svc_mod
    from services.auth_session_service import (
        ACCESS_COOKIE_NAME,
        CSRF_COOKIE_NAME,
        CSRF_HEADER_NAME,
        REFRESH_COOKIE_NAME,
        AuthSessionService,
        BoundedPositiveCache,
    )
    from api import auth_routes, websocket as ws_mod
    from auth_test_support import create_temp_auth_service, seed_active_session_from_claims
except ModuleNotFoundError:
    from backend import server as server_mod
    from backend.server import app
    from backend.core import auth as auth_mod
    from backend.core.auth import JWTAuthenticationProvider, verify_production_boot_guards
    from backend.data.schemas.auth_session_contract import (
        AuthAccessReason,
        AuthStoreUnavailableError,
        AuthUserStatus,
        MembershipStatus,
        SessionValidationResult,
    )
    from backend.migrations.auth_revocation.runner import LATEST_AUTH_SCHEMA_VERSION
    from backend.services import auth_session_service as auth_svc_mod
    from backend.services.auth_session_service import (
        ACCESS_COOKIE_NAME,
        CSRF_COOKIE_NAME,
        CSRF_HEADER_NAME,
        REFRESH_COOKIE_NAME,
        AuthSessionService,
        BoundedPositiveCache,
    )
    from backend.api import auth_routes, websocket as ws_mod
    from backend.auth_test_support import create_temp_auth_service, seed_active_session_from_claims

TEST_SECRET = "e2e_auth_revocation_secret_key_min_32_bytes_123456"
TEST_ISSUER = "https://auth.sagecommand.e2e"
TEST_AUDIENCE = "sagecommand_api_e2e"


def _prod_jwt(overrides=None, drop_claims=None):
    now = int(time.time())
    claims = {
        "sub": "user_e2e_1",
        "jti": f"jti_{uuid.uuid4().hex}",
        "sid": f"sess_{uuid.uuid4().hex[:12]}",
        "session_id": f"sess_{uuid.uuid4().hex[:12]}",
        "tenant_id": "tenant_A",
        "workspace_id": "ws_A",
        "roles": ["VIEWER"],
        "assigned_plants": ["plant_A"],
        "clearance_level": 1,
        "status": "ACTIVE",
        "iss": TEST_ISSUER,
        "aud": TEST_AUDIENCE,
        "iat": now,
        "nbf": now,
        "exp": now + 600,
    }
    claims["sid"] = claims["session_id"]
    if overrides:
        claims.update(overrides)
        if "session_id" in overrides and "sid" not in overrides:
            claims["sid"] = overrides["session_id"]
    if drop_claims:
        for k in drop_claims:
            claims.pop(k, None)
    return jwt.encode(claims, TEST_SECRET, algorithm="HS256"), claims


class TestBoundedCacheAndOutbox(unittest.TestCase):
    def test_cache_disabled_by_default_and_clamped(self):
        c0 = BoundedPositiveCache(ttl_seconds=0)
        res = SessionValidationResult(allowed=True, reason=AuthAccessReason.ACTIVE, user_id="u1")
        c0.set(("j1", "s1", "u1", "t1", "w1"), res)
        self.assertIsNone(c0.get(("j1", "s1", "u1", "t1", "w1")))

        c_hi = BoundedPositiveCache(ttl_seconds=999, maxsize=2)
        self.assertEqual(c_hi.ttl_seconds, 5)
        c_hi.set(("j1", "s1", "u1", "t1", "w1"), res)
        c_hi.set(("j2", "s2", "u2", "t1", "w1"), res)
        c_hi.set(("j3", "s3", "u3", "t1", "w1"), res)
        self.assertIsNone(c_hi.get(("j1", "s1", "u1", "t1", "w1")))
        self.assertIsNotNone(c_hi.get(("j3", "s3", "u3", "t1", "w1")))
        self.assertEqual(c_hi.evict_by_event("session", "s3"), 1)
        self.assertIsNone(c_hi.get(("j3", "s3", "u3", "t1", "w1")))

    def test_outbox_drainer_publishes_and_retries_on_failure(self):
        svc, tmpdir = create_temp_auth_service()
        try:
            now = datetime.now(timezone.utc)
            svc.repository.upsert_user("u_ob", AuthUserStatus.ACTIVE, now_utc=now)
            svc.repository.upsert_membership("m_ob", "u_ob", "t1", "w1", ["VIEWER"], ["p1"], now_utc=now)
            svc.repository.create_session("s_ob", "u_ob", "t1", "w1", "jwt", now + timedelta(hours=1), now + timedelta(minutes=30), now_utc=now)
            svc.logout("s_ob", "u_ob", "t1", "w1", now_utc=now)

            # Simulate transient ledger outage -> attempts incremented, remains unpublished
            with patch.object(auth_svc_mod.audit_ledger, "record_security_event_bridge", side_effect=RuntimeError("ledger down")):
                self.assertEqual(svc.drain_outbox_once(), 0)
            pending = svc.repository.list_pending_outbox()
            self.assertGreaterEqual(len(pending), 1)
            self.assertGreaterEqual(pending[0].attempts, 1)

            # When ledger recovers, outbox drains cleanly
            with patch.object(auth_svc_mod.audit_ledger, "record_security_event_bridge") as mock_bridge:
                drained = svc.drain_outbox_once()
            self.assertEqual(drained, len(pending))
            self.assertEqual(mock_bridge.call_count, len(pending))
            self.assertEqual(svc.repository.list_pending_outbox(), [])
        finally:
            svc.repository.engine.dispose()
            if tmpdir:
                tmpdir.cleanup()


class TestAuthRevocationE2E(unittest.TestCase):
    def setUp(self):
        self.auth_svc, self.tmpdir = create_temp_auth_service(os.getenv("TEST_POSTGRES_AUTH_URL") or None)
        self.client = TestClient(app, base_url="https://testserver")
        self.patchers = [
            patch.object(auth_mod, "IS_PRODUCTION", True),
            patch.object(auth_mod, "SAGE_AUTH_ENABLED", True),
            patch.object(auth_mod, "SAGE_AUTH_PROVIDER", "jwt"),
            patch.object(auth_mod, "SAGE_SECRET_KEY", TEST_SECRET),
            patch.object(auth_mod, "SAGE_AUTH_ISSUER", TEST_ISSUER),
            patch.object(auth_mod, "SAGE_AUTH_AUDIENCE", TEST_AUDIENCE),
            patch.object(auth_mod, "SAGE_JWT_ALGORITHMS", ["HS256"]),
            patch.object(auth_mod, "SAGE_DEBUG", False),
            patch.object(auth_mod, "SAGE_ALLOWED_ORIGINS", ["https://app.sagecommand.io"]),
            patch.object(auth_mod, "SAGE_AUTH_REVOCATION_DB_URL", "postgresql+psycopg2://postgres@127.0.0.1/sage_auth_ci"),
            patch.object(auth_mod, "SAGE_AUTH_CLUSTER_MODE", True),
            patch.object(auth_mod, "auth_session_service", self.auth_svc),
            patch.object(auth_routes, "auth_session_service", self.auth_svc),
            patch.object(ws_mod, "auth_session_service", self.auth_svc),
            patch.object(server_mod, "auth_session_service", self.auth_svc),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self):
        for p in reversed(self.patchers):
            p.stop()
        self.auth_svc.repository.engine.dispose()
        if self.tmpdir:
            self.tmpdir.cleanup()

    def _seed_user_and_issue(self, user_id, tenant="tenant_A", ws="ws_A", roles=None, plants=None, clearance=1):
        now = datetime.now(timezone.utc)
        self.auth_svc.repository.upsert_user(user_id, AuthUserStatus.ACTIVE, now_utc=now)
        mem = self.auth_svc.repository.upsert_membership(
            f"mem_{uuid.uuid4().hex[:10]}", user_id, tenant, ws,
            roles=roles or ["VIEWER"], assigned_plants=plants or ["plant_A"],
            clearance_level=clearance, status=MembershipStatus.ACTIVE, now_utc=now,
        )
        tokens = self.auth_svc.issue_session_tokens(
            user_id=user_id, tenant_id=tenant, workspace_id=ws,
            secret_key=TEST_SECRET, issuer=TEST_ISSUER, audience=TEST_AUDIENCE,
            now_utc=now,
        )
        return tokens, mem

    def test_boot_guards_steps_9_to_11(self):
        # Happy path passes all 11 checks
        verify_production_boot_guards()

        bad_cases = [
            {"SAGE_AUTH_REVOCATION_DB_URL": ""},
            {"SAGE_AUTH_REVOCATION_DB_URL": "sqlite:///local.sqlite", "SAGE_AUTH_CLUSTER_MODE": True},
            {"SAGE_AUTH_CACHE_TTL_SECONDS": 6},
            {"SAGE_JWT_LEEWAY_SECONDS": 31},
            {"SAGE_AUTH_CLOCK_SKEW_GRACE_SECONDS": 10},
            {"SAGE_JWT_MAX_TTL_SECONDS": 7200},
        ]
        for overrides in bad_cases:
            with patch.multiple(auth_mod, **overrides):
                with self.assertRaises(RuntimeError):
                    verify_production_boot_guards()

        with patch.object(self.auth_svc, "ping", return_value=False):
            with self.assertRaises(RuntimeError):
                verify_production_boot_guards()

        with patch.object(self.auth_svc, "get_schema_version", return_value="000"):
            with self.assertRaises(RuntimeError):
                verify_production_boot_guards()

    def test_production_jwt_requires_jti_iat_nbf_sid_and_bounded_ttl(self):
        provider = JWTAuthenticationProvider()
        for missing in ("jti", "iat", "nbf", "session_id"):
            drop = [missing] if missing != "session_id" else ["session_id", "sid"]
            tok, _ = _prod_jwt(drop_claims=drop)
            with self.assertRaises(HTTPException) as ctx:
                provider.authenticate_token(tok)
            self.assertEqual(ctx.exception.status_code, 401, f"Missing {missing} must be 401")

        # Oversized TTL (> 900s) rejected
        now = int(time.time())
        long_tok, _ = _prod_jwt({"iat": now, "nbf": now, "exp": now + 3600})
        with self.assertRaises(HTTPException) as ctx:
            provider.authenticate_token(long_tok)
        self.assertEqual(ctx.exception.status_code, 401)

    def test_exchange_cookies_csrf_logout_and_stolen_jwt_blocked(self):
        # Seed active user/membership (simulating known IdP user)
        uid = f"u_ex_{uuid.uuid4().hex[:8]}"
        now = datetime.now(timezone.utc)
        self.auth_svc.repository.upsert_user(uid, AuthUserStatus.ACTIVE, now_utc=now)
        self.auth_svc.repository.upsert_membership(f"m_{uid}", uid, "tenant_A", "ws_A", ["VIEWER"], ["plant_A"], now_utc=now)

        idp_tok, _ = _prod_jwt({"sub": uid})
        r_ex = self.client.post("/api/v3/auth/session/exchange", headers={"Authorization": f"Bearer {idp_tok}"})
        self.assertEqual(r_ex.status_code, 200, r_ex.text)
        csrf_tok = r_ex.json()["csrf_token"]
        access_cookie = r_ex.cookies.get(ACCESS_COOKIE_NAME)
        self.assertTrue(access_cookie)
        self.assertTrue(r_ex.cookies.get(CSRF_COOKIE_NAME))
        set_cookies = "\n".join(r_ex.headers.get_list("set-cookie")).lower()
        self.assertIn("httponly", set_cookies)
        self.assertIn("secure", set_cookies)
        self.assertIn("samesite=strict", set_cookies)

        # Cookie GET succeeds without CSRF header
        r_list = self.client.get("/api/v3/auth/sessions")
        self.assertEqual(r_list.status_code, 200, r_list.text)
        self.assertGreaterEqual(r_list.json()["total"], 1)

        # Cookie POST without CSRF header fails 403
        r_no_csrf = self.client.post("/api/v3/auth/logout")
        self.assertEqual(r_no_csrf.status_code, 403)

        # Cookie POST with valid CSRF header logs out and revokes session + jti
        r_out = self.client.post("/api/v3/auth/logout", headers={CSRF_HEADER_NAME: csrf_tok})
        self.assertEqual(r_out.status_code, 200, r_out.text)

        # Stolen Bearer access JWT replay after logout MUST fail 401
        r_replay = self.client.get("/api/v3/auth/sessions", headers={"Authorization": f"Bearer {access_cookie}"})
        self.assertEqual(r_replay.status_code, 401)
        self.assertEqual(r_replay.json()["detail"]["code"], "TOKEN_REVOKED")

    def test_refresh_rotation_and_replay_revokes_session(self):
        # 1. Body-based rotation & replay (stateless API clients without cookie jar)
        uid = f"u_rf_{uuid.uuid4().hex[:8]}"
        tokens, _ = self._seed_user_and_issue(uid)
        old_rt = tokens["refresh_token"]

        api_client = TestClient(app, base_url="https://testserver")
        r1 = api_client.post(
            "/api/v3/auth/refresh",
            json={"refresh_token": old_rt, "tenant_id": "tenant_A", "workspace_id": "ws_A"},
        )
        self.assertEqual(r1.status_code, 200, r1.text)
        new_access = r1.cookies.get(ACCESS_COOKIE_NAME)

        # Replay old refresh token using a fresh client (no cookie jar shadowing body)
        replay_client = TestClient(app, base_url="https://testserver")
        r_rep = replay_client.post(
            "/api/v3/auth/refresh",
            json={"refresh_token": old_rt, "tenant_id": "tenant_A", "workspace_id": "ws_A"},
        )
        self.assertEqual(r_rep.status_code, 401)
        self.assertEqual(r_rep.json()["detail"], "REFRESH_REPLAY_DETECTED")

        # Newly minted access token from the compromised session is now denied too
        r_after = replay_client.get("/api/v3/auth/sessions", headers={"Authorization": f"Bearer {new_access}"})
        self.assertEqual(r_after.status_code, 401)

        # 2. Browser cookie-based refresh requires CSRF double-submit and blocks stolen cookie replay
        uid_c = f"u_rfc_{uuid.uuid4().hex[:8]}"
        now = datetime.now(timezone.utc)
        self.auth_svc.repository.upsert_user(uid_c, AuthUserStatus.ACTIVE, now_utc=now)
        self.auth_svc.repository.upsert_membership(f"m_{uid_c}", uid_c, "tenant_A", "ws_A", ["VIEWER"], ["plant_A"], now_utc=now)
        idp_tok, _ = _prod_jwt({"sub": uid_c})
        browser_client = TestClient(app, base_url="https://testserver")
        r_ex = browser_client.post("/api/v3/auth/session/exchange", headers={"Authorization": f"Bearer {idp_tok}"})
        self.assertEqual(r_ex.status_code, 200, r_ex.text)
        old_cookie_rt = r_ex.cookies.get(REFRESH_COOKIE_NAME)
        csrf_tok = r_ex.json()["csrf_token"]
        self.assertTrue(old_cookie_rt)

        # Missing CSRF header rejected on cookie refresh
        r_no_csrf = browser_client.post("/api/v3/auth/refresh", json={"tenant_id": "tenant_A", "workspace_id": "ws_A"})
        self.assertEqual(r_no_csrf.status_code, 403)

        # Valid CSRF header rotates cookie refresh token
        r_rot = browser_client.post(
            "/api/v3/auth/refresh",
            headers={CSRF_HEADER_NAME: csrf_tok},
            json={"tenant_id": "tenant_A", "workspace_id": "ws_A"},
        )
        self.assertEqual(r_rot.status_code, 200, r_rot.text)

        # Replaying captured old refresh cookie revokes the session
        attacker_client = TestClient(app, base_url="https://testserver")
        attacker_client.cookies.set(REFRESH_COOKIE_NAME, old_cookie_rt, path="/api/v3/auth/refresh")
        attacker_client.cookies.set(CSRF_COOKIE_NAME, "attacker_csrf_token_value", path="/")
        r_cookie_replay = attacker_client.post(
            "/api/v3/auth/refresh",
            headers={CSRF_HEADER_NAME: "attacker_csrf_token_value"},
            json={"tenant_id": "tenant_A", "workspace_id": "ws_A"},
        )
        self.assertEqual(r_cookie_replay.status_code, 401)
        self.assertEqual(r_cookie_replay.json()["detail"], "REFRESH_REPLAY_DETECTED")

    def test_server_authoritative_claims_prevent_jwt_elevation(self):
        uid = f"u_elev_{uuid.uuid4().hex[:8]}"
        now = datetime.now(timezone.utc)
        self.auth_svc.repository.upsert_user(uid, AuthUserStatus.ACTIVE, now_utc=now)
        self.auth_svc.repository.upsert_membership(f"m_{uid}", uid, "tenant_A", "ws_A", ["VIEWER"], ["plant_A"], clearance_level=1, now_utc=now)
        # Attacker holds validly signed JWT claiming SECURITY_ADMIN + clearance 5 + wildcard plants
        spoof_tok, spoof_claims = _prod_jwt({"sub": uid, "roles": ["SECURITY_ADMIN"], "clearance_level": 5, "assigned_plants": ["*"]})
        self.auth_svc.repository.create_session(spoof_claims["session_id"], uid, "tenant_A", "ws_A", "jwt", now + timedelta(hours=1), now + timedelta(minutes=30), now_utc=now)
        self.auth_svc.repository.register_issued_jti(spoof_claims["jti"], spoof_claims["session_id"], now + timedelta(minutes=10), now_utc=now)

        # Must be denied user.suspend because DB membership says VIEWER, not SECURITY_ADMIN
        r_deny = self.client.post(
            f"/api/v3/auth/users/{uid}/suspend",
            headers={"Authorization": f"Bearer {spoof_tok}"},
            json={"reason": "privilege test"},
        )
        self.assertEqual(r_deny.status_code, 403)

    def test_user_suspension_membership_revocation_and_cross_tenant_admin_denied(self):
        admin_tok, _ = self._seed_user_and_issue(f"sec_a_{uuid.uuid4().hex[:6]}", tenant="tenant_A", ws="ws_A", roles=["SECURITY_ADMIN"])
        victim_uid = f"vic_{uuid.uuid4().hex[:6]}"
        victim_toks, victim_mem = self._seed_user_and_issue(victim_uid, tenant="tenant_A", ws="ws_A", roles=["VIEWER"])
        other_uid = f"oth_{uuid.uuid4().hex[:6]}"
        other_toks, _ = self._seed_user_and_issue(other_uid, tenant="tenant_B", ws="ws_B", roles=["VIEWER"])

        # Cross-tenant suspend & session revoke denied (404)
        self.assertEqual(
            self.client.post(
                f"/api/v3/auth/users/{other_uid}/suspend",
                headers={"Authorization": f"Bearer {admin_tok['access_token']}"},
                json={"reason": "cross tenant"},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v3/auth/sessions/{other_toks['session_id']}/revoke",
                headers={"Authorization": f"Bearer {admin_tok['access_token']}"},
            ).status_code,
            404,
        )

        # Same-tenant membership revoke immediately kills victim session
        self.assertEqual(
            self.client.post(
                f"/api/v3/auth/memberships/{victim_mem.membership_id}/revoke",
                headers={"Authorization": f"Bearer {admin_tok['access_token']}"},
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get("/api/v3/auth/sessions", headers={"Authorization": f"Bearer {victim_toks['access_token']}"}).status_code,
            401,
        )

        # Same-tenant suspend immediately blocks newly created user session
        v2_uid = f"v2_{uuid.uuid4().hex[:6]}"
        v2_toks, _ = self._seed_user_and_issue(v2_uid, tenant="tenant_A", ws="ws_A", roles=["VIEWER"])
        self.assertEqual(
            self.client.post(
                f"/api/v3/auth/users/{v2_uid}/suspend",
                headers={"Authorization": f"Bearer {admin_tok['access_token']}"},
                json={"reason": "suspended"},
            ).status_code,
            200,
        )
        self.assertIn(
            self.client.get("/api/v3/auth/sessions", headers={"Authorization": f"Bearer {v2_toks['access_token']}"}).status_code,
            (401, 403),
        )

    def test_store_outage_fails_closed_503_and_health_probes(self):
        tokens, _ = self._seed_user_and_issue(f"u_out_{uuid.uuid4().hex[:6]}")
        self.assertEqual(self.client.get("/health/live").status_code, 200)
        self.assertEqual(self.client.get("/health/ready").status_code, 200)

        with patch.object(self.auth_svc, "verify_active_access", side_effect=AuthStoreUnavailableError("db down")):
            r_503 = self.client.get("/api/v3/auth/sessions", headers={"Authorization": f"Bearer {tokens['access_token']}"})
            self.assertEqual(r_503.status_code, 503)
            self.assertEqual(r_503.headers.get("retry-after"), "5")

        with patch.object(self.auth_svc, "ping", return_value=False):
            self.assertEqual(self.client.get("/health/live").status_code, 200)
            self.assertEqual(self.client.get("/health/ready").status_code, 503)

    def test_websocket_blocks_query_token_and_disconnects_on_revocation(self):
        tokens, _ = self._seed_user_and_issue(f"u_ws_{uuid.uuid4().hex[:6]}")
        # ?token= rejected in production
        with self.assertRaises(WebSocketDisconnect) as ctx:
            with self.client.websocket_connect(f"/ws/sage?token={tokens['access_token']}"):
                pass
        self.assertEqual(ctx.exception.code, 1008)

        # Authenticated via Authorization header connects, then mid-session revoke disconnects
        with self.client.websocket_connect("/ws/sage", headers={"Authorization": f"Bearer {tokens['access_token']}"}) as ws:
            self.auth_svc.revoke_session(
                session_id=tokens["session_id"],
                actor_user_id="sec_admin",
                tenant_id="tenant_A",
                workspace_id="ws_A",
                reason="mid_session_revoke",
            )
            try:
                ws.send_json({"command": "get_history"})
            except WebSocketDisconnect:
                pass
            msg = ws.receive_json()
            self.assertEqual(msg["type"], "auth_revoked")
            self.assertEqual(msg["reason"], "SESSION_REVOKED")

    def test_frontend_removed_hardcoded_bearer_and_ws_query_params(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(repo_root, "frontend", "lib", "api.ts"), "r", encoding="utf-8") as fh:
            api_ts = fh.read()
        self.assertNotIn('"manager_token"', api_ts)
        self.assertIn('credentials: "include"', api_ts)
        self.assertIn("X-CSRF-Token", api_ts)

        with open(os.path.join(repo_root, "frontend", "app", "page.tsx"), "r", encoding="utf-8") as fh:
            page_tsx = fh.read()
        self.assertNotIn("?session_id=", page_tsx)
        self.assertNotIn('"Authorization": "Bearer manager_token"', page_tsx)


if __name__ == "__main__":
    unittest.main()
