# backend/test_v3_production_mode_matrix.py
"""
SageCommand V3 — Prompt 39 Correction 5i: Production Mode Comprehensive Matrix
Verifies fail-closed production readiness under SAGE_ENV=production and unset SAGE_ENV:
1. Security Headers on all HTTP status codes (200, 401, 403, 404, 422, 500/501).
2. Request Size Limiter rejecting > 10MB payloads with 413.
3. RBAC 403 enforcement (operator attempting admin action like revoke).
4. Database routes canonical lifecycle (create, get, health, schema, sample, disconnect, revoke, rotate).
5. Workspace isolation (creation, visibility, revocation, and disconnect boundary enforcement).
6. Strict claim parsing and type validation (clearance_level, assigned_plants, roles, workspace_id, session_id; client header non-override).
7. SSRF enforcement in production (private IPs, loopback, link-local, file://, unix://, forbidden system paths).
8. Error contract consistency ({error: {code, message}} structure across error status codes).
"""

import os
import sys
import time
import tempfile
import unittest
import uuid
from unittest.mock import patch
import jwt
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

try:
    from server import app
    from core.config import (
        IS_PRODUCTION,
        SAGE_ENV,
        SAGE_SECRET_KEY,
        SAGE_AUTH_ISSUER,
        SAGE_AUTH_AUDIENCE,
        SAGE_MAX_REQUEST_SIZE,
    )
    from core.auth import (
        get_current_identity,
        Identity,
        JWTAuthenticationProvider,
    )
    import core.auth as auth_mod
    import core.config as config_mod
    from services.connection_manager import db_manager
    from gateway.db_gateway import db_gateway
    from governance.rate_limiter import rate_limiter, db_test_rate_limiter, db_connect_rate_limiter
    from auth_test_support import create_temp_auth_service, seed_active_session_from_claims
except (ImportError, ModuleNotFoundError):
    from backend.server import app
    from backend.core.config import (
        IS_PRODUCTION,
        SAGE_ENV,
        SAGE_SECRET_KEY,
        SAGE_AUTH_ISSUER,
        SAGE_AUTH_AUDIENCE,
        SAGE_MAX_REQUEST_SIZE,
    )
    from backend.core.auth import (
        get_current_identity,
        Identity,
        JWTAuthenticationProvider,
    )
    import backend.core.auth as auth_mod
    import backend.core.config as config_mod
    from backend.services.connection_manager import db_manager
    from backend.gateway.db_gateway import db_gateway
    from backend.governance.rate_limiter import rate_limiter, db_test_rate_limiter, db_connect_rate_limiter
    from backend.auth_test_support import create_temp_auth_service, seed_active_session_from_claims


_ACTIVE_MATRIX_AUTH_SVC = None


def make_jwt(
    sub: str = "usr_prod_001",
    tenant_id: str = "tenant_prod_alpha",
    workspace_id: str = "workspace_prod_alpha",
    session_id: str = "session_prod_001",
    roles=None,
    clearance_level: int = 2,
    assigned_plants=None,
    exp=None,
    iss: str = SAGE_AUTH_ISSUER,
    aud: str = SAGE_AUTH_AUDIENCE,
    secret_key: str = SAGE_SECRET_KEY,
    algorithm: str = "HS256",
    **extra_claims
) -> str:
    """Helper to mint cryptographically valid JWT tokens with all canonical claims."""
    now = int(time.time())
    payload = {
        "sub": sub,
        "jti": f"jti_{uuid.uuid4().hex}",
        "iss": iss,
        "aud": aud,
        "iat": now,
        "nbf": now,
        "exp": exp if exp is not None else (now + 600),
        "session_id": session_id,
        "roles": roles if roles is not None else ["operator", "manager"],
        "clearance_level": clearance_level,
        "assigned_plants": assigned_plants if assigned_plants is not None else ["plant_mumbai", "plant_001"],
        "tenant_id": tenant_id,
        "workspace_id": workspace_id,
    }
    if isinstance(session_id, str) and session_id.strip():
        payload["sid"] = session_id.strip()
    payload.update(extra_claims)
    if (
        _ACTIVE_MATRIX_AUTH_SVC is not None
        and isinstance(payload.get("sub"), str) and payload["sub"].strip()
        and isinstance(payload.get("tenant_id"), str) and payload["tenant_id"].strip()
        and isinstance(payload.get("workspace_id"), str) and payload["workspace_id"].strip()
        and isinstance(payload.get("session_id"), str) and payload["session_id"].strip()
        and isinstance(payload.get("clearance_level"), int) and not isinstance(payload.get("clearance_level"), bool)
        and isinstance(payload.get("roles"), list) and all(isinstance(r, str) and r.strip() for r in payload["roles"])
        and isinstance(payload.get("assigned_plants"), list) and all(isinstance(p, str) and p.strip() for p in payload["assigned_plants"])
    ):
        seed_active_session_from_claims(_ACTIVE_MATRIX_AUTH_SVC, payload)
    return jwt.encode(payload, secret_key, algorithm=algorithm)


