# backend/test_v3_batch1_identity_authz.py
"""
SageCommand V3 — Correction Batch 1 Regression Test Suite
Covers identity defaults, JWT & session validation, production boot guards,
RBAC/ABAC permission enforcement, tenant/workspace/plant isolation,
Digital Twin route protection, Policy tenant isolation, and fail-closed
plant scoping across P27-P39.

NOTE: Designed to execute real FastAPI routes, real HS256 JWT verification,
real AuthorizationService, real PolicyStore, and real OutcomeEvaluationService
with isolated temp SQLite databases and proper try/finally cleanup.
"""

import os
import sys
import time
import sqlite3
import tempfile
import threading
import unittest
import subprocess
from unittest.mock import patch

import jwt
from fastapi import HTTPException
from fastapi.testclient import TestClient

try:
    from server import app
    from core import auth as auth_mod
    from core import config as config_mod
    from core.auth import (
        Identity,
        JWTAuthenticationProvider,
        DevAuthenticationProvider,
        get_authorized_plants,
        is_plant_authorized,
        verify_production_boot_guards,
    )
    from data.schemas.authorization_contract import (
        UserIdentity,
        UserStatus,
        AuthorizationScope,
        AuthorizationContext,
        AuthzDecisionEffect,
        AuthzReasonCode,
    )
    from data.schemas.policy_contract import (
        Policy,
        PolicyRule,
        PolicyCondition,
        PolicyConditionCategory,
        PolicyOperator,
        PolicyEffect,
        PolicyLifecycle,
    )
    from services.authorization_service import authorization_service
    from services.policy_service import policy_service, PolicyStore
    from services.action_store import ActionStore
    from services.digital_twin_repository import DigitalTwinRepository
    from services.ledger_repository import SQLiteAuditLedgerRepository
    from services.verification_service import VerificationService
    from services.outcome_evaluation_service import OutcomeEvaluationService
    from data.schemas.action_contract import (
        Action, ActionTarget, ActionReason, ActionType, ActionStatus, ResourceType, RiskLevel, CostEstimate
    )
    from data.schemas.ledger_contract import (
        LedgerEvent, LedgerActor, EventCategory, EventStatus, ActorType
    )
    from repositories.outcome_learning_repository import (
        OutcomeLearningRepository,
        OutcomeEvaluationScopeMismatchError,
    )
    from repositories.verification_repository import VerificationRepository
    from data.schemas.outcome_learning_contract import (
        PredictionSnapshot,
        PredictionType,
        DataMode,
    )
except ModuleNotFoundError:
    from backend.server import app
    from backend.core import auth as auth_mod
    from backend.core import config as config_mod
    from backend.core.auth import (
        Identity,
        JWTAuthenticationProvider,
        DevAuthenticationProvider,
        get_authorized_plants,
        is_plant_authorized,
        verify_production_boot_guards,
    )
    from backend.data.schemas.authorization_contract import (
        UserIdentity,
        UserStatus,
        AuthorizationScope,
        AuthorizationContext,
        AuthzDecisionEffect,
        AuthzReasonCode,
    )
    from backend.data.schemas.policy_contract import (
        Policy,
        PolicyRule,
        PolicyCondition,
        PolicyConditionCategory,
        PolicyOperator,
        PolicyEffect,
        PolicyLifecycle,
    )
    from backend.services.authorization_service import authorization_service
    from backend.services.policy_service import policy_service, PolicyStore
    from backend.services.action_store import ActionStore
    from backend.services.digital_twin_repository import DigitalTwinRepository
    from backend.services.ledger_repository import SQLiteAuditLedgerRepository
    from backend.services.verification_service import VerificationService
    from backend.services.outcome_evaluation_service import OutcomeEvaluationService
    from backend.data.schemas.action_contract import (
        Action, ActionTarget, ActionReason, ActionType, ActionStatus, ResourceType, RiskLevel, CostEstimate
    )
    from backend.data.schemas.ledger_contract import (
        LedgerEvent, LedgerActor, EventCategory, EventStatus, ActorType
    )
    from backend.repositories.outcome_learning_repository import (
        OutcomeLearningRepository,
        OutcomeEvaluationScopeMismatchError,
    )
    from backend.repositories.verification_repository import VerificationRepository
    from backend.data.schemas.outcome_learning_contract import (
        PredictionSnapshot,
        PredictionType,
        DataMode,
    )


TEST_SECRET = "batch1_production_test_secret_key_min_32_bytes_0123456789abcdef"
TEST_ISSUER = "https://auth.batch1.test"
TEST_AUDIENCE = "sagecommand_api_test"


def _make_jwt(overrides=None, secret=TEST_SECRET, alg="HS256", drop_claims=None):
    now = int(time.time())
    payload = {
        "sub": "user_01",
        "tenant_id": "tenant_A",
        "workspace_id": "workspace_A",
        "session_id": "sess_A_01",
        "roles": ["VIEWER"],
        "assigned_plants": ["plant_A"],
        "clearance_level": 1,
        "status": "ACTIVE",
        "iss": TEST_ISSUER,
        "aud": TEST_AUDIENCE,
        "iat": now,
        "exp": now + 3600,
    }
    if overrides:
        payload.update(overrides)
    if drop_claims:
        for k in drop_claims:
            payload.pop(k, None)
    return jwt.encode(payload, secret, algorithm=alg)


class TestBatch1SecureDefaults(unittest.TestCase):
    def test_identity_defaults_are_fail_closed(self):
        ident = Identity()
        self.assertEqual(ident.user_id, "")
        self.assertEqual(ident.tenant_id, "")
        self.assertEqual(ident.workspace_id, "")
        self.assertEqual(ident.roles, [])
        self.assertEqual(ident.permissions, [])
        self.assertEqual(ident.assigned_plants, [])
        self.assertEqual(ident.status, "PENDING")
        self.assertFalse(ident.is_server_authoritative)

    def test_user_identity_defaults_are_fail_closed(self):
        ui = UserIdentity(user_id="u1")
        self.assertEqual(ui.tenant_id, "")
        self.assertEqual(ui.workspace_id, "")
        self.assertEqual(ui.status, UserStatus.PENDING)
        self.assertEqual(ui.roles, [])
        self.assertEqual(ui.assigned_plants, [])

    def test_unknown_status_fails_closed_to_revoked(self):
        ident = Identity(user_id="u1", tenant_id="t1", workspace_id="w1", status="LOCKED_UNKNOWN")
        self.assertEqual(ident.to_user_identity().status, UserStatus.REVOKED)

    def test_empty_and_none_assigned_plants_deny(self):
        ident_none = Identity(user_id="u1", tenant_id="t1", workspace_id="w1", assigned_plants=None, status="ACTIVE")
        ident_empty = Identity(user_id="u1", tenant_id="t1", workspace_id="w1", assigned_plants=[], status="ACTIVE")
        self.assertEqual(get_authorized_plants(ident_none), (False, []))
        self.assertEqual(get_authorized_plants(ident_empty), (False, []))
        self.assertFalse(is_plant_authorized(ident_none, "plant_01"))
        self.assertFalse(is_plant_authorized(ident_empty, "plant_01"))
        self.assertFalse(is_plant_authorized(ident_empty, "*"))

    def test_explicit_wildcard_allows_specific_plant_but_not_wildcard_target(self):
        ident_wc = Identity(user_id="u1", tenant_id="t1", workspace_id="w1", assigned_plants=["*"], status="ACTIVE")
        self.assertEqual(get_authorized_plants(ident_wc), (True, []))
        self.assertTrue(is_plant_authorized(ident_wc, "plant_99"))
        self.assertFalse(is_plant_authorized(ident_wc, "*"))


class TestBatch1JWTAndProductionGuards(unittest.TestCase):
    def _prod_provider(self):
        return JWTAuthenticationProvider(
            secret_key=TEST_SECRET,
            algorithms=["HS256"],
            issuer=TEST_ISSUER,
            audience=TEST_AUDIENCE,
        )

    def test_jwt_rejects_missing_malformed_expired_bad_sig_and_bad_alg(self):
        provider = self._prod_provider()
        with patch.object(auth_mod, "IS_PRODUCTION", True):
            for bad in ("", "not-a-jwt", "a.b.c"):
                with self.assertRaises(HTTPException) as ctx:
                    provider.authenticate_token(bad)
                self.assertEqual(ctx.exception.status_code, 401)

            expired = _make_jwt({"exp": int(time.time()) - 10})
            with self.assertRaises(HTTPException) as ctx:
                provider.authenticate_token(expired)
            self.assertEqual(ctx.exception.status_code, 401)

            wrong_sig = _make_jwt(secret="wrong_secret_key_that_is_at_least_32_bytes_long")
            with self.assertRaises(HTTPException) as ctx:
                provider.authenticate_token(wrong_sig)
            self.assertEqual(ctx.exception.status_code, 401)

            alg_none = jwt.encode(
                {"sub": "u1", "exp": int(time.time()) + 300, "iss": TEST_ISSUER, "aud": TEST_AUDIENCE},
                key=None,
                algorithm="none",
            )
            with self.assertRaises(HTTPException) as ctx:
                provider.authenticate_token(alg_none)
            self.assertEqual(ctx.exception.status_code, 401)

    def test_jwt_rejects_missing_tenant_workspace_and_inactive_status_in_prod(self):
        provider = self._prod_provider()
        with patch.object(auth_mod, "IS_PRODUCTION", True):
            for missing_claim in ("sub", "tenant_id", "workspace_id"):
                tok = _make_jwt(drop_claims=[missing_claim])
                with self.assertRaises(HTTPException) as ctx:
                    provider.authenticate_token(tok)
                self.assertEqual(ctx.exception.status_code, 401)

            inactive_tok = _make_jwt({"status": "SUSPENDED"})
            with self.assertRaises(HTTPException) as ctx:
                provider.authenticate_token(inactive_tok)
            self.assertEqual(ctx.exception.status_code, 403)

            unknown_status_tok = _make_jwt({"status": "FROZEN"})
            with self.assertRaises(HTTPException) as ctx:
                provider.authenticate_token(unknown_status_tok)
            self.assertEqual(ctx.exception.status_code, 401)

    def test_jwt_missing_roles_and_plants_fail_closed(self):
        provider = self._prod_provider()
        tok = _make_jwt(drop_claims=["roles", "assigned_plants"])
        with patch.object(auth_mod, "IS_PRODUCTION", True):
            ident = provider.authenticate_token(tok)
        self.assertEqual(ident.roles, [])
        self.assertEqual(ident.assigned_plants, [])
        self.assertEqual(ident.permissions, [])

    def test_production_boot_guards_reject_insecure_configs(self):
        base = {
            "IS_PRODUCTION": True,
            "SAGE_AUTH_ENABLED": True,
            "SAGE_AUTH_PROVIDER": "jwt",
            "SAGE_AUTH_ISSUER": TEST_ISSUER,
            "SAGE_AUTH_AUDIENCE": TEST_AUDIENCE,
            "SAGE_SECRET_KEY": TEST_SECRET,
            "SAGE_JWT_ALGORITHMS": ["HS256"],
            "SAGE_DEBUG": False,
            "SAGE_ALLOWED_ORIGINS": ["https://app.sagecommand.io"],
        }
        cases = [
            {"SAGE_SECRET_KEY": ""},
            {"SAGE_SECRET_KEY": config_mod.DEV_DEFAULT_SECRET_KEY},
            {"SAGE_SECRET_KEY": "short"},
            {"SAGE_JWT_ALGORITHMS": ["RS256"]},
            {"SAGE_JWT_ALGORITHMS": ["none"]},
            {"SAGE_JWT_ALGORITHMS": []},
            {"SAGE_DEBUG": True},
            {"SAGE_ALLOWED_ORIGINS": ["*"]},
            {"SAGE_AUTH_PROVIDER": "development"},
            {"SAGE_AUTH_ENABLED": False},
        ]
        for bad_override in cases:
            cfg = dict(base, **bad_override)
            with patch.multiple(auth_mod, **cfg):
                with self.assertRaises(RuntimeError):
                    verify_production_boot_guards()

    def test_config_does_not_silently_rewrite_rs256_in_prod_subprocess(self):
        env = os.environ.copy()
        env["SAGE_ENV"] = "production"
        env["SAGE_JWT_ALGORITHMS"] = "RS256"
        env["SAGE_SECRET_KEY"] = TEST_SECRET
        env["SAGE_AUTH_ISSUER"] = TEST_ISSUER
        env["SAGE_AUTH_AUDIENCE"] = TEST_AUDIENCE
        code = (
            "import sys; sys.path.insert(0, 'backend'); "
            "from core import config, auth; "
            "assert config.SAGE_JWT_ALGORITHMS == ['RS256'], config.SAGE_JWT_ALGORITHMS; "
            "assert config.SAGE_ALLOWED_ORIGINS == [], config.SAGE_ALLOWED_ORIGINS; "
            "auth.verify_production_boot_guards()"
        )
        proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("RS256", proc.stderr + proc.stdout)

    def test_dev_auth_rejected_in_production(self):
        with patch.object(auth_mod, "IS_PRODUCTION", True):
            with self.assertRaises(HTTPException) as ctx:
                DevAuthenticationProvider().authenticate_token("manager_token")
            self.assertEqual(ctx.exception.status_code, 401)


class TestBatch1AuthorizationAndScope(unittest.TestCase):
    def test_unknown_permission_and_unknown_role_denied(self):
        ident = UserIdentity(
            user_id="u1",
            tenant_id="tenant_A",
            workspace_id="workspace_A",
            status=UserStatus.ACTIVE,
            roles=["SUPER_UNKNOWN_ROLE"],
            assigned_plants=["plant_A"],
        )
        scope = AuthorizationScope(tenant_id="tenant_A", workspace_id="workspace_A", plant_id="plant_A")
        dec_perm = authorization_service.evaluate(
            AuthorizationContext(identity=ident, required_permission="nonexistent.perm", scope=scope)
        )
        self.assertEqual(dec_perm.effect, AuthzDecisionEffect.DENY)
        self.assertEqual(dec_perm.reason_code, AuthzReasonCode.UNKNOWN_PERMISSION)

        dec_role = authorization_service.evaluate(
            AuthorizationContext(identity=ident, required_permission="action.read", scope=scope)
        )
        self.assertEqual(dec_role.effect, AuthzDecisionEffect.DENY)

    def test_admin_dual_role_cannot_override_operational_separation(self):
        ident = UserIdentity(
            user_id="dual_01",
            tenant_id="tenant_A",
            workspace_id="workspace_A",
            status=UserStatus.ACTIVE,
            roles=["ADMINISTRATOR", "OPERATOR"],
            assigned_plants=["plant_A"],
        )
        scope = AuthorizationScope(tenant_id="tenant_A", workspace_id="workspace_A", plant_id="plant_A")
        dec = authorization_service.evaluate(
            AuthorizationContext(identity=ident, required_permission="action.create", scope=scope)
        )
        self.assertEqual(dec.effect, AuthzDecisionEffect.DENY)
        self.assertEqual(dec.reason_code, AuthzReasonCode.ADMIN_OPERATIONAL_OVERRIDE_DISALLOWED)

    def test_empty_tenant_workspace_and_plant_denied(self):
        scope = AuthorizationScope(tenant_id="tenant_A", workspace_id="workspace_A", plant_id="plant_A")
        for bad_ident in (
            UserIdentity(user_id="u1", tenant_id="", workspace_id="workspace_A", status=UserStatus.ACTIVE, roles=["VIEWER"], assigned_plants=["plant_A"]),
            UserIdentity(user_id="u2", tenant_id="tenant_A", workspace_id="", status=UserStatus.ACTIVE, roles=["VIEWER"], assigned_plants=["plant_A"]),
            UserIdentity(user_id="u3", tenant_id="tenant_A", workspace_id="workspace_A", status=UserStatus.ACTIVE, roles=["VIEWER"], assigned_plants=[]),
        ):
            dec = authorization_service.evaluate(
                AuthorizationContext(identity=bad_ident, required_permission="telemetry.read", scope=scope)
            )
            self.assertEqual(dec.effect, AuthzDecisionEffect.DENY)

    def test_wildcard_target_plant_and_workspace_denied(self):
        ident = UserIdentity(
            user_id="admin_wc",
            tenant_id="tenant_A",
            workspace_id="workspace_A",
            status=UserStatus.ACTIVE,
            roles=["VIEWER"],
            assigned_plants=["*"],
        )
        dec_plant = authorization_service.evaluate(
            AuthorizationContext(
                identity=ident,
                required_permission="telemetry.read",
                scope=AuthorizationScope(tenant_id="tenant_A", workspace_id="workspace_A", plant_id="*"),
            )
        )
        self.assertEqual(dec_plant.effect, AuthzDecisionEffect.DENY)

        dec_ws = authorization_service.evaluate(
            AuthorizationContext(
                identity=ident,
                required_permission="telemetry.read",
                scope=AuthorizationScope(tenant_id="tenant_A", workspace_id="*", plant_id="plant_A"),
            )
        )
        self.assertEqual(dec_ws.effect, AuthzDecisionEffect.DENY)

    def test_verification_service_empty_plant_admin_fails_closed(self):
        admin_no_plant = Identity(
            user_id="admin_empty",
            tenant_id="tenant_A",
            workspace_id="workspace_A",
            roles=["ADMINISTRATOR"],
            assigned_plants=[],
            status="ACTIVE",
        )
        svc = VerificationService()
        self.assertEqual(svc._get_authorized_plants(admin_no_plant), set())