class TestV3ProductionModeMatrix(unittest.TestCase):
    """
    Exhaustive matrix test running under forced production mode invariants.
    """

    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)

    def setUp(self):
        # Force production mode flags for all tests in this matrix
        self.prod_env_patch = patch.dict(os.environ, {"SAGE_ENV": "production"})
        self.prod_env_patch.start()
        self.orig_config_is_prod = config_mod.IS_PRODUCTION
        self.orig_auth_is_prod = auth_mod.IS_PRODUCTION
        self.orig_auth_provider = config_mod.SAGE_AUTH_PROVIDER
        self.orig_auth_mod_provider = auth_mod.SAGE_AUTH_PROVIDER
        self.orig_auth_enabled = config_mod.SAGE_AUTH_ENABLED
        self.orig_auth_mod_enabled = auth_mod.SAGE_AUTH_ENABLED

        config_mod.IS_PRODUCTION = True
        auth_mod.IS_PRODUCTION = True
        config_mod.SAGE_AUTH_PROVIDER = "jwt"
        auth_mod.SAGE_AUTH_PROVIDER = "jwt"
        config_mod.SAGE_AUTH_ENABLED = True
        auth_mod.SAGE_AUTH_ENABLED = True

        global _ACTIVE_MATRIX_AUTH_SVC
        self.auth_svc, self.auth_tmpdir = create_temp_auth_service()
        _ACTIVE_MATRIX_AUTH_SVC = self.auth_svc
        self.auth_svc_patch = patch.object(auth_mod, "auth_session_service", self.auth_svc)
        self.auth_svc_patch.start()

        # Create temporary SQLite database for canonical tests
        self.tmp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmp_dir, "prod_matrix_test.db").replace("\\", "/")
        engine = create_engine(f"sqlite:///{self.db_path}")
        with engine.connect() as conn:
            conn.execute(text("CREATE TABLE assets (asset_id VARCHAR PRIMARY KEY, status VARCHAR, score FLOAT)"))
            conn.execute(text("INSERT INTO assets VALUES ('AST-001', 'OPERATIONAL', 99.4), ('AST-002', 'MAINTENANCE', 72.1)"))
            conn.execute(text("CREATE TABLE credentials (secret_key VARCHAR, token VARCHAR)"))
            conn.execute(text("INSERT INTO credentials VALUES ('sk_prod_live', 'super_secret_payload')"))
            conn.commit()
        engine.dispose()
        db_manager.close_all()
        db_gateway.clear_cache()
        rate_limiter.clear()
        db_test_rate_limiter.clear()
        db_connect_rate_limiter.clear()

    def tearDown(self):
        global _ACTIVE_MATRIX_AUTH_SVC
        self.auth_svc_patch.stop()
        _ACTIVE_MATRIX_AUTH_SVC = None
        self.auth_svc.repository.engine.dispose()
        if self.auth_tmpdir:
            self.auth_tmpdir.cleanup()
        self.prod_env_patch.stop()
        config_mod.IS_PRODUCTION = self.orig_config_is_prod
        auth_mod.IS_PRODUCTION = self.orig_auth_is_prod
        config_mod.SAGE_AUTH_PROVIDER = self.orig_auth_provider
        auth_mod.SAGE_AUTH_PROVIDER = self.orig_auth_mod_provider
        config_mod.SAGE_AUTH_ENABLED = self.orig_auth_enabled
        auth_mod.SAGE_AUTH_ENABLED = self.orig_auth_mod_enabled

        db_manager.close_all()
        db_gateway.clear_cache()
        rate_limiter.clear()
        db_test_rate_limiter.clear()
        db_connect_rate_limiter.clear()
        try:
            if os.path.exists(self.db_path):
                os.remove(self.db_path)
            if os.path.exists(self.tmp_dir):
                os.rmdir(self.tmp_dir)
        except Exception:
            pass

    # =========================================================================
    # 1. SECURITY HEADERS ON ALL TIERS
    # =========================================================================

    def _assert_security_headers(self, response):
        """Asserts all mandatory HTTP security headers are present."""
        self.assertEqual(response.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(response.headers.get("X-Frame-Options"), "DENY")
        self.assertIn("1; mode=block", response.headers.get("X-XSS-Protection", ""))
        self.assertEqual(response.headers.get("Referrer-Policy"), "strict-origin-when-cross-origin")
        self.assertIn("default-src 'self'", response.headers.get("Content-Security-Policy", ""))

    def test_01_security_headers_on_200_ok(self):
        """Security headers present on 200 OK responses."""
        token = make_jwt(roles=["operator", "manager"])
        res = self.client.get("/api/v3/database/connections", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(res.status_code, 200)
        self._assert_security_headers(res)

    def test_02_security_headers_on_401_unauthorized(self):
        """Security headers present on 401 Unauthorized responses."""
        res = self.client.get("/api/v3/database/connections")
        self.assertEqual(res.status_code, 401)
        self._assert_security_headers(res)

    def test_03_security_headers_on_403_forbidden(self):
        """Security headers present on 403 Forbidden responses (insufficient role)."""
        op_token = make_jwt(roles=["operator"])
        res = self.client.post("/api/v3/database/connections/conn_any/revoke", headers={"Authorization": f"Bearer {op_token}"})
        self.assertEqual(res.status_code, 403)
        self._assert_security_headers(res)

    def test_04_security_headers_on_404_not_found(self):
        """Security headers present on 404 Not Found responses."""
        token = make_jwt(roles=["operator", "manager"])
        res = self.client.get("/api/v3/database/connections/conn_missing_999", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(res.status_code, 404)
        self._assert_security_headers(res)

    def test_05_security_headers_on_422_validation_error(self):
        """Security headers present on 422 Unprocessable Entity responses."""
        token = make_jwt(roles=["administrator"])
        res = self.client.post("/api/v3/database/connections", json={"invalid": "payload"}, headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(res.status_code, 422)
        self._assert_security_headers(res)

    def test_06_security_headers_on_501_not_implemented(self):
        """Security headers present on 501 Not Implemented responses."""
        token = make_jwt(roles=["administrator"])
        res = self.client.post("/api/v3/database/connections/conn_any/rotate-credentials", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(res.status_code, 501)
        self._assert_security_headers(res)

    # =========================================================================
    # 2. REQUEST-SIZE LIMITER
    # =========================================================================

    def test_07_request_size_limiter_rejects_oversized_payload(self):
        """Rejects payload exceeding SAGE_MAX_REQUEST_SIZE with 413 and structured error."""
        token = make_jwt()
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Length": str(SAGE_MAX_REQUEST_SIZE + 1024),
            "Content-Type": "application/json"
        }
        res = self.client.post("/api/v3/database/connections", content=b"{}", headers=headers)
        self.assertEqual(res.status_code, 413)
        body = res.json()
        self.assertIn("error", body)
        self.assertEqual(body["error"]["code"], "REQUEST_TOO_LARGE")
        self.assertIn("Payload size exceeds maximum allowed limit", body["error"]["message"])

    # =========================================================================
    # 3. RBAC ENFORCEMENT
    # =========================================================================

    def test_08_rbac_operator_cannot_revoke_database_connection(self):
        """Operator attempting admin revoke action receives 403 Forbidden."""
        op_token = make_jwt(roles=["operator"])
        res = self.client.post("/api/v3/database/connections/conn_test/revoke", headers={"Authorization": f"Bearer {op_token}"})
        self.assertEqual(res.status_code, 403)
        detail = res.json()["detail"]
        self.assertEqual(detail["reason_code"], "INSUFFICIENT_ROLE_PERMISSIONS")
        self.assertEqual(detail["required_permission"], "database.connection.admin")

    # =========================================================================
    # 4. DATABASE ROUTES CANONICAL LIFECYCLE
    # =========================================================================

    def test_09_database_canonical_lifecycle(self):
        """Exercises create, get, health, schema, sample, disconnect, revoke, and rotate."""
        admin_token = make_jwt(
            user_id="usr_admin_001",
            roles=["operator", "manager", "admin", "administrator"],
            tenant_id="tenant_lifecycle",
            workspace_id="workspace_lifecycle",
            session_id="session_lifecycle_001"
        )
        headers = {
            "Authorization": f"Bearer {admin_token}",
            "X-Request-ID": "req-lifecycle-001"
        }

        # 1. Create Connection (POST /connections)
        create_payload = {
            "database_type": "SQLITE",
            "connection_string": f"sqlite:///{self.db_path}",
            "access_mode": "READ_ONLY",
            "data_mode": "REAL",
            "plant_id": "plant_mumbai"
        }
        res_create = self.client.post("/api/v3/database/connections", json=create_payload, headers=headers)
        self.assertEqual(res_create.status_code, 201)
        data_create = res_create.json()
        self.assertTrue(data_create["success"])
        conn_id = data_create["connection"]["connection_id"]
        self.assertTrue(conn_id.startswith("conn_"))

        # 2. Get Connection (GET /connections/{id})
        res_get = self.client.get(f"/api/v3/database/connections/{conn_id}", headers=headers)
        self.assertEqual(res_get.status_code, 200)
        data_get = res_get.json()
        self.assertTrue(data_get["success"])
        self.assertEqual(data_get["connection"]["connection_id"], conn_id)

        # 3. Health Check (GET /connections/{id}/health)
        res_health = self.client.get(f"/api/v3/database/connections/{conn_id}/health", headers=headers)
        self.assertEqual(res_health.status_code, 200)
        data_health = res_health.json()
        self.assertTrue(data_health["success"])
        self.assertEqual(data_health["health"]["status"], "HEALTHY")

        # 4. Schema Discovery (GET /connections/{id}/schema)
        res_schema = self.client.get(f"/api/v3/database/connections/{conn_id}/schema", headers=headers)
        self.assertEqual(res_schema.status_code, 200)
        data_schema = res_schema.json()
        self.assertTrue(data_schema["success"])
        table_names = [t["name"] for t in data_schema["schema"]["tables"]]
        self.assertIn("assets", table_names)

        # 5. Data Sampling with Redaction (POST /connections/{id}/sample)
        sample_payload = {"table": "credentials", "limit": 5}
        res_sample = self.client.post(f"/api/v3/database/connections/{conn_id}/sample", json=sample_payload, headers=headers)
        self.assertEqual(res_sample.status_code, 200)
        data_sample = res_sample.json()
        self.assertTrue(data_sample["success"])
        rows = data_sample["sample"]["rows"]
        self.assertGreater(len(rows), 0)
        self.assertEqual(rows[0]["token"], "[REDACTED]")

        # 6. Disconnect (POST /connections/{id}/disconnect)
        res_disc = self.client.post(f"/api/v3/database/connections/{conn_id}/disconnect", headers=headers)
        self.assertEqual(res_disc.status_code, 200)
        data_disc = res_disc.json()
        self.assertTrue(data_disc["success"])
        self.assertEqual(data_disc["connection"]["status"], "DISCONNECTED")

        # 7. Create second connection and Revoke (POST /connections/{id}/revoke)
        res_create_2 = self.client.post("/api/v3/database/connections", json=create_payload, headers=headers)
        self.assertEqual(res_create_2.status_code, 201)
        conn_id_2 = res_create_2.json()["connection"]["connection_id"]

        res_revoke = self.client.post(f"/api/v3/database/connections/{conn_id_2}/revoke", headers=headers)
        self.assertEqual(res_revoke.status_code, 200)
        data_revoke = res_revoke.json()
        self.assertTrue(data_revoke["success"])
        self.assertEqual(data_revoke["connection"]["status"], "REVOKED")

        # 8. Rotate Credentials (POST /connections/{id}/rotate-credentials) -> 501 Not Implemented
        res_rotate = self.client.post(f"/api/v3/database/connections/{conn_id}/rotate-credentials", headers=headers)
        self.assertEqual(res_rotate.status_code, 501)
        data_rotate = res_rotate.json()
        self.assertFalse(data_rotate["success"])
        self.assertEqual(data_rotate["error"]["code"], "NOT_IMPLEMENTED")

    # =========================================================================
    # 5. WORKSPACE ISOLATION
    # =========================================================================

    def test_10_workspace_isolation_and_disconnect_boundary(self):
        """
        Connection created in Workspace A:
        - Reachable in Workspace A
        - Invisible (404) in Workspace B
        - Unrevocable (404) in Workspace B
        - Workspace B disconnect attempt returns 404 and does NOT close Workspace A engine
        - Workspace A disconnect succeeds and closes engine
        """
        token_ws_a = make_jwt(
            sub="usr_ws_a",
            tenant_id="tenant_iso",
            workspace_id="workspace_alpha",
            session_id="sess_iso_alpha_001",
            roles=["operator", "manager", "admin", "administrator"]
        )
        token_ws_b = make_jwt(
            sub="usr_ws_b",
            tenant_id="tenant_iso",
            workspace_id="workspace_beta",
            session_id="sess_iso_beta_001",
            roles=["operator", "manager", "admin", "administrator"]
        )

        headers_a = {"Authorization": f"Bearer {token_ws_a}"}
        headers_b = {"Authorization": f"Bearer {token_ws_b}"}

        # 1. Create in Workspace A
        create_payload = {
            "database_type": "SQLITE",
            "connection_string": f"sqlite:///{self.db_path}",
            "access_mode": "READ_ONLY",
            "data_mode": "REAL",
            "plant_id": "plant_001"
        }
        res_create = self.client.post("/api/v3/database/connections", json=create_payload, headers=headers_a)
        self.assertEqual(res_create.status_code, 201)
        conn_id = res_create.json()["connection"]["connection_id"]

        # 2. Reachable in Workspace A
        res_get_a = self.client.get(f"/api/v3/database/connections/{conn_id}", headers=headers_a)
        self.assertEqual(res_get_a.status_code, 200)

        # 3. Invisible in Workspace B (GET returns 404)
        res_get_b = self.client.get(f"/api/v3/database/connections/{conn_id}", headers=headers_b)
        self.assertEqual(res_get_b.status_code, 404)
        self.assertEqual(res_get_b.json()["error"]["code"], "CONNECTION_NOT_FOUND")

        # 4. Unrevocable in Workspace B (POST revoke returns 404)
        res_revoke_b = self.client.post(f"/api/v3/database/connections/{conn_id}/revoke", headers=headers_b)
        self.assertEqual(res_revoke_b.status_code, 404)
        self.assertEqual(res_revoke_b.json()["error"]["code"], "CONNECTION_NOT_FOUND")

        # 5. Workspace B disconnect attempt returns 404
        res_disc_b = self.client.post(f"/api/v3/database/connections/{conn_id}/disconnect", headers=headers_b)
        self.assertEqual(res_disc_b.status_code, 404)
        self.assertEqual(res_disc_b.json()["error"]["code"], "CONNECTION_NOT_FOUND")

        # Verify Workspace A connection is still healthy and engine is alive
        res_health_a = self.client.get(f"/api/v3/database/connections/{conn_id}/health", headers=headers_a)
        self.assertEqual(res_health_a.status_code, 200)

        # 6. Workspace A disconnect succeeds and disposes engine
        res_disc_a = self.client.post(f"/api/v3/database/connections/{conn_id}/disconnect", headers=headers_a)
        self.assertEqual(res_disc_a.status_code, 200)
        self.assertEqual(res_disc_a.json()["connection"]["status"], "DISCONNECTED")

    # =========================================================================
    # 6. STRICT CLAIM PARSING AND CLIENT HEADER NON-OVERRIDE
    # =========================================================================

    def test_11_claim_parsing_clearance_level_types(self):
        """Malformed clearance_level (string, bool, list, dict) returns 401."""
        for malformed in ["2", True, False, [2], {"level": 2}]:
            with self.subTest(malformed=malformed):
                token = make_jwt(clearance_level=malformed)
                res = self.client.get("/api/v3/database/connections", headers={"Authorization": f"Bearer {token}"})
                self.assertEqual(res.status_code, 401)
                self.assertIn("Malformed 'clearance_level' claim", res.text)

    def test_12_claim_parsing_assigned_plants_types(self):
        """Malformed assigned_plants (int, bool, dict, non-string list) returns 401."""
        for malformed in [123, True, False, {"plant": "p1"}, [123]]:
            with self.subTest(malformed=malformed):
                token = make_jwt(assigned_plants=malformed)
                res = self.client.get("/api/v3/database/connections", headers={"Authorization": f"Bearer {token}"})
                self.assertEqual(res.status_code, 401)
                self.assertIn("Malformed 'assigned_plants' claim", res.text)

    def test_13_claim_parsing_roles_types(self):
        """Malformed roles (int, bool, dict, non-string list) returns 401."""
        for malformed in [123, True, False, {"role": "admin"}, [123]]:
            with self.subTest(malformed=malformed):
                token = make_jwt(roles=malformed)
                res = self.client.get("/api/v3/database/connections", headers={"Authorization": f"Bearer {token}"})
                self.assertEqual(res.status_code, 401)
                self.assertIn("Malformed 'roles' claim", res.text)

    def test_14_claim_parsing_workspace_id_types(self):
        """Malformed workspace_id (int, bool, list, dict, empty) returns 401."""
        for malformed in [123, True, False, ["ws_a"], {"ws": "a"}, "   "]:
            with self.subTest(malformed=malformed):
                token = make_jwt(workspace_id=malformed)
                res = self.client.get("/api/v3/database/connections", headers={"Authorization": f"Bearer {token}"})
                self.assertEqual(res.status_code, 401)
                self.assertIn("Malformed 'workspace_id' claim", res.text)

    def test_15_claim_parsing_session_id_types(self):
        """Malformed session_id (int, bool, list, dict, empty) returns 401."""
        for malformed in [123, True, False, ["sess"], {"s": "1"}, "   "]:
            with self.subTest(malformed=malformed):
                token = make_jwt(session_id=malformed)
                res = self.client.get("/api/v3/database/connections", headers={"Authorization": f"Bearer {token}"})
                self.assertEqual(res.status_code, 401)
                self.assertIn("Malformed session claim", res.text)

    def test_16_client_headers_do_not_override_verified_jwt_claims(self):
        """Client headers (X-Clearance-Level, X-Assigned-Plants, X-Role) do NOT override JWT claims."""
        token = make_jwt(
            roles=["operator"],
            clearance_level=1,
            assigned_plants=["plant_001"]
        )
        malicious_headers = {
            "Authorization": f"Bearer {token}",
            "X-Clearance-Level": "3",
            "X-Assigned-Plants": "*",
            "X-Role": "admin,administrator"
        }
        # Attempt an admin revoke operation using client header escalation
        res = self.client.post("/api/v3/database/connections/conn_test/revoke", headers=malicious_headers)
        self.assertEqual(res.status_code, 403)
        detail = res.json()["detail"]
        self.assertEqual(detail["reason_code"], "INSUFFICIENT_ROLE_PERMISSIONS")
        self.assertEqual(detail["required_permission"], "database.connection.admin")

    # =========================================================================
    # 7. SSRF IN PRODUCTION
    # =========================================================================

    def test_17_ssrf_rejects_forbidden_targets_in_production(self):
        """Reject private IP, loopback, link-local, file://, unix socket in connection string."""
        token = make_jwt(roles=["administrator"])
        headers = {"Authorization": f"Bearer {token}"}

        targets = [
            # Private IP ranges
            ("POSTGRESQL", {"database_type": "POSTGRESQL", "host": "10.0.1.5", "port": 5432, "database": "ops"}),
            ("POSTGRESQL", {"database_type": "POSTGRESQL", "host": "172.16.0.1", "port": 5432, "database": "ops"}),
            ("POSTGRESQL", {"database_type": "POSTGRESQL", "host": "192.168.1.10", "port": 5432, "database": "ops"}),
            # Loopback in production
            ("POSTGRESQL", {"database_type": "POSTGRESQL", "host": "127.0.0.1", "port": 5432, "database": "ops"}),
            ("POSTGRESQL", {"database_type": "POSTGRESQL", "host": "localhost", "port": 5432, "database": "ops"}),
            # Cloud metadata / link-local
            ("POSTGRESQL", {"database_type": "POSTGRESQL", "host": "169.254.169.254", "port": 5432, "database": "ops"}),
            # Dangerous URI schemes
            ("POSTGRESQL", {"database_type": "POSTGRESQL", "connection_string": "file:///etc/passwd"}),
            ("POSTGRESQL", {"database_type": "POSTGRESQL", "connection_string": "unix:///var/run/docker.sock"}),
            # Forbidden SQLite system/traversal targets
            ("SQLITE", {"database_type": "SQLITE", "connection_string": "sqlite:////etc/passwd"}),
            ("SQLITE", {"database_type": "SQLITE", "connection_string": "sqlite:///c:/windows/system32/cmd.exe"}),
            ("SQLITE", {"database_type": "SQLITE", "connection_string": "sqlite:///../../etc/shadow"}),
        ]

        for db_type, payload in targets:
            db_connect_rate_limiter.clear()
            with self.subTest(target=payload.get("host") or payload.get("connection_string")):
                res = self.client.post("/api/v3/database/connections", json=payload, headers=headers)
                self.assertIn(res.status_code, (400, 403, 503))
                body = res.json()
                self.assertFalse(body.get("success", False))
                self.assertIn("error", body)
                self.assertIn("code", body["error"])

    # =========================================================================
    # 8. ERROR CONTRACT CONSISTENCY
    # =========================================================================

    def test_18_error_contract_consistency(self):
        """Verify error contract format consistency across status codes."""
        token = make_jwt(roles=["administrator"])
        headers = {"Authorization": f"Bearer {token}"}

        # 400 Bad Request
        res_400 = self.client.post("/api/v3/database/connections", json={"database_type": "INVALID_TYPE"}, headers=headers)
        self.assertIn(res_400.status_code, (400, 422))
        body_400 = res_400.json()
        self.assertTrue("error" in body_400 or "detail" in body_400)

        # 401 Unauthorized
        res_401 = self.client.get("/api/v3/database/connections")
        self.assertEqual(res_401.status_code, 401)
        body_401 = res_401.json()
        self.assertTrue("detail" in body_401 or "error" in body_401)

        # 403 Forbidden (distinct user/session so server-authoritative admin membership stays intact)
        op_token = make_jwt(sub="usr_op_403", session_id="session_op_403", roles=["operator"])
        res_403 = self.client.post("/api/v3/database/connections/conn_test/revoke", headers={"Authorization": f"Bearer {op_token}"})
        self.assertEqual(res_403.status_code, 403)
        body_403 = res_403.json()
        self.assertTrue("detail" in body_403 or "error" in body_403)

        # 404 Not Found
        res_404 = self.client.get("/api/v3/database/connections/conn_missing_999", headers=headers)
        self.assertEqual(res_404.status_code, 404)
        body_404 = res_404.json()
        self.assertIn("error", body_404)
        self.assertEqual(body_404["error"]["code"], "CONNECTION_NOT_FOUND")

        # 413 Payload Too Large
        res_413 = self.client.post(
            "/api/v3/database/connections",
            content=b"{}",
            headers={"Authorization": f"Bearer {token}", "Content-Length": str(SAGE_MAX_REQUEST_SIZE + 100), "Content-Type": "application/json"}
        )
        self.assertEqual(res_413.status_code, 413)
        body_413 = res_413.json()
        self.assertIn("error", body_413)
        self.assertEqual(body_413["error"]["code"], "REQUEST_TOO_LARGE")

        # 422 Unprocessable Entity
        res_422 = self.client.post("/api/v3/database/connections", json={"invalid": True}, headers=headers)
        self.assertEqual(res_422.status_code, 422)
        body_422 = res_422.json()
        self.assertIn("detail", body_422)

        # 501 Not Implemented
        res_501 = self.client.post("/api/v3/database/connections/conn_any/rotate-credentials", headers=headers)
        self.assertEqual(res_501.status_code, 501)
        body_501 = res_501.json()
        self.assertIn("error", body_501)
        self.assertEqual(body_501["error"]["code"], "NOT_IMPLEMENTED")

    # =========================================================================
    # 9. PASSES IN BOTH SAGE_ENV=production AND SAGE_ENV UNSET
    # =========================================================================

    def test_19_suite_passes_with_ambient_env_unset(self):
        """Verifies JWT helper and security tier checks function when SAGE_ENV is unset."""
        with patch.dict(os.environ, {}, clear=True):
            token = make_jwt()
            res = self.client.get("/api/v3/database/connections", headers={"Authorization": f"Bearer {token}"})
            self.assertEqual(res.status_code, 200)
            self._assert_security_headers(res)


if __name__ == "__main__":
    unittest.main()