class TestBatch1RouteProtection(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.patchers = [
            patch.object(auth_mod, "IS_PRODUCTION", True),
            patch.object(auth_mod, "SAGE_AUTH_ENABLED", True),
            patch.object(auth_mod, "SAGE_AUTH_PROVIDER", "jwt"),
            patch.object(auth_mod, "SAGE_SECRET_KEY", TEST_SECRET),
            patch.object(auth_mod, "SAGE_AUTH_ISSUER", TEST_ISSUER),
            patch.object(auth_mod, "SAGE_AUTH_AUDIENCE", TEST_AUDIENCE),
            patch.object(auth_mod, "SAGE_JWT_ALGORITHMS", ["HS256"]),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self):
        for p in reversed(self.patchers):
            p.stop()

    def test_digital_twin_endpoints_require_auth_and_permissions(self):
        # Unauthenticated read & write must fail closed with 401
        self.assertEqual(self.client.get("/api/v3/digital-twin/entities/ent_1").status_code, 401)
        self.assertEqual(self.client.post("/api/v3/digital-twin/snapshot", json={}).status_code, 401)
        self.assertEqual(self.client.post("/api/v3/digital-twin/validate").status_code, 401)

        # VIEWER cannot perform digital_twin.manage write (403)
        viewer_tok = _make_jwt({"roles": ["VIEWER"], "assigned_plants": ["plant_A"]})
        resp = self.client.post(
            "/api/v3/digital-twin/snapshot",
            headers={"Authorization": f"Bearer {viewer_tok}"},
            json={"snapshot_timestamp": "2026-10-01T00:00:00Z", "entity_ids": []},
        )
        self.assertEqual(resp.status_code, 403)

    def test_policy_routes_prevent_global_and_cross_tenant_mutation(self):
        mgr_tok = _make_jwt({"tenant_id": "tenant_A", "workspace_id": "workspace_A", "roles": ["PLANT_MANAGER"], "assigned_plants": ["plant_A"]})
        sec_a_tok = _make_jwt({"tenant_id": "tenant_A", "workspace_id": "workspace_A", "roles": ["SECURITY_ADMIN"], "assigned_plants": ["plant_A"]})

        # Generic manager lacks policy.manage
        resp_mgr = self.client.post(
            "/api/v3/policies/POL-DEFAULT-SHUTDOWN-DENY/disable",
            headers={"Authorization": f"Bearer {mgr_tok}"},
        )
        self.assertEqual(resp_mgr.status_code, 403)

        # Tenant A security admin cannot disable global shutdown policy
        resp_global = self.client.post(
            "/api/v3/policies/POL-DEFAULT-SHUTDOWN-DENY/disable",
            headers={"Authorization": f"Bearer {sec_a_tok}"},
        )
        self.assertEqual(resp_global.status_code, 403)

        # Tenant A security admin cannot create a policy targeting tenant B
        cross_policy = Policy(
            policy_id="POL-CROSS-B",
            policy_version="1.0",
            name="Cross Tenant Attempt",
            description="Must be blocked",
            status=PolicyLifecycle.ACTIVE,
            priority=50,
            scope={"tenant_id": "tenant_B"},
            rules=[
                PolicyRule(
                    rule_id="r1",
                    name="Allow",
                    conditions=[PolicyCondition(field=PolicyConditionCategory.DATA_MODE, operator=PolicyOperator.EQUALS, value="REAL")],
                    effect=PolicyEffect.ALLOW,
                    explanation="test",
                )
            ],
        )
        resp_cross = self.client.post(
            "/api/v3/policies",
            headers={"Authorization": f"Bearer {sec_a_tok}"},
            json=cross_policy.model_dump(),
        )
        self.assertEqual(resp_cross.status_code, 403)

    def test_database_routes_require_explicit_admin_permissions(self):
        op_tok = _make_jwt({"roles": ["OPERATOR"], "assigned_plants": ["plant_A"]})
        resp = self.client.post(
            "/api/v3/database/connections",
            headers={"Authorization": f"Bearer {op_tok}"},
            json={"database_type": "SQLITE", "database": ":memory:"},
        )
        self.assertEqual(resp.status_code, 403)

        # Caller cannot query another workspace via query parameter
        resp_ws = self.client.get(
            "/api/v3/database/connections?workspace_id=workspace_B",
            headers={"Authorization": f"Bearer {op_tok}"},
        )
        self.assertEqual(resp_ws.status_code, 403)

    def test_predictive_maintenance_and_blast_radius_do_not_crash_on_authorization(self):
        viewer_tok = _make_jwt({"roles": ["VIEWER"], "assigned_plants": ["plant_A"]})
        # VIEWER lacks analyze permission -> clean 403 (not AttributeError on is_allowed())
        resp_pm = self.client.post(
            "/v3/predictive-maintenance/analyze",
            headers={"Authorization": f"Bearer {viewer_tok}"},
            json={"asset_id": "asset_1"},
        )
        self.assertEqual(resp_pm.status_code, 403)

        resp_br = self.client.post(
            "/v3/blast-radius/analyze",
            headers={"Authorization": f"Bearer {viewer_tok}"},
            json={"source_entity_id": "ent_1"},
        )
        self.assertEqual(resp_br.status_code, 403)


class TestBatch1OutcomeLearningPlantIsolation(unittest.TestCase):
    def test_list_and_metrics_enforce_plant_scope_when_plant_id_omitted(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "learning_test.sqlite")
            repo = OutcomeLearningRepository(db_path=db_path)
            v_repo = VerificationRepository(db_path=db_path)
            svc = OutcomeEvaluationService(repository=repo, verification_repository=v_repo, enabled=True)

            ident_a = Identity(
                user_id="user_a",
                tenant_id="tenant_A",
                workspace_id="workspace_A",
                roles=["VIEWER"],
                assigned_plants=["plant_A"],
                status="ACTIVE",
            )
            ident_b = Identity(
                user_id="user_b",
                tenant_id="tenant_A",
                workspace_id="workspace_A",
                roles=["PLANT_MANAGER"],
                assigned_plants=["plant_B"],
                status="ACTIVE",
            )
            ident_empty = Identity(
                user_id="user_empty",
                tenant_id="tenant_A",
                workspace_id="workspace_A",
                roles=["VIEWER"],
                assigned_plants=[],
                status="ACTIVE",
            )

            snap_b = PredictionSnapshot(
                prediction_id="pred_b_1",
                prediction_type=PredictionType.DEMAND_FORECAST,
                target_reference="sku_b",
                predicted_at="2026-10-01T00:00:00Z",
                expected_value=100.0,
                expected_unit="units",
                prediction_provenance="test",
                data_mode=DataMode.REAL,
                tenant_id="tenant_A",
                workspace_id="workspace_A",
                plant_id="plant_B",
            )
            svc.record_prediction_snapshot(ident_b, snap_b)

            # User A (plant_A only) listing with plant_id=None must NOT see plant_B
            items_a = svc.list_prediction_snapshots(ident_a, plant_id=None)
            self.assertEqual([i.prediction_id for i in items_a], [])

            # User with empty assigned_plants must fail closed
            with self.assertRaises(OutcomeEvaluationScopeMismatchError):
                svc.list_prediction_snapshots(ident_empty, plant_id=None)
            with self.assertRaises(OutcomeEvaluationScopeMismatchError):
                svc.get_aggregate_metrics(ident_empty, prediction_type=PredictionType.DEMAND_FORECAST)


class TestBatch1FinalVerificationRegressions(unittest.TestCase):
    """Regression tests added during Batch 1 Final Verification Gate."""

    def test_digital_twin_wildcard_permission_denied(self):
        ident = UserIdentity(
            user_id="mgr_dt",
            tenant_id="tenant_A",
            workspace_id="workspace_A",
            status=UserStatus.ACTIVE,
            roles=["PLANT_MANAGER"],
            assigned_plants=["plant_A"],
        )
        scope = AuthorizationScope(tenant_id="tenant_A", workspace_id="workspace_A", plant_id="plant_A")
        dec_wc = authorization_service.evaluate(
            AuthorizationContext(identity=ident, required_permission="digital_twin.*", scope=scope)
        )
        self.assertEqual(dec_wc.effect, AuthzDecisionEffect.DENY)
        self.assertEqual(dec_wc.reason_code, AuthzReasonCode.UNKNOWN_PERMISSION)

        for concrete in ("digital_twin.read", "digital_twin.manage", "digital_twin.scenario"):
            dec = authorization_service.evaluate(
                AuthorizationContext(identity=ident, required_permission=concrete, scope=scope)
            )
            self.assertEqual(dec.effect, AuthzDecisionEffect.ALLOW)

    def test_policy_store_blocks_global_and_cross_tenant_overwrite(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = PolicyStore(db_path=os.path.join(tmpdir, "policies.sqlite"))
            rule = PolicyRule(
                rule_id="r1",
                name="Test",
                conditions=[PolicyCondition(field=PolicyConditionCategory.DATA_MODE, operator=PolicyOperator.EQUALS, value="REAL")],
                effect=PolicyEffect.DENY,
                explanation="test",
            )
            global_pol = Policy(
                policy_id="POL-DEFAULT-SHUTDOWN-DENY",
                policy_version="1.0",
                name="Global Freeze",
                description="Global",
                status=PolicyLifecycle.ACTIVE,
                priority=100,
                scope={},
                rules=[rule],
            )
            store.save_policy(global_pol)

            spoof_global = global_pol.model_copy(deep=True)
            spoof_global.scope = {"tenant_id": "tenant_A"}
            with self.assertRaises(PermissionError):
                store.save_policy(spoof_global)

            pol_a = Policy(
                policy_id="POL-SHARED-ID",
                policy_version="1.0",
                name="Tenant A Policy",
                description="A",
                status=PolicyLifecycle.ACTIVE,
                priority=50,
                scope={"tenant_id": "tenant_A"},
                rules=[rule],
            )
            store.save_policy(pol_a)

            pol_b = pol_a.model_copy(deep=True)
            pol_b.scope = {"tenant_id": "tenant_B"}
            with self.assertRaises(PermissionError):
                store.save_policy(pol_b)

    def test_policy_api_blocks_global_policy_id_collision(self):
        client = TestClient(app)
        with patch.multiple(
            auth_mod,
            IS_PRODUCTION=True,
            SAGE_AUTH_ENABLED=True,
            SAGE_AUTH_PROVIDER="jwt",
            SAGE_SECRET_KEY=TEST_SECRET,
            SAGE_AUTH_ISSUER=TEST_ISSUER,
            SAGE_AUTH_AUDIENCE=TEST_AUDIENCE,
            SAGE_JWT_ALGORITHMS=["HS256"],
        ):
            sec_a_tok = _make_jwt({"tenant_id": "tenant_A", "workspace_id": "workspace_A", "roles": ["SECURITY_ADMIN"], "assigned_plants": ["plant_A"]})
            overwrite = Policy(
                policy_id="POL-DEFAULT-SHUTDOWN-DENY",
                policy_version="1.0",
                name="Attempted Tenant Override",
                description="Must fail with 403",
                status=PolicyLifecycle.ACTIVE,
                priority=100,
                scope={"tenant_id": "tenant_A"},
                rules=[
                    PolicyRule(
                        rule_id="r_allow",
                        name="Allow All",
                        conditions=[PolicyCondition(field=PolicyConditionCategory.DATA_MODE, operator=PolicyOperator.EQUALS, value="REAL")],
                        effect=PolicyEffect.ALLOW,
                        explanation="evil",
                    )
                ],
            )
            resp = client.post(
                "/api/v3/policies",
                headers={"Authorization": f"Bearer {sec_a_tok}"},
                json=overwrite.model_dump(),
            )
            self.assertEqual(resp.status_code, 403)
            # Confirm global shutdown policy remains intact and DENY
            live = policy_service.store.get_policy("POL-DEFAULT-SHUTDOWN-DENY", "1.0")
            self.assertIsNotNone(live)
            self.assertFalse((live.scope or {}).get("tenant_id"))

    def test_digital_twin_repository_persistence_isolation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = DigitalTwinRepository(db_path=os.path.join(tmpdir, "dt.sqlite"))
            self.assertIsNone(repo.get_twin_state("", "ent_1", "workspace_A"))
            self.assertIsNone(repo.get_twin_state("tenant_A", "ent_1", ""))
            self.assertEqual(repo.list_twin_states("   ", workspace_id="workspace_A", include_all_plants=True), ([], 0))
            self.assertEqual(repo.list_twin_states("tenant_A", workspace_id="", include_all_plants=True), ([], 0))
            self.assertEqual(repo.list_twin_states("tenant_A", workspace_id="workspace_A"), ([], 0))
            self.assertIsNone(repo.get_snapshot("", "snap_1", "workspace_A"))
            self.assertIsNone(repo.get_snapshot("tenant_A", "snap_1", ""))
            self.assertIsNone(repo.get_scenario("", "scen_1", "workspace_A"))
            self.assertIsNone(repo.get_scenario("tenant_A", "scen_1", ""))
            self.assertEqual(repo.get_all_entity_ids("", "workspace_A", include_all_plants=True), [])
            self.assertEqual(repo.get_all_entity_ids("tenant_A", "", include_all_plants=True), [])
            self.assertEqual(repo.get_all_entity_ids("tenant_A", "workspace_A"), [])

            now = "2026-10-01T00:00:00Z"
            repo.upsert_twin_state(
                twin_id="twin_1", entity_id="ent_1", tenant_id="tenant_A",
                workspace_id="workspace_A", plant_id="plant_A", entity_type="MACHINE",
                state_version=1, observed_at=now, effective_at=now, recorded_at=now,
                freshness="FRESH", conflict_state="NONE", metadata={}, properties=[],
            )
            with self.assertRaises(PermissionError):
                repo.upsert_twin_state(
                    twin_id="twin_1", entity_id="ent_1", tenant_id="tenant_B",
                    workspace_id="workspace_B", plant_id="plant_B", entity_type="MACHINE",
                    state_version=2, observed_at=now, effective_at=now, recorded_at=now,
                    freshness="FRESH", conflict_state="NONE", metadata={}, properties=[],
                )
            with self.assertRaises(PermissionError):
                repo.upsert_twin_state(
                    twin_id="twin_1", entity_id="ent_1", tenant_id="tenant_A",
                    workspace_id="workspace_B", plant_id="plant_A", entity_type="MACHINE",
                    state_version=2, observed_at=now, effective_at=now, recorded_at=now,
                    freshness="FRESH", conflict_state="NONE", metadata={}, properties=[],
                )
            self.assertIsNone(repo.get_twin_state("tenant_B", "ent_1", "workspace_B"))
            self.assertIsNone(repo.get_twin_state("tenant_A", "ent_1", "workspace_B"))
            self.assertEqual(repo.get_twin_state("tenant_A", "ent_1", "workspace_A")["state_version"], 1)

            repo.create_snapshot(
                snapshot_id="snap_a", tenant_id="tenant_A", workspace_id="workspace_A",
                plant_id="plant_A", snapshot_timestamp=now, entity_count=0,
                created_at=now, created_by="u_a", description="A", metadata={}, entries=[],
            )
            with self.assertRaises(PermissionError):
                repo.create_scenario(
                    scenario_id="scen_b", tenant_id="tenant_B", workspace_id="workspace_B",
                    base_snapshot_id="snap_a", name="Cross", description="Cross",
                    created_at=now, created_by="u_b", metadata={}, overrides=[],
                )
            with self.assertRaises(PermissionError):
                repo.create_scenario(
                    scenario_id="scen_ws_b", tenant_id="tenant_A", workspace_id="workspace_B",
                    base_snapshot_id="snap_a", name="CrossWS", description="CrossWS",
                    created_at=now, created_by="u_a2", metadata={}, overrides=[],
                )

    def test_action_store_persistence_isolation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = ActionStore(db_path=os.path.join(tmpdir, "actions.sqlite"))
            act_a = Action(
                action_id="act_iso_1",
                tenant_id="tenant_A",
                workspace_id="workspace_A",
                session_id="sess_A",
                action_type=ActionType.ADJUST_REORDER_POINT,
                version="1.0",
                target=ActionTarget(resource_type=ResourceType.SKU, resource_id="SKU-1", plant_id="plant_A"),
                parameters={"new_reorder_point": 100},
                reason=ActionReason(summary="Test action summary", justification="Test isolation verification", reason_code="TEST"),
                system_risk_level=RiskLevel.LOW,
                estimated_cost=CostEstimate(value=10.0, currency="USD"),
                data_mode="REAL",
                status=ActionStatus.PROPOSED,
            )
            store.save(act_a)

            self.assertIsNone(store.get_by_id("act_iso_1", ""))
            self.assertIsNone(store.get_by_id("act_iso_1", "tenant_B"))
            self.assertIsNone(store.get_by_scope("act_iso_1", "tenant_A", "workspace_B"))
            self.assertEqual(store.list_actions(""), ([], 0))

            act_b = act_a.model_copy(deep=True)
            act_b.tenant_id = "tenant_B"
            with self.assertRaises(PermissionError):
                store.save(act_b)

            with self.assertRaises(ValueError):
                store.update_status("act_iso_1", ActionStatus.APPROVED)

            self.assertIsNone(store.update_status("act_iso_1", "tenant_B", ActionStatus.APPROVED))
            self.assertEqual(store.get_by_id("act_iso_1", "tenant_A").status, ActionStatus.PROPOSED)

    def test_ledger_repository_empty_and_cross_tenant_isolation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = SQLiteAuditLedgerRepository(db_path=os.path.join(tmpdir, "ledger.sqlite"))
            actor = LedgerActor(actor_type=ActorType.USER, actor_id="user_a", roles=["OPERATOR"])
            evt_empty = LedgerEvent(event_type="TEST_EVENT", category=EventCategory.SYSTEM, event_status=EventStatus.SUCCESS, tenant_id="", workspace_id="ws", actor=actor)
            with self.assertRaises(ValueError):
                repo.append(evt_empty)

            evt_a = LedgerEvent(event_id="evt_iso_a", event_type="TEST_EVENT", category=EventCategory.SYSTEM, event_status=EventStatus.SUCCESS, tenant_id="tenant_A", workspace_id="workspace_A", actor=actor)
            repo.append(evt_a)

            self.assertIsNone(repo.get_by_id("evt_iso_a", ""))
            self.assertIsNone(repo.get_by_id("evt_iso_a", "tenant_B"))
            self.assertEqual(repo.query("", {}), ([], 0))
            self.assertEqual(repo.get_timeline("tenant_B", action_id="act_1"), [])
            self.assertEqual(repo.get_decision_events("act_1", ""), [])

    def test_sop_rag_lifecycle_uses_authoritative_rbac_for_jwt_admin(self):
        client = TestClient(app)
        with patch.multiple(
            auth_mod,
            IS_PRODUCTION=True,
            SAGE_AUTH_ENABLED=True,
            SAGE_AUTH_PROVIDER="jwt",
            SAGE_SECRET_KEY=TEST_SECRET,
            SAGE_AUTH_ISSUER=TEST_ISSUER,
            SAGE_AUTH_AUDIENCE=TEST_AUDIENCE,
            SAGE_JWT_ALGORITHMS=["HS256"],
        ):
            # Spoofed permissions claim on VIEWER JWT must NOT grant sop_rag.admin
            spoof_viewer = _make_jwt({"roles": ["VIEWER"], "permissions": ["sop_rag.admin"], "assigned_plants": ["plant_A"]})
            resp_spoof = client.patch(
                "/api/v3/sop-rag/documents/nonexistent/lifecycle?new_status=PUBLISHED&version=1.0",
                headers={"Authorization": f"Bearer {spoof_viewer}"},
            )
            self.assertEqual(resp_spoof.status_code, 403)

            # Legitimate JWT ADMINISTRATOR (permissions=[] on Identity) must pass authz and reach 404 (not 403!)
            admin_tok = _make_jwt({"roles": ["ADMINISTRATOR"], "assigned_plants": ["plant_A"]})
            resp_admin = client.patch(
                "/api/v3/sop-rag/documents/nonexistent/lifecycle?new_status=PUBLISHED&version=1.0",
                headers={"Authorization": f"Bearer {admin_tok}"},
            )
            self.assertEqual(resp_admin.status_code, 404)

    def test_confidence_uncertainty_entity_summary_enforces_plant_scope(self):
        client = TestClient(app)
        with patch.multiple(
            auth_mod,
            IS_PRODUCTION=True,
            SAGE_AUTH_ENABLED=True,
            SAGE_AUTH_PROVIDER="jwt",
            SAGE_SECRET_KEY=TEST_SECRET,
            SAGE_AUTH_ISSUER=TEST_ISSUER,
            SAGE_AUTH_AUDIENCE=TEST_AUDIENCE,
            SAGE_JWT_ALGORITHMS=["HS256"],
        ):
            empty_plant_tok = _make_jwt({"roles": ["VIEWER"], "assigned_plants": []})
            resp = client.get(
                "/api/v3/confidence-uncertainty/entity/ent_1/summary",
                headers={"Authorization": f"Bearer {empty_plant_tok}"},
            )
            self.assertEqual(resp.status_code, 403)

    def test_jwt_provider_resolves_runtime_config_and_rejects_empty_override(self):
        with patch.multiple(
            auth_mod,
            IS_PRODUCTION=True,
            SAGE_AUTH_ENABLED=True,
            SAGE_AUTH_PROVIDER="jwt",
            SAGE_SECRET_KEY=TEST_SECRET,
            SAGE_AUTH_ISSUER=TEST_ISSUER,
            SAGE_AUTH_AUDIENCE=TEST_AUDIENCE,
            SAGE_JWT_ALGORITHMS=["HS256"],
        ):
            provider = JWTAuthenticationProvider()
            valid_tok = _make_jwt({"tenant_id": "tenant_A", "workspace_id": "workspace_A", "roles": ["VIEWER"], "assigned_plants": ["plant_A"]})
            ident = provider.authenticate_token(valid_tok)
            self.assertEqual(ident.tenant_id, "tenant_A")
            self.assertEqual(ident.workspace_id, "workspace_A")

            wrong_iss_tok = _make_jwt({"iss": "https://wrong.issuer.test"})
            with self.assertRaises(HTTPException) as iss_ctx:
                provider.authenticate_token(wrong_iss_tok)
            self.assertEqual(iss_ctx.exception.status_code, 401)

            wrong_aud_tok = _make_jwt({"aud": "wrong_audience"})
            with self.assertRaises(HTTPException) as aud_ctx:
                provider.authenticate_token(wrong_aud_tok)
            self.assertEqual(aud_ctx.exception.status_code, 401)

            # Explicit empty secret_key override MUST still fail closed (never fall back to module secret)
            empty_provider = JWTAuthenticationProvider(secret_key="")
            with self.assertRaises(HTTPException) as empty_ctx:
                empty_provider.authenticate_token(valid_tok)
            self.assertEqual(empty_ctx.exception.status_code, 401)

    def test_production_boot_guard_ordering_checks_secret_before_issuer(self):
        with patch.multiple(
            auth_mod,
            IS_PRODUCTION=True,
            SAGE_AUTH_ENABLED=True,
            SAGE_AUTH_PROVIDER="jwt",
            SAGE_SECRET_KEY="",
            SAGE_AUTH_ISSUER="",
            SAGE_AUTH_AUDIENCE="",
            SAGE_JWT_ALGORITHMS=["HS256"],
            SAGE_DEBUG=False,
            SAGE_ALLOWED_ORIGINS=["https://app.sagecommand.io"],
        ):
            with self.assertRaises(RuntimeError) as ctx:
                verify_production_boot_guards()
            self.assertIn("SAGE_SECRET_KEY", str(ctx.exception))

        # Once secret is valid, missing issuer fails before audience
        with patch.multiple(
            auth_mod,
            IS_PRODUCTION=True,
            SAGE_AUTH_ENABLED=True,
            SAGE_AUTH_PROVIDER="jwt",
            SAGE_SECRET_KEY=TEST_SECRET,
            SAGE_AUTH_ISSUER="",
            SAGE_AUTH_AUDIENCE="",
            SAGE_JWT_ALGORITHMS=["HS256"],
            SAGE_DEBUG=False,
            SAGE_ALLOWED_ORIGINS=["https://app.sagecommand.io"],
        ):
            with self.assertRaises(RuntimeError) as ctx_iss:
                verify_production_boot_guards()
            self.assertIn("SAGE_AUTH_ISSUER", str(ctx_iss.exception))

    def test_pm_and_blast_radius_routes_serialize_non_string_authz_reason_safely(self):
        from unittest.mock import MagicMock
        try:
            from api import predictive_maintenance_routes as pm_routes
            from api import blast_radius_routes as br_routes
        except ModuleNotFoundError:
            from backend.api import predictive_maintenance_routes as pm_routes
            from backend.api import blast_radius_routes as br_routes

        client = TestClient(app)
        deny_mock = MagicMock()
        deny_mock.effect = AuthzDecisionEffect.DENY
        deny_mock.reason = MagicMock()  # Non-JSON-serializable object

        with patch.multiple(
            auth_mod,
            IS_PRODUCTION=True,
            SAGE_AUTH_ENABLED=True,
            SAGE_AUTH_PROVIDER="jwt",
            SAGE_SECRET_KEY=TEST_SECRET,
            SAGE_AUTH_ISSUER=TEST_ISSUER,
            SAGE_AUTH_AUDIENCE=TEST_AUDIENCE,
            SAGE_JWT_ALGORITHMS=["HS256"],
        ), patch.object(pm_routes.authorization_service, "evaluate", return_value=deny_mock), \
             patch.object(br_routes.authorization_service, "evaluate", return_value=deny_mock):
            tok = _make_jwt({"tenant_id": "tenant_A", "workspace_id": "workspace_A", "roles": ["VIEWER"], "assigned_plants": ["plant_A"]})
            headers = {"Authorization": f"Bearer {tok}"}

            r_pm_post = client.post("/v3/predictive-maintenance/analyze", headers=headers, json={"asset_id": "asset_1"})
            self.assertEqual(r_pm_post.status_code, 403)
            self.assertEqual(r_pm_post.json()["detail"], "Authorization denied.")

            r_pm_get = client.get("/v3/predictive-maintenance/assessment/pm_1", headers=headers)
            self.assertEqual(r_pm_get.status_code, 403)
            self.assertEqual(r_pm_get.json()["detail"], "Authorization denied.")

            r_pm_list = client.get("/v3/predictive-maintenance/assessments", headers=headers)
            self.assertEqual(r_pm_list.status_code, 403)
            self.assertEqual(r_pm_list.json()["detail"], "Authorization denied.")

            r_br_post = client.post("/v3/blast-radius/analyze", headers=headers, json={"source_entity_id": "ent_1"})
            self.assertEqual(r_br_post.status_code, 403)
            self.assertEqual(r_br_post.json()["detail"], "Authorization denied.")

            r_br_get = client.get("/v3/blast-radius/bra_1", headers=headers)
            self.assertEqual(r_br_get.status_code, 403)
            self.assertEqual(r_br_get.json()["detail"], "Authorization denied.")

    def test_database_routes_deny_manager_and_high_clearance_without_admin_permission(self):
        client = TestClient(app)
        with patch.multiple(
            auth_mod,
            IS_PRODUCTION=True,
            SAGE_AUTH_ENABLED=True,
            SAGE_AUTH_PROVIDER="jwt",
            SAGE_SECRET_KEY=TEST_SECRET,
            SAGE_AUTH_ISSUER=TEST_ISSUER,
            SAGE_AUTH_AUDIENCE=TEST_AUDIENCE,
            SAGE_JWT_ALGORITHMS=["HS256"],
        ):
            mgr_high_clearance = _make_jwt({
                "tenant_id": "tenant_A",
                "workspace_id": "workspace_A",
                "roles": ["PLANT_MANAGER", "MANAGER"],
                "clearance_level": 5,
                "assigned_plants": ["*"],
            })
            resp = client.post(
                "/api/v3/database/connections/conn_target/revoke",
                headers={"Authorization": f"Bearer {mgr_high_clearance}"},
            )
            self.assertEqual(resp.status_code, 403)
            self.assertEqual(resp.json()["detail"]["reason_code"], "INSUFFICIENT_ROLE_PERMISSIONS")
            self.assertEqual(resp.json()["detail"]["required_permission"], "database.connection.admin")

    def test_cross_tenant_and_inactive_identity_remain_denied_on_batch1_routes(self):
        client = TestClient(app)
        with patch.multiple(
            auth_mod,
            IS_PRODUCTION=True,
            SAGE_AUTH_ENABLED=True,
            SAGE_AUTH_PROVIDER="jwt",
            SAGE_SECRET_KEY=TEST_SECRET,
            SAGE_AUTH_ISSUER=TEST_ISSUER,
            SAGE_AUTH_AUDIENCE=TEST_AUDIENCE,
            SAGE_JWT_ALGORITHMS=["HS256"],
        ):
            inactive_tok = _make_jwt({"status": "PENDING", "roles": ["ADMINISTRATOR"], "assigned_plants": ["*"]})
            r_inactive = client.post(
                "/api/v3/database/connections",
                headers={"Authorization": f"Bearer {inactive_tok}"},
                json={"database_type": "SQLITE", "database": ":memory:"},
            )
            self.assertEqual(r_inactive.status_code, 403)

            tenant_a_tok = _make_jwt({"tenant_id": "tenant_A", "workspace_id": "workspace_A", "roles": ["ANALYST"], "assigned_plants": ["plant_A"]})
            r_cross_sf = client.post(
                "/api/v3/sensor-fusion/analyze",
                headers={"Authorization": f"Bearer {tenant_a_tok}"},
                json={
                    "tenant_id": "tenant_B",
                    "workspace_id": "workspace_A",
                    "plant_id": "plant_A",
                    "target_entity_id": "MCH-1",
                    "assessment_timestamp": "2026-10-01T00:00:00Z",
                    "observations": [],
                },
            )
            self.assertEqual(r_cross_sf.status_code, 403)

            r_cross_plant_sim = client.post(
                "/api/v3/what-if-simulation/analyze",
                headers={"Authorization": f"Bearer {tenant_a_tok}"},
                json={
                    "tenant_id": "tenant_A",
                    "workspace_id": "workspace_A",
                    "plant_id": "plant_B",
                    "scenario_name": "Cross Plant Denied",
                    "variables": [],
                },
            )
            self.assertEqual(r_cross_plant_sim.status_code, 403)


class TestBatch1SecurityClosure(unittest.TestCase):
    """Security closure regressions using real SQLite files, separate store instances,
    concurrent threads, trigger-induced DB failures, and real FastAPI routes."""

    @staticmethod
    def _make_action(action_id: str, tenant_id: str, workspace_id: str, idempotency_key: str = None) -> Action:
        return Action(
            action_id=action_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            session_id=f"sess_{tenant_id}_{workspace_id}",
            action_type=ActionType.ADJUST_REORDER_POINT,
            version="1.0",
            target=ActionTarget(resource_type=ResourceType.SKU, resource_id="SKU-CL-1", plant_id="plant_A"),
            parameters={"new_reorder_point": 120},
            reason=ActionReason(summary="Closure test action", justification="Atomic isolation test", reason_code="TEST"),
            system_risk_level=RiskLevel.LOW,
            estimated_cost=CostEstimate(value=25.0, currency="USD"),
            data_mode="REAL",
            status=ActionStatus.PROPOSED,
            idempotency_key=idempotency_key,
        )

    @staticmethod
    def _make_policy(policy_id: str, version: str, scope: dict, name: str = "Scoped Policy") -> Policy:
        return Policy(
            policy_id=policy_id,
            policy_version=version,
            name=name,
            description="Security closure test policy",
            status=PolicyLifecycle.ACTIVE,
            priority=50,
            scope=scope,
            rules=[
                PolicyRule(
                    rule_id="r_closure",
                    name="Test rule",
                    conditions=[
                        PolicyCondition(
                            field=PolicyConditionCategory.DATA_MODE,
                            operator=PolicyOperator.EQUALS,
                            value="REAL",
                        )
                    ],
                    effect=PolicyEffect.HOLD,
                    explanation="closure verification",
                )
            ],
        )

    def _build_dt_stack(self, tmpdir: str):
        try:
            from services.digital_twin_service import DigitalTwinService
            from services.ontology_repository import SQLiteOntologyRepository
            from services.ontology_service import OntologyService
            from services.knowledge_graph_repository import SQLiteKnowledgeGraphRepository
            from services.knowledge_graph_service import KnowledgeGraphService
            from data.schemas.ontology_contract import EntityType, RelationshipType
        except ModuleNotFoundError:
            from backend.services.digital_twin_service import DigitalTwinService
            from backend.services.ontology_repository import SQLiteOntologyRepository
            from backend.services.ontology_service import OntologyService
            from backend.services.knowledge_graph_repository import SQLiteKnowledgeGraphRepository
            from backend.services.knowledge_graph_service import KnowledgeGraphService
            from backend.data.schemas.ontology_contract import EntityType, RelationshipType

        dt_repo = DigitalTwinRepository(db_path=os.path.join(tmpdir, "dt.sqlite"))
        onto_repo = SQLiteOntologyRepository(db_path=os.path.join(tmpdir, "onto.sqlite"))
        onto_svc = OntologyService(repo=onto_repo)
        kg_repo = SQLiteKnowledgeGraphRepository(db_path=os.path.join(tmpdir, "kg.sqlite"))
        kg_svc = KnowledgeGraphService(repo=kg_repo, ontology_svc=onto_svc)
        dt_svc = DigitalTwinService(repo=dt_repo, ontology_svc=onto_svc, kg_svc=kg_svc)
        return dt_repo, onto_svc, kg_svc, dt_svc, EntityType, RelationshipType

    def test_action_store_two_tenants_same_id_separate_instances(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = os.path.join(tmpdir, "actions_shared.sqlite")
            store_a = ActionStore(db_path=db_file)
            store_b = ActionStore(db_path=db_file)

            act_a = self._make_action("act_shared_tenant", "tenant_A", "workspace_A", idempotency_key="idem_1")
            store_a.save(act_a)

            act_b = self._make_action("act_shared_tenant", "tenant_B", "workspace_B", idempotency_key="idem_1")
            with self.assertRaises(PermissionError):
                store_b.save(act_b)

            # store_b cache was not poisoned by the rejected write, and tenant A remains intact
            self.assertNotIn("act_shared_tenant", store_b._actions)
            self.assertNotIn("tenant_B:workspace_B:idem_1", store_b._idempotency_cache)
            persisted = store_b.get_by_id("act_shared_tenant", "tenant_A")
            self.assertIsNotNone(persisted)
            self.assertEqual(persisted.tenant_id, "tenant_A")
            self.assertIsNone(store_b.check_idempotency("tenant_B", "idem_1", workspace_id="workspace_B"))

    def test_action_store_same_tenant_different_workspace_isolation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = os.path.join(tmpdir, "actions_ws.sqlite")
            store_a = ActionStore(db_path=db_file)
            store_b = ActionStore(db_path=db_file)

            act_wa = self._make_action("act_shared_ws", "tenant_A", "workspace_A", idempotency_key="idem_ws")
            store_a.save(act_wa)

            act_wb = self._make_action("act_shared_ws", "tenant_A", "workspace_B", idempotency_key="idem_ws")
            with self.assertRaises(PermissionError):
                store_b.save(act_wb)

            self.assertIsNone(store_b.get_by_scope("act_shared_ws", "tenant_A", "workspace_B"))
            self.assertIsNone(store_b.check_idempotency("tenant_A", "idem_ws", workspace_id="workspace_B"))
            self.assertIsNone(store_b.check_idempotency("tenant_A", "idem_ws", workspace_id=""))
            self.assertIsNone(store_b.update_status("act_shared_ws", "tenant_A", ActionStatus.APPROVED, workspace_id="workspace_B"))
            self.assertEqual(store_b.list_actions("tenant_A", workspace_id="workspace_B"), ([], 0))
            self.assertEqual(store_b.get_by_scope("act_shared_ws", "tenant_A", "workspace_A").workspace_id, "workspace_A")
            self.assertEqual(store_b.get_by_scope("act_shared_ws", "tenant_A", "workspace_A").status, ActionStatus.PROPOSED)

            # Empty workspace_id rejected on save
            act_empty_ws = self._make_action("act_empty_ws", "tenant_A", "")
            with self.assertRaises(ValueError):
                store_a.save(act_empty_ws)

    def test_action_store_concurrent_cross_tenant_writes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = os.path.join(tmpdir, "actions_race.sqlite")
            store_a = ActionStore(db_path=db_file)
            store_b = ActionStore(db_path=db_file)

            for i in range(10):
                action_id = f"act_race_{i}"
                barrier = threading.Barrier(2)
                outcomes = {}

                def worker(label, store, tenant, ws):
                    act = self._make_action(action_id, tenant, ws)
                    barrier.wait()
                    try:
                        store.save(act)
                        outcomes[label] = ("ok", tenant)
                    except PermissionError:
                        outcomes[label] = ("denied", tenant)
                    except Exception as exc:
                        outcomes[label] = ("error", f"{type(exc).__name__}: {exc}")

                t1 = threading.Thread(target=worker, args=("A", store_a, "tenant_A", "workspace_A"))
                t2 = threading.Thread(target=worker, args=("B", store_b, "tenant_B", "workspace_B"))
                t1.start()
                t2.start()
                t1.join(timeout=15)
                t2.join(timeout=15)

                statuses = sorted(v[0] for v in outcomes.values())
                self.assertEqual(statuses, ["denied", "ok"], f"Round {i} outcomes: {outcomes}")

                winner_tenant = next(v[1] for v in outcomes.values() if v[0] == "ok")
                loser_tenant = next(v[1] for v in outcomes.values() if v[0] == "denied")
                verifier = ActionStore(db_path=db_file)
                self.assertIsNotNone(verifier.get_by_id(action_id, winner_tenant))
                self.assertIsNone(verifier.get_by_id(action_id, loser_tenant))

    def test_action_store_ownership_check_and_persistence_failures_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = os.path.join(tmpdir, "actions_fail.sqlite")
            store = ActionStore(db_path=db_file)

            # 1. Ownership-check DB failure must abort and NOT fall through to write
            act_fail_chk = self._make_action("act_chk_fail", "tenant_A", "workspace_A", idempotency_key="idem_chk")
            with patch.object(store, "_get_tx_connection", side_effect=sqlite3.OperationalError("simulated db outage")):
                with self.assertRaises(sqlite3.OperationalError):
                    store.save(act_fail_chk)
            self.assertNotIn("act_chk_fail", store._actions)
            self.assertEqual(len(store._idempotency_cache), 0)
            self.assertIsNone(store.get_by_id("act_chk_fail", "tenant_A"))

            # 2. Persistence write failure (SQLite trigger) must raise and not corrupt cache
            with sqlite3.connect(db_file) as conn:
                conn.execute("""
                    CREATE TRIGGER block_insert_test BEFORE INSERT ON actions_v3
                    WHEN NEW.action_id = 'act_write_fail'
                    BEGIN
                        SELECT RAISE(ABORT, 'simulated persistence failure');
                    END;
                """)
                conn.commit()

            act_write_fail = self._make_action("act_write_fail", "tenant_A", "workspace_A", idempotency_key="idem_wf")
            with self.assertRaises(sqlite3.IntegrityError):
                store.save(act_write_fail)
            self.assertNotIn("act_write_fail", store._actions)
            self.assertNotIn("tenant_A:workspace_A:idem_wf", store._idempotency_cache)
            self.assertIsNone(store.get_by_id("act_write_fail", "tenant_A"))

            # 3. Update failure must not mutate cached status
            act_ok = self._make_action("act_upd_fail", "tenant_A", "workspace_A")
            store.save(act_ok)
            with sqlite3.connect(db_file) as conn:
                conn.execute("""
                    CREATE TRIGGER block_update_test BEFORE UPDATE ON actions_v3
                    WHEN NEW.action_id = 'act_upd_fail'
                    BEGIN
                        SELECT RAISE(ABORT, 'simulated update failure');
                    END;
                """)
                conn.commit()

            with self.assertRaises(sqlite3.IntegrityError):
                store.update_status("act_upd_fail", "tenant_A", ActionStatus.APPROVED, workspace_id="workspace_A")
            self.assertEqual(store._actions["act_upd_fail"].status, ActionStatus.PROPOSED)
            self.assertEqual(store.get_by_id("act_upd_fail", "tenant_A").status, ActionStatus.PROPOSED)

    def test_policy_store_cross_tenant_workspace_and_stale_cache_atomic(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = os.path.join(tmpdir, "policies_shared.sqlite")
            store_a = PolicyStore(db_path=db_file)
            store_b = PolicyStore(db_path=db_file)

            # Global policy protected across separate instances
            gpol = self._make_policy("POL-GLOB-CL", "1.0", {})
            store_a.save_policy(gpol)
            spoof_g = self._make_policy("POL-GLOB-CL", "1.0", {"tenant_id": "tenant_A"}, name="Spoofed")
            with self.assertRaises(PermissionError):
                store_b.save_policy(spoof_g)

            # Cross-tenant collision across separate instances
            pol_a = self._make_policy("POL-TEN-CL", "1.0", {"tenant_id": "tenant_A"}, name="Owner A")
            store_a.save_policy(pol_a)
            pol_b = self._make_policy("POL-TEN-CL", "1.0", {"tenant_id": "tenant_B"}, name="Attacker B")
            # Poison store_b cache to prove DB is the sole ownership authority
            store_b._policies["POL-TEN-CL:1.0"] = pol_b
            with self.assertRaises(PermissionError):
                store_b.save_policy(pol_b)
            verifier = PolicyStore(db_path=db_file)
            self.assertEqual(verifier.get_policy("POL-TEN-CL", "1.0").scope.get("tenant_id"), "tenant_A")

            # Same-tenant, different-workspace collisions
            pol_wa = self._make_policy("POL-WS-CL", "1.0", {"tenant_id": "tenant_A", "workspace_id": "workspace_A"})
            store_a.save_policy(pol_wa)
            with self.assertRaises(PermissionError):
                store_b.save_policy(self._make_policy("POL-WS-CL", "1.0", {"tenant_id": "tenant_A", "workspace_id": "workspace_B"}))
            with self.assertRaises(PermissionError):
                store_b.save_policy(self._make_policy("POL-WS-CL", "1.0", {"tenant_id": "tenant_A"}))

            # Reverse: tenant-wide cannot be narrowed to workspace-scoped
            pol_tw = self._make_policy("POL-TW-CL", "1.0", {"tenant_id": "tenant_A"})
            store_a.save_policy(pol_tw)
            with self.assertRaises(PermissionError):
                store_b.save_policy(self._make_policy("POL-TW-CL", "1.0", {"tenant_id": "tenant_A", "workspace_id": "workspace_A"}))

            # Listing respects workspace isolation
            ws_b_ids = {p.policy_id for p in store_b.list_policies(tenant_id="tenant_A", workspace_id="workspace_B")}
            self.assertNotIn("POL-WS-CL", ws_b_ids)
            ws_a_ids = {p.policy_id for p in store_b.list_policies(tenant_id="tenant_A", workspace_id="workspace_A")}
            self.assertIn("POL-WS-CL", ws_a_ids)

            # Persistence failure does not corrupt cache or policy_hash
            with sqlite3.connect(db_file) as conn:
                conn.execute("""
                    CREATE TRIGGER block_pol_insert BEFORE INSERT ON policies_v3
                    WHEN NEW.policy_id = 'POL-FAIL-CL'
                    BEGIN
                        SELECT RAISE(ABORT, 'simulated policy write failure');
                    END;
                """)
                conn.commit()
            pol_fail = self._make_policy("POL-FAIL-CL", "1.0", {"tenant_id": "tenant_A", "workspace_id": "workspace_A"})
            orig_hash = pol_fail.policy_hash
            pol_fail.name = "Changed Uncommitted"
            with self.assertRaises(sqlite3.IntegrityError):
                store_a.save_policy(pol_fail)
            self.assertEqual(pol_fail.policy_hash, orig_hash)
            self.assertNotIn("POL-FAIL-CL:1.0", store_a._policies)

    def test_policy_store_concurrent_ownership_collision(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = os.path.join(tmpdir, "policies_race.sqlite")
            store_a = PolicyStore(db_path=db_file)
            store_b = PolicyStore(db_path=db_file)

            for i in range(10):
                pid = f"POL-RACE-{i}"
                barrier = threading.Barrier(2)
                outcomes = {}

                def worker(label, store, tenant, ws):
                    pol = self._make_policy(pid, "1.0", {"tenant_id": tenant, "workspace_id": ws}, name=f"Owner {label}")
                    barrier.wait()
                    try:
                        store.save_policy(pol)
                        outcomes[label] = ("ok", tenant)
                    except PermissionError:
                        outcomes[label] = ("denied", tenant)
                    except Exception as exc:
                        outcomes[label] = ("error", f"{type(exc).__name__}: {exc}")

                t1 = threading.Thread(target=worker, args=("A", store_a, "tenant_A", "workspace_A"))
                t2 = threading.Thread(target=worker, args=("B", store_b, "tenant_B", "workspace_B"))
                t1.start()
                t2.start()
                t1.join(timeout=15)
                t2.join(timeout=15)

                statuses = sorted(v[0] for v in outcomes.values())
                self.assertEqual(statuses, ["denied", "ok"], f"Round {i} outcomes: {outcomes}")

                winner_tenant = next(v[1] for v in outcomes.values() if v[0] == "ok")
                verifier = PolicyStore(db_path=db_file)
                self.assertEqual(verifier.get_policy(pid, "1.0").scope.get("tenant_id"), winner_tenant)

    def test_digital_twin_workspace_and_plant_isolation_service_and_repo(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dt_repo, onto_svc, kg_svc, dt_svc, EntityType, RelationshipType = self._build_dt_stack(tmpdir)

            sys_a_wa = Identity(user_id="sys", tenant_id="tenant_A", workspace_id="ws_A", roles=["SYSTEM"], assigned_plants=["plant_1"], status="ACTIVE")
            sys_a_wb = Identity(user_id="sys", tenant_id="tenant_A", workspace_id="ws_B", roles=["SYSTEM"], assigned_plants=["plant_1"], status="ACTIVE")
            sys_b_wb = Identity(user_id="sys", tenant_id="tenant_B", workspace_id="ws_B", roles=["SYSTEM"], assigned_plants=["plant_1"], status="ACTIVE")

            onto_svc.create_entity(identity=sys_a_wa, entity_id="m_wa_p1", entity_type=EntityType.MACHINE, canonical_name="M WA P1", display_name="M WA P1", workspace_id="ws_A", plant_id="plant_1")
            onto_svc.create_entity(identity=sys_a_wa, entity_id="m_wa_p2", entity_type=EntityType.MACHINE, canonical_name="M WA P2", display_name="M WA P2", workspace_id="ws_A", plant_id="plant_2")
            onto_svc.create_entity(identity=sys_a_wb, entity_id="m_wb_p1", entity_type=EntityType.MACHINE, canonical_name="M WB P1", display_name="M WB P1", workspace_id="ws_B", plant_id="plant_1")
            onto_svc.create_entity(identity=sys_b_wb, entity_id="m_tb_p1", entity_type=EntityType.MACHINE, canonical_name="M TB P1", display_name="M TB P1", workspace_id="ws_B", plant_id="plant_1")

            # Add cross-plant and cross-workspace KG relationships to ensure context filters them out
            onto_svc.create_relationship(identity=sys_a_wa, relationship_type=RelationshipType.CONNECTED_TO, source_entity_id="m_wa_p1", target_entity_id="m_wa_p2", workspace_id="ws_A", plant_id="plant_1")
            onto_svc.create_relationship(identity=sys_a_wa, relationship_type=RelationshipType.CONNECTED_TO, source_entity_id="m_wa_p1", target_entity_id="m_wb_p1", workspace_id="ws_A", plant_id="plant_1")

            id_wa_p1 = Identity(user_id="u_wa1", tenant_id="tenant_A", workspace_id="ws_A", roles=["PLANT_MANAGER"], assigned_plants=["plant_1"], status="ACTIVE")
            id_wa_p2 = Identity(user_id="u_wa2", tenant_id="tenant_A", workspace_id="ws_A", roles=["PLANT_MANAGER"], assigned_plants=["plant_2"], status="ACTIVE")
            id_wb_p1 = Identity(user_id="u_wb1", tenant_id="tenant_A", workspace_id="ws_B", roles=["PLANT_MANAGER"], assigned_plants=["plant_1"], status="ACTIVE")
            id_tb_p1 = Identity(user_id="u_tb1", tenant_id="tenant_B", workspace_id="ws_B", roles=["PLANT_MANAGER"], assigned_plants=["plant_1"], status="ACTIVE")
            id_no_plant = Identity(user_id="u_np", tenant_id="tenant_A", workspace_id="ws_A", roles=["PLANT_MANAGER"], assigned_plants=[], status="ACTIVE")
            id_pending = Identity(user_id="u_pend", tenant_id="tenant_A", workspace_id="ws_A", roles=["PLANT_MANAGER"], assigned_plants=["plant_1"], status="PENDING")

            # Authorized ingest succeeds for each entity in its own scope
            ok1, _, t1 = dt_svc.ingest_state("tenant_A", "m_wa_p1", [{"property_name": "temp", "value": 70, "value_type": "INTEGER"}], workspace_id="ws_A", identity=id_wa_p1)
            ok2, _, t2 = dt_svc.ingest_state("tenant_A", "m_wa_p2", [{"property_name": "temp", "value": 90, "value_type": "INTEGER"}], workspace_id="ws_A", identity=id_wa_p2)
            ok3, _, _ = dt_svc.ingest_state("tenant_A", "m_wb_p1", [{"property_name": "temp", "value": 55, "value_type": "INTEGER"}], workspace_id="ws_B", identity=id_wb_p1)
            ok4, _, _ = dt_svc.ingest_state("tenant_B", "m_tb_p1", [{"property_name": "temp", "value": 44, "value_type": "INTEGER"}], workspace_id="ws_B", identity=id_tb_p1)
            self.assertTrue(ok1 and ok2 and ok3 and ok4)

            snap_wa_p1 = dt_svc.create_snapshot("tenant_A", workspace_id="ws_A", identity=id_wa_p1)
            self.assertEqual([e.entity_id for e in snap_wa_p1.entities], ["m_wa_p1"])
            ok_s, _, scen_wa = dt_svc.create_scenario(
                "tenant_A", snap_wa_p1.snapshot_id, "WS A Scenario",
                overrides=[{"entity_id": "m_wa_p1", "property_name": "temp", "value": 99}],
                workspace_id="ws_A", identity=id_wa_p1,
            )
            self.assertTrue(ok_s)

            # Same-tenant, different-workspace reads & writes denied
            self.assertIsNone(dt_svc.get_twin_entity("tenant_A", "m_wa_p1", workspace_id="ws_B", identity=id_wb_p1))
            self.assertEqual(dt_svc.get_state_history("tenant_A", "m_wa_p1", workspace_id="ws_B", identity=id_wb_p1), [])
            self.assertIsNone(dt_svc.get_state_at_time("tenant_A", "m_wa_p1", "2099-01-01T00:00:00Z", workspace_id="ws_B", identity=id_wb_p1))
            self.assertIsNone(dt_svc.get_snapshot("tenant_A", snap_wa_p1.snapshot_id, workspace_id="ws_B", identity=id_wb_p1))
            self.assertIsNone(dt_svc.get_scenario("tenant_A", scen_wa.scenario_id, workspace_id="ws_B", identity=id_wb_p1))
            with self.assertRaises(PermissionError):
                dt_svc.get_entity_context("tenant_A", "m_wa_p1", workspace_id="ws_B", identity=id_wb_p1)
            with self.assertRaises(PermissionError):
                dt_svc.ingest_state("tenant_A", "m_wa_p1", [{"property_name": "temp", "value": 1}], workspace_id="ws_B", identity=id_wb_p1)
            with self.assertRaises(PermissionError):
                dt_svc.create_snapshot("tenant_A", workspace_id="ws_B", entity_ids=["m_wa_p1"], identity=id_wb_p1)
            ok_xws, _, _ = dt_svc.create_scenario("tenant_A", snap_wa_p1.snapshot_id, "Cross WS", workspace_id="ws_B", identity=id_wb_p1)
            self.assertFalse(ok_xws)
            ok_cmp, _, _ = dt_svc.compare_states("tenant_A", "snapshot", snap_wa_p1.snapshot_id, "entity", "m_wb_p1", workspace_id="ws_B", identity=id_wb_p1)
            self.assertFalse(ok_cmp)

            # Repo direct workspace isolation on versions & snapshots
            self.assertEqual(dt_repo.get_state_history("tenant_A", "m_wa_p1", workspace_id="ws_B"), [])
            self.assertIsNone(dt_repo.get_state_at_time("tenant_A", "m_wa_p1", "2099-01-01T00:00:00Z", workspace_id="ws_B"))
            self.assertEqual(dt_repo.get_current_version("tenant_A", "m_wa_p1", workspace_id="ws_B"), 0)
            with self.assertRaises(PermissionError):
                dt_repo.insert_state_version("v_bad", t1.twin_id, "m_wa_p1", "tenant_A", 99, "[]", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", "OBSERVED", "NONE", workspace_id="ws_B")

            # Cross-tenant remains denied
            self.assertIsNone(dt_svc.get_twin_entity("tenant_B", "m_wa_p1", workspace_id="ws_B", identity=id_tb_p1))
            self.assertIsNone(dt_svc.get_snapshot("tenant_B", snap_wa_p1.snapshot_id, workspace_id="ws_B", identity=id_tb_p1))
            self.assertIsNone(dt_svc.get_scenario("tenant_B", scen_wa.scenario_id, workspace_id="ws_B", identity=id_tb_p1))

            # Plant scope isolation + client-supplied plant spoof ignored
            with self.assertRaises(PermissionError):
                dt_svc.get_twin_entity("tenant_A", "m_wa_p2", workspace_id="ws_A", identity=id_wa_p1)
            with self.assertRaises(PermissionError):
                dt_svc.get_state_history("tenant_A", "m_wa_p2", workspace_id="ws_A", identity=id_wa_p1)
            with self.assertRaises(PermissionError):
                dt_svc.get_entity_context("tenant_A", "m_wa_p2", workspace_id="ws_A", identity=id_wa_p1)
            with self.assertRaises(PermissionError):
                dt_svc.ingest_state(
                    "tenant_A", "m_wa_p2", [{"property_name": "temp", "value": 12}],
                    metadata={"plant_id": "plant_1"}, workspace_id="ws_A", identity=id_wa_p1,
                )
            with self.assertRaises(PermissionError):
                dt_svc.create_snapshot("tenant_A", workspace_id="ws_A", entity_ids=["m_wa_p2"], identity=id_wa_p1)
            with self.assertRaises(PermissionError):
                dt_svc.create_scenario(
                    "tenant_A", snap_wa_p1.snapshot_id, "Bad Plant Override",
                    overrides=[{"entity_id": "m_wa_p2", "property_name": "temp", "value": 1}],
                    workspace_id="ws_A", identity=id_wa_p1,
                )

            # KG context excludes unauthorized-plant and cross-workspace neighbors
            ctx = dt_svc.get_entity_context("tenant_A", "m_wa_p1", workspace_id="ws_A", identity=id_wa_p1)
            self.assertNotIn("error", ctx)
            nb_ids = [n.entity_id if hasattr(n, "entity_id") else n.get("entity_id") for n in ctx["neighbors"]]
            self.assertNotIn("m_wa_p2", nb_ids)
            self.assertNotIn("m_wb_p1", nb_ids)

            # Missing plant scope, empty workspace, inactive identity, missing identity fail closed
            for bad_kwargs in (
                {"tenant_id": "tenant_A", "entity_id": "m_wa_p1", "workspace_id": "ws_A", "identity": id_no_plant},
                {"tenant_id": "tenant_A", "entity_id": "m_wa_p1", "workspace_id": "ws_A", "identity": id_pending},
                {"tenant_id": "tenant_A", "entity_id": "m_wa_p1", "workspace_id": "ws_A", "identity": None},
                {"tenant_id": "tenant_A", "entity_id": "m_wa_p1", "workspace_id": "", "identity": id_wa_p1},
            ):
                with self.assertRaises(PermissionError):
                    dt_svc.get_twin_entity(**bad_kwargs)
            with self.assertRaises(PermissionError):
                dt_svc.create_snapshot("tenant_A", workspace_id="ws_A", identity=id_no_plant)
            with self.assertRaises(PermissionError):
                dt_svc.validate_consistency("tenant_A", workspace_id="ws_A", identity=id_no_plant)

            # Aggregate consistency validation only traverses authorized plant/workspace
            report = dt_svc.validate_consistency("tenant_A", workspace_id="ws_A", identity=id_wa_p1)
            issue_eids = {iss.entity_id for iss in report.issues}
            self.assertNotIn("m_wa_p2", issue_eids)
            self.assertNotIn("m_wb_p1", issue_eids)

            # Confirm t2 state was never mutated by unauthorized writes
            self.assertEqual(dt_svc.get_twin_entity("tenant_A", "m_wa_p2", workspace_id="ws_A", identity=id_wa_p2).properties[0].value, 90)

    def test_digital_twin_and_policy_api_workspace_and_plant_isolation(self):
        try:
            from api import digital_twin_routes as dt_routes
        except ModuleNotFoundError:
            from backend.api import digital_twin_routes as dt_routes

        with tempfile.TemporaryDirectory() as tmpdir:
            _, onto_svc, _, dt_svc, EntityType, _ = self._build_dt_stack(tmpdir)
            sys_wa = Identity(user_id="sys", tenant_id="tenant_A", workspace_id="ws_A", roles=["SYSTEM"], assigned_plants=["plant_1"], status="ACTIVE")
            onto_svc.create_entity(identity=sys_wa, entity_id="api_m1", entity_type=EntityType.MACHINE, canonical_name="API M1", display_name="API M1", workspace_id="ws_A", plant_id="plant_1")

            client = TestClient(app)
            with patch.multiple(
                auth_mod,
                IS_PRODUCTION=True,
                SAGE_AUTH_ENABLED=True,
                SAGE_AUTH_PROVIDER="jwt",
                SAGE_SECRET_KEY=TEST_SECRET,
                SAGE_AUTH_ISSUER=TEST_ISSUER,
                SAGE_AUTH_AUDIENCE=TEST_AUDIENCE,
                SAGE_JWT_ALGORITHMS=["HS256"],
            ), patch.object(dt_routes, "digital_twin_service", dt_svc):
                tok_wa_p1 = _make_jwt({"tenant_id": "tenant_A", "workspace_id": "ws_A", "roles": ["PLANT_MANAGER"], "assigned_plants": ["plant_1"]})
                tok_wb_p1 = _make_jwt({"tenant_id": "tenant_A", "workspace_id": "ws_B", "roles": ["PLANT_MANAGER"], "assigned_plants": ["plant_1"]})
                tok_wa_p2 = _make_jwt({"tenant_id": "tenant_A", "workspace_id": "ws_A", "roles": ["PLANT_MANAGER"], "assigned_plants": ["plant_2"]})
                tok_wa_np = _make_jwt({"tenant_id": "tenant_A", "workspace_id": "ws_A", "roles": ["PLANT_MANAGER"], "assigned_plants": []})

                # Authorized flow
                r_ing = client.post(
                    "/api/v3/digital-twin/state/ingest",
                    headers={"Authorization": f"Bearer {tok_wa_p1}"},
                    json={"entity_id": "api_m1", "properties": [{"property_name": "temp", "value": 75.0, "value_type": "FLOAT"}]},
                )
                self.assertEqual(r_ing.status_code, 200, r_ing.text)
                self.assertEqual(client.get("/api/v3/digital-twin/entities/api_m1", headers={"Authorization": f"Bearer {tok_wa_p1}"}).status_code, 200)
                r_snap = client.post("/api/v3/digital-twin/snapshot", headers={"Authorization": f"Bearer {tok_wa_p1}"}, json={})
                self.assertEqual(r_snap.status_code, 200)
                snap_id = r_snap.json()["data"]["snapshot_id"]

                # Same-tenant, different-workspace denied
                self.assertEqual(client.get("/api/v3/digital-twin/entities/api_m1", headers={"Authorization": f"Bearer {tok_wb_p1}"}).status_code, 404)
                self.assertEqual(client.get(f"/api/v3/digital-twin/snapshot/{snap_id}", headers={"Authorization": f"Bearer {tok_wb_p1}"}).status_code, 404)
                self.assertEqual(
                    client.post(
                        "/api/v3/digital-twin/state/ingest",
                        headers={"Authorization": f"Bearer {tok_wb_p1}"},
                        json={"entity_id": "api_m1", "properties": [{"property_name": "temp", "value": 1.0}]},
                    ).status_code,
                    403,
                )
                self.assertEqual(
                    client.post(
                        "/api/v3/digital-twin/scenarios",
                        headers={"Authorization": f"Bearer {tok_wb_p1}"},
                        json={"base_snapshot_id": snap_id, "name": "Cross WS"},
                    ).status_code,
                    400,
                )

                # Unauthorized plant (including client-spoofed metadata.plant_id) denied
                self.assertEqual(client.get("/api/v3/digital-twin/entities/api_m1", headers={"Authorization": f"Bearer {tok_wa_p2}"}).status_code, 403)
                self.assertEqual(
                    client.post(
                        "/api/v3/digital-twin/state/ingest",
                        headers={"Authorization": f"Bearer {tok_wa_p2}"},
                        json={"entity_id": "api_m1", "properties": [{"property_name": "temp", "value": 1.0}], "metadata": {"plant_id": "plant_2"}},
                    ).status_code,
                    403,
                )

                # Missing plant scope fails closed on aggregate ops
                self.assertEqual(client.post("/api/v3/digital-twin/snapshot", headers={"Authorization": f"Bearer {tok_wa_np}"}, json={}).status_code, 403)
                self.assertEqual(client.post("/api/v3/digital-twin/validate", headers={"Authorization": f"Bearer {tok_wa_np}"}).status_code, 403)

                # Policy API workspace isolation using an isolated temp PolicyStore
                try:
                    from api import policy_routes as pol_routes
                    from services.policy_service import PolicyService
                except ModuleNotFoundError:
                    from backend.api import policy_routes as pol_routes
                    from backend.services.policy_service import PolicyService

                iso_pol_svc = PolicyService(store=PolicyStore(db_path=os.path.join(tmpdir, "pol_api.sqlite")))
                sec_wa = _make_jwt({"tenant_id": "tenant_A", "workspace_id": "ws_A", "roles": ["SECURITY_ADMIN"], "assigned_plants": ["plant_1"]})
                sec_wb = _make_jwt({"tenant_id": "tenant_A", "workspace_id": "ws_B", "roles": ["SECURITY_ADMIN"], "assigned_plants": ["plant_1"]})
                pol_payload = self._make_policy("POL-API-WS-CL", "1.0", {"tenant_id": "tenant_A", "workspace_id": "ws_A"}).model_dump()
                with patch.object(pol_routes, "policy_service", iso_pol_svc):
                    self.assertEqual(client.post("/api/v3/policies", headers={"Authorization": f"Bearer {sec_wa}"}, json=pol_payload).status_code, 201)
                    self.assertEqual(client.get("/api/v3/policies/POL-API-WS-CL", headers={"Authorization": f"Bearer {sec_wb}"}).status_code, 404)
                    self.assertEqual(client.post("/api/v3/policies/POL-API-WS-CL/disable", headers={"Authorization": f"Bearer {sec_wb}"}).status_code, 404)
                    self.assertEqual(client.post("/api/v3/policies", headers={"Authorization": f"Bearer {sec_wb}"}, json=pol_payload).status_code, 403)
                    collide_wb = self._make_policy("POL-API-WS-CL", "1.0", {"tenant_id": "tenant_A", "workspace_id": "ws_B"}).model_dump()
                    self.assertEqual(client.post("/api/v3/policies", headers={"Authorization": f"Bearer {sec_wb}"}, json=collide_wb).status_code, 403)


if __name__ == "__main__":
    unittest.main()
