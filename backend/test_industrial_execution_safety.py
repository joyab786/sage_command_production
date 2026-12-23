# backend/test_industrial_execution_safety.py
"""
SageCommand V3 — Industrial Execution Safety Audit Remediation Regression Suite
Covers every P0, P1, and P2 finding from the independent industrial audit:
1. Transaction expiry strictly enforced (never swallowed, invalid timestamp fails closed, expired during approval).
2. Real compensating rollback with before-images and read-back verification (missing preimage, partial recovery, restart recovery).
3. Zero-row UPDATE fails closed (404 TARGET_NOT_FOUND, never max(rowcount, 1)).
4. No :memory: fallback for REAL writes (DB missing -> 503, READ_ONLY -> 403, disconnected after auth -> 503).
5. Concurrent multi-worker execution against shared SQLite file (strictly one succeeds, other gets 409).
6. Durable audit persistence failure on REAL write (500 AUDIT_PERSISTENCE_FAILED, FAILED_OR_UNKNOWN).
7. Live precondition & AST-safe invariant evaluation (decommissioned machine, paused line, negative qty, shift_hours > 24, no fabricated defaults).
8. Full canonical plan hash covers requires_approval, rollback_plan, preconditions, invariants, risk_level.
9. Multi-plant isolation (missing/wildcard plant rejected, same SKU in two plants modifies only target plant).
10. Factory simulator blocked in production (simulator.py, simulate_factory.py, server lifespan).
11. Runtime schema DDL blocked in production (424 TARGET_SCHEMA_MISSING).
12. Autonomous/agent-initiated writes blocked by default (403 AUTONOMOUS_EXECUTION_DISABLED).
13. End-to-end approval flow (two-person rule, transaction.approve permission, approval hash binding, /approve API).
14. Scoped durable idempotency across separate gateway instances (conflict on different user/action/session).
15. Optional SQL Server pyodbc driver check.
"""

import asyncio
from datetime import datetime, timedelta, timezone
import os
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import create_engine

try:
    import core.config as config_mod
    from core.auth import Identity
    from data.database_context import AccessMode, ConnectionStatus
    from data.schemas.action_contract import (
        Action, ActionReason, ActionStatus, ActionTarget, ActionType, CostEstimate, ResourceType, RiskLevel
    )
    from data.schemas.execution_contract import ExecutionRequest, ExecutionStatus, RollbackRequest
    from data.schemas.transaction_contract import TransactionStatus
    from gateway.db_adapters import SQLServerAdapter
    from gateway.db_gateway import DatabaseConnectionGateway, DBConnectionRequest
    from server import app
    import server as server_mod
    from services import simulator as sim_mod
    import simulate_factory as sim_cli_mod
    from services.action_store import ActionStore
    from services.audit_ledger import AuditLedgerService
    from services.connection_manager import DatabaseConnectionManager
    from services.connection_registry import ConnectionRegistry
    from services import execution_gateway as exec_gw_mod
    from services.execution_gateway import ExecutionGateway, ExecutionGatewayException, _strict_eq
    from services.ledger_repository import SQLiteAuditLedgerRepository
    from services.transaction_repository import SQLiteTransactionRepository
    from services.transaction_service import (
        TransactionPlanner,
        TransactionRevalidationService,
        TransactionService,
        TransactionValidationService,
        evaluate_invariant_expression,
    )
except ModuleNotFoundError:
    from backend.core import config as config_mod
    from backend.core.auth import Identity
    from backend.data.database_context import AccessMode, ConnectionStatus
    from backend.data.schemas.action_contract import (
        Action, ActionReason, ActionStatus, ActionTarget, ActionType, CostEstimate, ResourceType, RiskLevel
    )
    from backend.data.schemas.execution_contract import ExecutionRequest, ExecutionStatus, RollbackRequest
    from backend.data.schemas.transaction_contract import TransactionStatus
    from backend.gateway.db_adapters import SQLServerAdapter
    from backend.gateway.db_gateway import DatabaseConnectionGateway, DBConnectionRequest
    from backend.server import app
    import backend.server as server_mod
    from backend.services import simulator as sim_mod
    from backend import simulate_factory as sim_cli_mod
    from backend.services.action_store import ActionStore
    from backend.services.audit_ledger import AuditLedgerService
    from backend.services.connection_manager import DatabaseConnectionManager
    from backend.services.connection_registry import ConnectionRegistry
    from backend.services import execution_gateway as exec_gw_mod
    from backend.services.execution_gateway import ExecutionGateway, ExecutionGatewayException, _strict_eq
    from backend.services.ledger_repository import SQLiteAuditLedgerRepository
    from backend.services.transaction_repository import SQLiteTransactionRepository
    from backend.services.transaction_service import (
        TransactionPlanner,
        TransactionRevalidationService,
        TransactionService,
        TransactionValidationService,
        evaluate_invariant_expression,
    )


class TestIndustrialExecutionSafety(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.op_db = os.path.join(self.tmpdir.name, "ops.sqlite").replace("\\", "/")
        self.tx_db = os.path.join(self.tmpdir.name, "tx.sqlite")
        self.act_db = os.path.join(self.tmpdir.name, "act.sqlite")
        self.ledger_db = os.path.join(self.tmpdir.name, "ledger.sqlite")

        # Seed realistic multi-plant operational tables
        with sqlite3.connect(self.op_db) as conn:
            conn.execute("""
                CREATE TABLE inventory (
                    sku TEXT NOT NULL,
                    plant_id TEXT NOT NULL,
                    reorder_point INT NOT NULL,
                    quantity INT NOT NULL,
                    location TEXT NOT NULL,
                    PRIMARY KEY (sku, plant_id)
                )
            """)
            conn.execute("INSERT INTO inventory VALUES ('SKU-1', 'plant_mumbai', 50, 120, 'A-1')")
            conn.execute("INSERT INTO inventory VALUES ('SKU-1', 'plant_pune', 20, 80, 'P-1')")
            conn.execute("CREATE TABLE machines (machine_id TEXT PRIMARY KEY, status TEXT NOT NULL)")
            conn.execute("INSERT INTO machines VALUES ('M-OK', 'OPERATIONAL'), ('M-DEAD', 'DECOMMISSIONED')")
            conn.execute("CREATE TABLE production_lines (line_id TEXT PRIMARY KEY, status TEXT NOT NULL)")
            conn.execute("INSERT INTO production_lines VALUES ('L-ON', 'ACTIVE'), ('L-OFF', 'PAUSED')")
            conn.execute("CREATE TABLE production_schedules (line_id TEXT NOT NULL, plant_id TEXT NOT NULL, shift_hours INT NOT NULL, PRIMARY KEY (line_id, plant_id))")
            conn.execute("INSERT INTO production_schedules VALUES ('L-ON', 'plant_mumbai', 8)")
            conn.execute("CREATE TABLE production_plans (plan_id TEXT NOT NULL, plant_id TEXT NOT NULL, target_units INT NOT NULL, PRIMARY KEY (plan_id, plant_id))")
            conn.execute("CREATE TABLE supplier_orders (order_id TEXT PRIMARY KEY, delivery_date TEXT)")
            conn.execute("CREATE TABLE incidents (incident_id TEXT PRIMARY KEY, escalation_level TEXT)")
            conn.execute("CREATE TABLE slas (sla_id TEXT PRIMARY KEY, priority TEXT)")
            conn.execute("CREATE TABLE orders (order_id TEXT PRIMARY KEY, sku TEXT NOT NULL, quantity INT NOT NULL, status TEXT, plant_id TEXT NOT NULL)")
            conn.execute("CREATE TABLE maintenance_schedules (schedule_id TEXT PRIMARY KEY, machine_id TEXT NOT NULL, scheduled_date TEXT NOT NULL, status TEXT)")
            conn.execute("CREATE TABLE work_orders (work_order_id TEXT PRIMARY KEY, machine_id TEXT NOT NULL, description TEXT, status TEXT)")
            conn.execute("""
                CREATE TABLE execution_fence_v3 (
                    transaction_id TEXT PRIMARY KEY,
                    fencing_token INTEGER NOT NULL,
                    worker_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            conn.commit()

        self.act_store = ActionStore(db_path=self.act_db)
        self.tx_repo = SQLiteTransactionRepository(db_path=self.tx_db)
        self.ledger = AuditLedgerService(repository=SQLiteAuditLedgerRepository(db_path=self.ledger_db))
        self.conn_reg = ConnectionRegistry()
        self.conn_mgr = DatabaseConnectionManager(registry=self.conn_reg)
        self.db_gw = DatabaseConnectionGateway(manager=self.conn_mgr)
        self.tx_svc = TransactionService(
            repository=self.tx_repo,
            planner=TransactionPlanner(store=self.act_store),
            validator=TransactionValidationService(store=self.act_store),
            revalidator=TransactionRevalidationService(TransactionValidationService(store=self.act_store), store=self.act_store),
            audit_svc=self.ledger,
        )
        self.gw = ExecutionGateway(
            store=self.act_store,
            tx_repo=self.tx_repo,
            gateway=self.db_gw,
            conn_reg=self.conn_reg,
            ledger=self.ledger,
        )

        self.op_id = Identity(
            user_id="op_1", tenant_id="tenant_a", workspace_id="ws_a",
            session_id="sess_a", roles=["OPERATOR"], assigned_plants=["plant_mumbai"], status="ACTIVE",
        )
        self.op_2 = Identity(
            user_id="op_2", tenant_id="tenant_a", workspace_id="ws_a",
            session_id="sess_b", roles=["OPERATOR"], assigned_plants=["plant_mumbai"], status="ACTIVE",
        )
        self.pm_id = Identity(
            user_id="pm_1", tenant_id="tenant_a", workspace_id="ws_a",
            session_id="sess_a", roles=["PLANT_MANAGER"], assigned_plants=["plant_mumbai"], status="ACTIVE",
        )
        self.agent_id = Identity(
            user_id="agent_autonomy_01", tenant_id="tenant_a", workspace_id="ws_a",
            session_id="sess_a", roles=["OPERATOR"], assigned_plants=["plant_mumbai"], status="ACTIVE",
        )

    def tearDown(self):
        self.conn_mgr.close_all()
        self.tmpdir.cleanup()

    def _connect_rw(self, identity=None, mode=AccessMode.READ_WRITE):
        ident = identity or self.pm_id
        return self.db_gw.create_connection(
            DBConnectionRequest(
                database_type="SQLITE",
                connection_string=f"sqlite:///{self.op_db}",
                access_mode=mode,
                connection_id=f"conn_{uuid.uuid4().hex[:8]}",
                plant_id="plant_mumbai",
            ),
            identity=ident,
        )

    def _make_action(self, act_type=ActionType.ADJUST_REORDER_POINT, res_type=ResourceType.SKU,
                     res_id="SKU-1", plant_id="plant_mumbai", params=None,
                     requires_approval=False, risk=RiskLevel.LOW, status=ActionStatus.APPROVED):
        act = Action(
            action_id=f"act_{uuid.uuid4().hex[:8]}",
            action_type=act_type,
            tenant_id="tenant_a",
            workspace_id="ws_a",
            session_id="sess_a",
            target=ActionTarget(resource_type=res_type, resource_id=res_id, plant_id=plant_id),
            parameters=params if params is not None else {"sku": res_id, "new_reorder_point": 75},
            reason=ActionReason(reason_code="TEST", summary="Safety audit regression"),
            requires_approval=requires_approval,
            system_risk_level=risk,
            requested_by="op_1",
            status=status,
            data_mode="REAL",
            estimated_cost=CostEstimate(value=10.0, currency="USD"),
        )
        self.act_store.save(act)
        return act

    # 1. EXPIRY (P0)
    def test_01_expired_and_malformed_transaction_strictly_rejected(self):
        self._connect_rw()
        act = self._make_action()
        tx, _ = self.tx_svc.plan_transaction(act.action_id, self.op_id)
        expired_iso = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
        tx.expires_at = expired_iso
        tx.plan.expires_at = expired_iso
        tx.plan.transaction_plan_hash = tx.plan.compute_hash()
        tx.status = TransactionStatus.READY
        self.tx_repo.save(tx)

        with self.assertRaises(ExecutionGatewayException) as ctx:
            self.gw.execute_transaction(tx.transaction_id, self.pm_id)
        self.assertEqual(ctx.exception.code, "TRANSACTION_EXPIRED")
        self.assertEqual(self.tx_repo.get_by_id(tx.transaction_id, "tenant_a").status, TransactionStatus.EXPIRED)
        # Physical DB untouched (still 50)
        with sqlite3.connect(self.op_db) as conn:
            self.assertEqual(conn.execute("SELECT reorder_point FROM inventory WHERE sku='SKU-1' AND plant_id='plant_mumbai'").fetchone()[0], 50)

        # Malformed expires_at also fails closed (never swallowed)
        act2 = self._make_action()
        tx2, _ = self.tx_svc.plan_transaction(act2.action_id, self.op_id)
        tx2.expires_at = "not-a-timestamp"
        tx2.plan.expires_at = "not-a-timestamp"
        tx2.plan.transaction_plan_hash = tx2.plan.compute_hash()
        tx2.status = TransactionStatus.READY
        self.tx_repo.save(tx2)
        with self.assertRaises(ExecutionGatewayException) as ctx2:
            self.gw.execute_transaction(tx2.transaction_id, self.pm_id)
        self.assertEqual(ctx2.exception.code, "INVALID_EXPIRATION")

    # 2. REAL ROLLBACK + RESTART + MISSING PREIMAGE + PARTIAL RECOVERY (P0)
    def test_02_real_rollback_restart_missing_preimage_and_partial_recovery(self):
        self._connect_rw()
        act = self._make_action(params={"sku": "SKU-1", "new_reorder_point": 88})
        tx, _ = self.tx_svc.plan_transaction(act.action_id, self.op_id)
        self.tx_repo.update_status(tx.transaction_id, "tenant_a", TransactionStatus.READY)
        res = self.gw.execute_transaction(tx.transaction_id, self.pm_id)
        self.assertEqual(res.verification_status, "POSTCONDITION_VERIFIED")
        self.assertEqual(len(res.before_images), 1)
        with sqlite3.connect(self.op_db) as conn:
            self.assertEqual(conn.execute("SELECT reorder_point FROM inventory WHERE sku='SKU-1' AND plant_id='plant_mumbai'").fetchone()[0], 88)

        # Simulate server restart: brand-new repo + gateway instance sharing same SQLite files
        fresh_repo = SQLiteTransactionRepository(db_path=self.tx_db)
        fresh_gw = ExecutionGateway(
            store=ActionStore(db_path=self.act_db), tx_repo=fresh_repo,
            gateway=self.db_gw, conn_reg=self.conn_reg, ledger=self.ledger,
        )
        rb = fresh_gw.rollback_transaction(tx.transaction_id, self.pm_id)
        self.assertEqual(rb.status, ExecutionStatus.ROLLED_BACK)
        self.assertEqual(rb.verification_status, "POSTCONDITION_VERIFIED")
        with sqlite3.connect(self.op_db) as conn:
            self.assertEqual(conn.execute("SELECT reorder_point FROM inventory WHERE sku='SKU-1' AND plant_id='plant_mumbai'").fetchone()[0], 50)

        # Missing before-image MUST fail closed (never fake ROLLED_BACK)
        act_no_bi = self._make_action()
        tx_no_bi, _ = self.tx_svc.plan_transaction(act_no_bi.action_id, self.op_id)
        tx_no_bi.status = TransactionStatus.COMMITTED
        tx_no_bi.before_images = []
        self.tx_repo.save(tx_no_bi)
        with self.assertRaises(ExecutionGatewayException) as ctx_bi:
            self.gw.rollback_transaction(tx_no_bi.transaction_id, self.pm_id)
        self.assertEqual(ctx_bi.exception.code, "ROLLBACK_PREIMAGE_MISSING")
        self.assertEqual(self.tx_repo.get_by_id(tx_no_bi.transaction_id, "tenant_a").status, TransactionStatus.ROLLBACK_FAILED)

        # Partial multi-resource recovery MUST report PARTIALLY_RECOVERED
        with sqlite3.connect(self.op_db) as conn:
            conn.execute("UPDATE inventory SET reorder_point = 99 WHERE sku='SKU-1' AND plant_id='plant_mumbai'")
            conn.commit()
        act_part = self._make_action()
        tx_part, _ = self.tx_svc.plan_transaction(act_part.action_id, self.op_id)
        tx_part.status = TransactionStatus.COMMITTED
        tx_part.before_images = [
            {"table": "inventory", "pk_column": "sku", "pk_value": "MISSING-SKU", "plant_id": "plant_mumbai", "has_plant_col": True, "op": "UPDATE", "before_row": {"sku": "MISSING-SKU", "reorder_point": 1}},
            {"table": "inventory", "pk_column": "sku", "pk_value": "SKU-1", "plant_id": "plant_mumbai", "has_plant_col": True, "op": "UPDATE", "before_row": {"sku": "SKU-1", "plant_id": "plant_mumbai", "reorder_point": 50, "quantity": 120, "location": "A-1"}},
        ]
        self.tx_repo.save(tx_part)
        rb_part = self.gw.rollback_transaction(tx_part.transaction_id, self.pm_id)
        self.assertEqual(rb_part.status, ExecutionStatus.PARTIALLY_RECOVERED)
        self.assertEqual(rb_part.rollback_status, "PARTIALLY_RECOVERED")
        self.assertEqual(self.tx_repo.get_by_id(tx_part.transaction_id, "tenant_a").status, TransactionStatus.PARTIALLY_RECOVERED)

    # 3. ZERO-ROW UPDATES FAIL CLOSED (P1)
    def test_03_zero_row_updates_never_fake_success(self):
        self._connect_rw()
        # Add an ACTIVE line with NO schedule/plan rows so zero-row UPDATE path is directly exercised
        with sqlite3.connect(self.op_db) as conn:
            conn.execute("INSERT INTO production_lines VALUES ('L-NOSCHED', 'ACTIVE')")
            conn.commit()
        cases = [
            (ActionType.ADJUST_REORDER_POINT, ResourceType.SKU, "NO-SKU", {"sku": "NO-SKU", "new_reorder_point": 10}, "TARGET_NOT_FOUND"),
            (ActionType.MOVE_INVENTORY, ResourceType.SKU, "NO-SKU", {"sku": "NO-SKU", "target_location": "B-2"}, "TARGET_NOT_FOUND"),
            (ActionType.RESCHEDULE_PRODUCTION, ResourceType.PRODUCTION_LINE, "NO-LINE", {"line_id": "NO-LINE", "shift_hours": 8}, "PRECONDITION_FAILED"),
            (ActionType.RESCHEDULE_PRODUCTION, ResourceType.PRODUCTION_LINE, "L-NOSCHED", {"line_id": "L-NOSCHED", "shift_hours": 8}, "TARGET_NOT_FOUND"),
            (ActionType.CHANGE_PRODUCTION_PLAN, ResourceType.PRODUCTION_PLAN, "NO-PLAN", {"production_plan_id": "NO-PLAN", "line_id": "L-NOSCHED", "target_units": 500}, "TARGET_NOT_FOUND"),
            (ActionType.UPDATE_SUPPLIER_ORDER, ResourceType.ORDER, "NO-PO", {"order_id": "NO-PO", "new_delivery_date": "2027-01-01"}, "TARGET_NOT_FOUND"),
            (ActionType.ESCALATE_INCIDENT, ResourceType.INCIDENT, "NO-INC", {"incident_id": "NO-INC", "escalation_level": "LEVEL_3"}, "TARGET_NOT_FOUND"),
            (ActionType.UPDATE_SLA_PRIORITY, ResourceType.SLA, "NO-SLA", {"sla_id": "NO-SLA", "new_priority": "P1"}, "TARGET_NOT_FOUND"),
        ]
        for atype, rtype, rid, params, expected_code in cases:
            with self.subTest(action_type=atype.value, resource_id=rid):
                act = self._make_action(act_type=atype, res_type=rtype, res_id=rid, params=params)
                with self.assertRaises(ExecutionGatewayException) as ctx:
                    self.gw.execute_action(act.action_id, self.pm_id)
                self.assertEqual(ctx.exception.code, expected_code)

    # 4. NO :MEMORY: FALLBACK + DB DISCONNECT AFTER AUTH (P0)
    def test_04_missing_readonly_and_disconnected_db_fail_closed(self):
        act = self._make_action()
        with self.assertRaises(ExecutionGatewayException) as ctx_none:
            self.gw.execute_action(act.action_id, self.pm_id)
        self.assertEqual(ctx_none.exception.status_code, 503)
        self.assertEqual(ctx_none.exception.code, "DB_CONNECTION_REQUIRED")

        self._connect_rw(mode=AccessMode.READ_ONLY)
        act_ro = self._make_action()
        with self.assertRaises(ExecutionGatewayException) as ctx_ro:
            self.gw.execute_action(act_ro.action_id, self.pm_id)
        self.assertEqual(ctx_ro.exception.status_code, 403)
        self.assertEqual(ctx_ro.exception.code, "DB_READ_ONLY")
        self.conn_reg.clear()

        # Disconnect engine after registration (simulates DB drop between auth & write)
        self._connect_rw()
        self.conn_mgr._engine_pool.clear()
        act_drop = self._make_action()
        with self.assertRaises(ExecutionGatewayException) as ctx_drop:
            self.gw.execute_action(act_drop.action_id, self.pm_id)
        self.assertEqual(ctx_drop.exception.status_code, 503)
        self.assertEqual(ctx_drop.exception.code, "DB_CONNECTION_UNAVAILABLE")

    # 5. CONCURRENT MULTI-WORKER EXECUTION (P1)
    def test_05_concurrent_execution_across_separate_instances(self):
        self._connect_rw(identity=self.op_id)
        self._connect_rw(identity=self.op_2)
        act = self._make_action(params={"sku": "SKU-1", "new_reorder_point": 66})
        tx, _ = self.tx_svc.plan_transaction(act.action_id, self.op_id)
        self.tx_repo.update_status(tx.transaction_id, "tenant_a", TransactionStatus.READY)

        gw1 = ExecutionGateway(store=self.act_store, tx_repo=SQLiteTransactionRepository(db_path=self.tx_db), gateway=self.db_gw, conn_reg=self.conn_reg, ledger=self.ledger)
        gw2 = ExecutionGateway(store=self.act_store, tx_repo=SQLiteTransactionRepository(db_path=self.tx_db), gateway=self.db_gw, conn_reg=self.conn_reg, ledger=self.ledger)
        barrier = threading.Barrier(2)
        outcomes = []

        def run(gw, ident):
            barrier.wait()
            try:
                r = gw.execute_transaction(tx.transaction_id, ident)
                outcomes.append(("ok", r.status.value))
            except ExecutionGatewayException as ex:
                outcomes.append(("denied", ex.code))

        t1 = threading.Thread(target=run, args=(gw1, self.op_id))
        t2 = threading.Thread(target=run, args=(gw2, self.op_2))
        t1.start(); t2.start(); t1.join(15); t2.join(15)
        self.assertEqual([o[0] for o in outcomes].count("ok"), 1, outcomes)
        self.assertEqual([o[0] for o in outcomes].count("denied"), 1, outcomes)

    # 6. AUDIT FAILURE ON REAL WRITE (P1)
    def test_06_audit_failure_marks_failed_or_unknown(self):
        self._connect_rw()
        act = self._make_action()
        tx, _ = self.tx_svc.plan_transaction(act.action_id, self.op_id)
        self.tx_repo.update_status(tx.transaction_id, "tenant_a", TransactionStatus.READY)
        with patch.object(self.ledger, "record_event", side_effect=RuntimeError("ledger disk full")):
            with self.assertRaises(ExecutionGatewayException) as ctx:
                self.gw.execute_transaction(tx.transaction_id, self.pm_id)
        self.assertEqual(ctx.exception.code, "AUDIT_PERSISTENCE_FAILED")
        self.assertEqual(self.tx_repo.get_by_id(tx.transaction_id, "tenant_a").status, TransactionStatus.FAILED_OR_UNKNOWN)

    # 7. LIVE PRECONDITIONS & AST-SAFE INVARIANTS (P1)
    def test_07_live_preconditions_and_invariants_not_hardcoded(self):
        self._connect_rw()
        act_m = self._make_action(
            act_type=ActionType.SCHEDULE_MAINTENANCE, res_type=ResourceType.MACHINE,
            res_id="M-DEAD", params={"machine_id": "M-DEAD"},
        )
        tx_m, val_m = self.tx_svc.plan_transaction(act_m.action_id, self.op_id)
        # Planner MUST NOT fabricate actual_value="OPERATIONAL" or is_satisfied=True
        m_prec = [p for p in tx_m.plan.preconditions if p.field == "machine.status"][0]
        self.assertIsNone(m_prec.actual_value)
        self.assertFalse(m_prec.is_satisfied)
        self.assertEqual(m_prec.source, "REQUIRES_LIVE_DB")
        # Live DB validation fails closed on DECOMMISSIONED machine
        eng = create_engine(f"sqlite:///{self.op_db}")
        try:
            live_val = self.tx_svc.validator.validate(tx_m, self.op_id, engine=eng, require_live_state=True)
            self.assertFalse(live_val.valid)
        finally:
            eng.dispose()
        # Execution also blocks DECOMMISSIONED machine
        with self.assertRaises(ExecutionGatewayException) as ctx_m:
            self.gw.execute_action(act_m.action_id, self.pm_id)
        self.assertEqual(ctx_m.exception.code, "PRECONDITION_FAILED")

        # Paused production line blocked
        act_l = self._make_action(
            act_type=ActionType.RESCHEDULE_PRODUCTION, res_type=ResourceType.PRODUCTION_LINE,
            res_id="L-OFF", params={"line_id": "L-OFF", "shift_hours": 8},
        )
        with self.assertRaises(ExecutionGatewayException) as ctx_l:
            self.gw.execute_action(act_l.action_id, self.pm_id)
        self.assertEqual(ctx_l.exception.code, "PRECONDITION_FAILED")

        # Violated invariants rejected (negative reorder_point, shift_hours > 24)
        act_neg = self._make_action(params={"sku": "SKU-1", "new_reorder_point": -5})
        with self.assertRaises(ExecutionGatewayException) as ctx_neg:
            self.gw.execute_action(act_neg.action_id, self.pm_id)
        self.assertEqual(ctx_neg.exception.code, "INVARIANT_VIOLATED")

        # Safe AST evaluator never executes code and returns None on missing operand
        self.assertEqual(evaluate_invariant_expression("quantity >= 0", {"quantity": 10})[0], True)
        self.assertEqual(evaluate_invariant_expression("quantity >= 0", {"quantity": -1})[0], False)
        self.assertIsNone(evaluate_invariant_expression("quantity >= 0", {})[0])
        self.assertIsNone(evaluate_invariant_expression("__import__('os').system('id')", {})[0])

    # 8. COMPLETE PLAN HASH INTEGRITY (P1)
    def test_08_plan_hash_covers_all_safety_fields(self):
        act = self._make_action(requires_approval=True, risk=RiskLevel.HIGH)
        tx, _ = self.tx_svc.plan_transaction(act.action_id, self.op_id)
        orig_hash = tx.plan.compute_hash()
        for field, mut in (
            ("requires_approval", False),
            ("risk_level", "LOW"),
            ("system_risk_level", "LOW"),
        ):
            copy_p = tx.plan.model_copy(deep=True)
            setattr(copy_p, field, mut)
            self.assertNotEqual(copy_p.compute_hash(), orig_hash, f"Hash must change when {field} mutates")
        copy_rb = tx.plan.model_copy(deep=True)
        copy_rb.rollback_plan.steps.append({"step": 99, "action": "TAMPER"})
        self.assertNotEqual(copy_rb.compute_hash(), orig_hash)
        copy_inv = tx.plan.model_copy(deep=True)
        copy_inv.invariants[0].rule_expression = "quantity >= -999"
        self.assertNotEqual(copy_inv.compute_hash(), orig_hash)

    # 9. MULTI-PLANT ISOLATION (P2)
    def test_09_plant_scope_isolation_and_no_cross_plant_mutation(self):
        self._connect_rw()
        # Same SKU exists in both plant_mumbai (50) and plant_pune (20)
        act_m = self._make_action(plant_id="plant_mumbai", params={"sku": "SKU-1", "new_reorder_point": 73})
        self.gw.execute_action(act_m.action_id, self.pm_id)
        with sqlite3.connect(self.op_db) as conn:
            self.assertEqual(conn.execute("SELECT reorder_point FROM inventory WHERE sku='SKU-1' AND plant_id='plant_mumbai'").fetchone()[0], 73)
            self.assertEqual(conn.execute("SELECT reorder_point FROM inventory WHERE sku='SKU-1' AND plant_id='plant_pune'").fetchone()[0], 20)

        # Empty string and wildcard '*' plant_id rejected at schema boundary (defense in depth)
        for bad_schema_plant in ("", "*"):
            with self.assertRaises(Exception):
                ActionTarget(resource_type=ResourceType.SKU, resource_id="SKU-1", plant_id=bad_schema_plant)

        # Missing (None) plant_id rejected at Execution Gateway
        act_none = self._make_action(plant_id=None)
        with self.assertRaises(ExecutionGatewayException) as ctx_none:
            self.gw.execute_action(act_none.action_id, self.pm_id)
        self.assertIn(ctx_none.exception.code, ("AUTHORIZATION_DENIED", "PLANT_SCOPE_REQUIRED"))

        # Even if a forged Action bypasses schema validation with plant_id='*', Execution Gateway rejects it
        act_forged = self._make_action(plant_id="plant_mumbai")
        act_forged.target = ActionTarget.model_construct(resource_type=ResourceType.SKU, resource_id="SKU-1", plant_id="*")
        with self.assertRaises(ExecutionGatewayException) as ctx_wc:
            self.gw._require_plant_id(act_forged, "inventory", True)
        self.assertEqual(ctx_wc.exception.code, "PLANT_SCOPE_REQUIRED")

    # 10. SIMULATOR BLOCKED IN PRODUCTION (P0)
    def test_10_simulator_blocked_in_production(self):
        with patch.object(config_mod, "IS_PRODUCTION", True):
            with self.assertRaises(RuntimeError):
                sim_mod.init_simulator_db(os.path.join(self.tmpdir.name, "should_not_exist.sqlite"))
            with self.assertRaises(RuntimeError):
                sim_mod.inject_random_anomaly(os.path.join(self.tmpdir.name, "should_not_exist.sqlite"))
            with self.assertRaises(RuntimeError):
                asyncio.run(sim_mod.run_factory_simulation_loop(1))
            with self.assertRaises(RuntimeError):
                sim_cli_mod.inject_random_anomaly(os.path.join(self.tmpdir.name, "should_not_exist.sqlite"))

    # 11. RUNTIME DDL BLOCKED IN PRODUCTION (P2)
    def test_11_runtime_schema_ddl_blocked_in_production(self):
        empty_db = os.path.join(self.tmpdir.name, "empty_prod.sqlite").replace("\\", "/")
        open(empty_db, "wb").close()
        self.db_gw.create_connection(
            DBConnectionRequest(
                database_type="SQLITE", connection_string=f"sqlite:///{empty_db}",
                access_mode=AccessMode.READ_WRITE, connection_id="conn_empty_prod", plant_id="plant_mumbai",
            ),
            identity=self.pm_id,
        )
        act = self._make_action()
        with patch.object(config_mod, "IS_PRODUCTION", True), patch.object(config_mod, "SAGE_ALLOW_RUNTIME_SCHEMA_DDL", False):
            with self.assertRaises(ExecutionGatewayException) as ctx:
                self.gw.execute_action(act.action_id, self.pm_id)
            self.assertEqual(ctx.exception.status_code, 424)
            self.assertEqual(ctx.exception.code, "TARGET_SCHEMA_MISSING")

    # 12. AUTONOMOUS EXECUTION BLOCKED BY DEFAULT (P0)
    def test_12_autonomous_writes_disabled_by_default(self):
        self._connect_rw()
        act = self._make_action()
        with patch.object(config_mod, "SAGE_AUTONOMOUS_EXECUTION_ENABLED", False):
            with self.assertRaises(ExecutionGatewayException) as ctx1:
                self.gw.execute_action(act.action_id, self.agent_id)
            self.assertEqual(ctx1.exception.code, "AUTONOMOUS_EXECUTION_DISABLED")
            with self.assertRaises(ExecutionGatewayException) as ctx2:
                self.gw.execute_action(act.action_id, self.pm_id, ExecutionRequest(action_id=act.action_id, autonomous=True))
            self.assertEqual(ctx2.exception.code, "AUTONOMOUS_EXECUTION_DISABLED")

    # 13. END-TO-END APPROVAL FLOW (P1)
    def test_13_transaction_approval_flow_and_two_person_rule(self):
        self._connect_rw()
        act = self._make_action(requires_approval=True, risk=RiskLevel.HIGH, status=ActionStatus.APPROVED)
        tx, _ = self.tx_svc.plan_transaction(act.action_id, self.op_id)
        self.assertEqual(tx.status, TransactionStatus.AWAITING_EXECUTION)

        # Unapproved execution blocked
        with self.assertRaises(ExecutionGatewayException) as ctx_un:
            self.gw.execute_transaction(tx.transaction_id, self.pm_id)
        self.assertEqual(ctx_un.exception.code, "APPROVAL_REQUIRED")

        # Self-approval blocked even if requester had PLANT_MANAGER role
        self_pm = Identity(user_id="op_1", tenant_id="tenant_a", workspace_id="ws_a", session_id="sess_a", roles=["PLANT_MANAGER"], assigned_plants=["plant_mumbai"], status="ACTIVE")
        with self.assertRaises(PermissionError):
            self.tx_svc.approve_transaction(tx.transaction_id, self_pm)

        # Distinct OPERATOR lacks transaction.approve permission
        with self.assertRaises(PermissionError):
            self.tx_svc.approve_transaction(tx.transaction_id, self.op_2)

        # Distinct PLANT_MANAGER approves binding plan hash -> READY -> executes cleanly
        approved_tx = self.tx_svc.approve_transaction(tx.transaction_id, self.pm_id, expected_plan_hash=tx.plan.compute_hash())
        self.assertEqual(approved_tx.status, TransactionStatus.READY)
        self.assertEqual(approved_tx.approved_by, "pm_1")
        self.assertEqual(approved_tx.approval_plan_hash, tx.plan.compute_hash())

        res = self.gw.execute_transaction(tx.transaction_id, self.pm_id)
        self.assertEqual(res.status, ExecutionStatus.SUCCEEDED)
        self.assertEqual(res.verification_status, "POSTCONDITION_VERIFIED")

        # Expired transaction cannot be approved
        act_exp = self._make_action(requires_approval=True, risk=RiskLevel.HIGH)
        tx_exp, _ = self.tx_svc.plan_transaction(act_exp.action_id, self.op_id)
        past_iso = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
        tx_exp.expires_at = past_iso
        tx_exp.plan.expires_at = past_iso
        tx_exp.plan.transaction_plan_hash = tx_exp.plan.compute_hash()
        self.tx_repo.save(tx_exp)
        with self.assertRaises(ValueError) as ctx_exp:
            self.tx_svc.approve_transaction(tx_exp.transaction_id, self.pm_id)
        self.assertIn("TRANSACTION_EXPIRED", str(ctx_exp.exception))

    # 14. SCOPED DURABLE IDEMPOTENCY ACROSS INSTANCES (P1)
    def test_14_durable_scoped_idempotency(self):
        self._connect_rw()
        act1 = self._make_action(params={"sku": "SKU-1", "new_reorder_point": 61})
        act2 = self._make_action(params={"sku": "SKU-1", "new_reorder_point": 62})
        key = "idem_scoped_key_1"

        res1 = self.gw.execute_action(act1.action_id, self.pm_id, ExecutionRequest(action_id=act1.action_id, idempotency_key=key))
        # Fresh gateway instance sees durable idempotency hit
        gw_fresh = ExecutionGateway(store=self.act_store, tx_repo=SQLiteTransactionRepository(db_path=self.tx_db), gateway=self.db_gw, conn_reg=self.conn_reg, ledger=self.ledger)
        res_dup = gw_fresh.execute_action(act1.action_id, self.pm_id, ExecutionRequest(action_id=act1.action_id, idempotency_key=key))
        self.assertEqual(res1.execution_id, res_dup.execution_id)

        # Reusing same key for a different action -> 409 IDEMPOTENCY_CONFLICT
        with self.assertRaises(ExecutionGatewayException) as ctx_act:
            gw_fresh.execute_action(act2.action_id, self.pm_id, ExecutionRequest(action_id=act2.action_id, idempotency_key=key))
        self.assertEqual(ctx_act.exception.code, "IDEMPOTENCY_CONFLICT")

        # Reusing same key by a different user -> 409 IDEMPOTENCY_CONFLICT
        with self.assertRaises(ExecutionGatewayException) as ctx_usr:
            gw_fresh.execute_action(act1.action_id, self.op_2, ExecutionRequest(action_id=act1.action_id, idempotency_key=key))
        self.assertEqual(ctx_usr.exception.code, "IDEMPOTENCY_CONFLICT")

    # 15. OPTIONAL SQL SERVER DRIVER CHECK (P2)
    def test_15_sql_server_driver_check_reports_clear_error(self):
        adapter = SQLServerAdapter()
        with patch("importlib.util.find_spec", return_value=None):
            with self.assertRaises(RuntimeError) as ctx:
                adapter.check_driver_available()
            self.assertIn("pyodbc", str(ctx.exception))

    # 16. APPROVAL BINDING, ENVELOPE CONSISTENCY & ACTION RE-HASH DRIFT
    def test_16_approval_binding_missing_hash_envelope_tamper_and_action_rehash_blocked(self):
        self._connect_rw()

        # (a) READY with approved_by & approval_reference but missing approval_plan_hash -> APPROVAL_BINDING_MISSING
        act_a = self._make_action(requires_approval=True, risk=RiskLevel.HIGH)
        tx_a, _ = self.tx_svc.plan_transaction(act_a.action_id, self.op_id)
        tx_a.status = TransactionStatus.READY
        tx_a.approved_by = "pm_1"
        tx_a.approval_reference = "apr_ref_missing_hash"
        tx_a.approval_plan_hash = None
        self.tx_repo.save(tx_a)
        with self.assertRaises(ExecutionGatewayException) as ctx_a:
            self.gw.execute_transaction(tx_a.transaction_id, self.pm_id)
        self.assertEqual(ctx_a.exception.code, "APPROVAL_BINDING_MISSING")

        # (b) READY with approval_plan_hash but missing approval_reference -> APPROVAL_BINDING_MISSING
        act_b = self._make_action(requires_approval=True, risk=RiskLevel.HIGH)
        tx_b, _ = self.tx_svc.plan_transaction(act_b.action_id, self.op_id)
        tx_b.status = TransactionStatus.READY
        tx_b.approved_by = "pm_1"
        tx_b.approval_reference = None
        tx_b.approval_plan_hash = tx_b.plan.compute_hash()
        self.tx_repo.save(tx_b)
        with self.assertRaises(ExecutionGatewayException) as ctx_b:
            self.gw.execute_transaction(tx_b.transaction_id, self.pm_id)
        self.assertEqual(ctx_b.exception.code, "APPROVAL_BINDING_MISSING")

        # (c) Outer tx.expires_at tampered relative to signed tx.plan.expires_at -> ENVELOPE_PLAN_MISMATCH
        act_c = self._make_action(requires_approval=True, risk=RiskLevel.HIGH)
        tx_c, _ = self.tx_svc.plan_transaction(act_c.action_id, self.op_id)
        approved_c = self.tx_svc.approve_transaction(tx_c.transaction_id, self.pm_id, expected_plan_hash=tx_c.plan.compute_hash())
        future_exp = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        with sqlite3.connect(self.tx_db) as conn:
            conn.execute("UPDATE transactions_v3 SET expires_at = ? WHERE transaction_id = ?", (future_exp, approved_c.transaction_id))
            conn.commit()
        with self.assertRaises(ExecutionGatewayException) as ctx_c:
            self.gw.execute_transaction(approved_c.transaction_id, self.pm_id)
        self.assertEqual(ctx_c.exception.code, "ENVELOPE_PLAN_MISMATCH")

        # (d) Bound action mutated AND action_hash recomputed after approval -> ACTION_HASH_DRIFT
        act_d = self._make_action(requires_approval=True, risk=RiskLevel.HIGH, params={"sku": "SKU-1", "new_reorder_point": 70})
        tx_d, _ = self.tx_svc.plan_transaction(act_d.action_id, self.op_id)
        self.tx_svc.approve_transaction(tx_d.transaction_id, self.pm_id, expected_plan_hash=tx_d.plan.compute_hash())
        mutated_d = self.act_store.get_by_id(act_d.action_id, "tenant_a")
        mutated_d.parameters = {"sku": "SKU-1", "new_reorder_point": 999}
        mutated_d.action_hash = mutated_d.compute_hash()
        self.act_store.save(mutated_d)
        with self.assertRaises(ExecutionGatewayException) as ctx_d:
            self.gw.execute_transaction(tx_d.transaction_id, self.pm_id)
        self.assertEqual(ctx_d.exception.code, "ACTION_HASH_DRIFT")

        # (e) Re-approving an already-approved READY transaction is rejected
        with self.assertRaises(ValueError):
            self.tx_svc.approve_transaction(tx_d.transaction_id, self.pm_id)

        # (f) claim_for_execution_atomic catches tampered outer expires_at AND expired plan_json.expires_at
        act_f = self._make_action(requires_approval=False)
        tx_f, _ = self.tx_svc.plan_transaction(act_f.action_id, self.op_id)
        self.tx_repo.update_status(tx_f.transaction_id, "tenant_a", TransactionStatus.READY)
        past_exp = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
        with sqlite3.connect(self.tx_db) as conn:
            plan_raw = conn.execute("SELECT plan_json FROM transactions_v3 WHERE transaction_id = ?", (tx_f.transaction_id,)).fetchone()[0]
            import json as _json
            pobj = _json.loads(plan_raw)
            pobj["expires_at"] = past_exp
            conn.execute("UPDATE transactions_v3 SET plan_json = ? WHERE transaction_id = ?", (_json.dumps(pobj), tx_f.transaction_id))
            conn.commit()
        claimed, reason, _, _ = self.tx_repo.claim_for_execution_atomic(
            tx_f.transaction_id, "tenant_a", "ws_a", [TransactionStatus.READY], "worker_test"
        )
        self.assertFalse(claimed)
        self.assertEqual(reason, "ENVELOPE_PLAN_MISMATCH")

        # When both outer and inner expires_at are expired, atomic claim rejects as EXPIRED
        act_g = self._make_action(requires_approval=False)
        tx_g, _ = self.tx_svc.plan_transaction(act_g.action_id, self.op_id)
        self.tx_repo.update_status(tx_g.transaction_id, "tenant_a", TransactionStatus.READY)
        with sqlite3.connect(self.tx_db) as conn:
            plan_raw = conn.execute("SELECT plan_json FROM transactions_v3 WHERE transaction_id = ?", (tx_g.transaction_id,)).fetchone()[0]
            import json as _json
            pobj = _json.loads(plan_raw)
            pobj["expires_at"] = past_exp
            conn.execute("UPDATE transactions_v3 SET expires_at = ?, plan_json = ? WHERE transaction_id = ?", (past_exp, _json.dumps(pobj), tx_g.transaction_id))
            conn.commit()
        claimed_g, reason_g, status_g, _ = self.tx_repo.claim_for_execution_atomic(
            tx_g.transaction_id, "tenant_a", "ws_a", [TransactionStatus.READY], "worker_test"
        )
        self.assertFalse(claimed_g)
        self.assertEqual(reason_g, "EXPIRED")
        self.assertEqual(status_g, TransactionStatus.EXPIRED.value)

    # 17. IN-TRANSACTION EXPIRY RECHECK ROLLS BACK MID-FLIGHT WRITE
    def test_17_in_transaction_expiry_recheck_rolls_back_write_on_midflight_expiry(self):
        self._connect_rw()
        act = self._make_action(params={"sku": "SKU-1", "new_reorder_point": 82})

        # Already expired at operational DB transaction entry
        past_exp = [(datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()]
        with self.assertRaises(ExecutionGatewayException) as ctx1:
            self.gw._execute_deterministic_adapter(act, self.pm_id, dry_run=False, expiry_candidates=past_exp)
        self.assertEqual(ctx1.exception.code, "TRANSACTION_EXPIRED")

        # Mid-flight expiry: passes entry check & pre-write check, expires right before commit -> SQL UPDATE rolled back!
        t0 = datetime.now(timezone.utc)
        exp_at = [(t0 + timedelta(seconds=5)).isoformat()]
        tick_seq = [t0, t0 + timedelta(seconds=1), t0 + timedelta(seconds=10)]
        call_idx = {"n": 0}

        class _ClockDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                idx = min(call_idx["n"], len(tick_seq) - 1)
                call_idx["n"] += 1
                return tick_seq[idx]

        with patch.object(exec_gw_mod, "datetime", _ClockDatetime):
            with self.assertRaises(ExecutionGatewayException) as ctx2:
                self.gw._execute_deterministic_adapter(act, self.pm_id, dry_run=False, expiry_candidates=exp_at)
        self.assertEqual(ctx2.exception.code, "TRANSACTION_EXPIRED")
        with sqlite3.connect(self.op_db) as conn:
            self.assertEqual(
                conn.execute("SELECT reorder_point FROM inventory WHERE sku='SKU-1' AND plant_id='plant_mumbai'").fetchone()[0],
                50,
            )

    # 18. CRASH AFTER WRITE BEFORE COMMIT RECORD & STALE-LEASE RECONCILIATION
    def test_18_crash_after_write_before_commit_record_and_stale_reconciliation(self):
        self._connect_rw()
        act = self._make_action(params={"sku": "SKU-1", "new_reorder_point": 77})
        tx, _ = self.tx_svc.plan_transaction(act.action_id, self.op_id)
        self.tx_repo.update_status(tx.transaction_id, "tenant_a", TransactionStatus.READY)
        claimed, _, _, _ = self.tx_repo.claim_for_execution_atomic(
            tx.transaction_id, "tenant_a", "ws_a", [TransactionStatus.READY], "worker_crashed"
        )
        self.assertTrue(claimed)
        # Execute real write + durable before-images, then simulate sudden worker crash (tx stays EXECUTING)
        self.gw._execute_deterministic_adapter(
            act, self.pm_id, dry_run=False, persist_before_images_for_tx=(tx.transaction_id, "tenant_a")
        )
        with sqlite3.connect(self.op_db) as conn:
            self.assertEqual(conn.execute("SELECT reorder_point FROM inventory WHERE sku='SKU-1' AND plant_id='plant_mumbai'").fetchone()[0], 77)

        # Fresh lease MUST reject reconciliation
        with self.assertRaises(ExecutionGatewayException) as ctx_active:
            self.gw.reconcile_stale_transaction(tx.transaction_id, self.pm_id, stale_after_seconds=300)
        self.assertEqual(ctx_active.exception.code, "LEASE_STILL_ACTIVE")

        # Corrupt/missing lease timestamp fails closed
        with sqlite3.connect(self.tx_db) as conn:
            conn.execute("UPDATE transactions_v3 SET lease_acquired_at = 'bad-ts' WHERE transaction_id = ?", (tx.transaction_id,))
            conn.commit()
        with self.assertRaises(ExecutionGatewayException) as ctx_bad_ts:
            self.gw.reconcile_stale_transaction(tx.transaction_id, self.pm_id, stale_after_seconds=300)
        self.assertEqual(ctx_bad_ts.exception.code, "INVALID_LEASE_TIMESTAMP")

        # Backdate lease past threshold -> reconciles honestly to ROLLBACK_PENDING (CRASH_WRITE_CONFIRMED)
        old_ts = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
        with sqlite3.connect(self.tx_db) as conn:
            conn.execute("UPDATE transactions_v3 SET lease_acquired_at = ? WHERE transaction_id = ?", (old_ts, tx.transaction_id))
            conn.commit()
        rec = self.gw.reconcile_stale_transaction(tx.transaction_id, self.pm_id, stale_after_seconds=300)
        self.assertEqual(rec["status"], TransactionStatus.ROLLBACK_PENDING.value)
        self.assertEqual(rec["reconciliation_code"], "CRASH_WRITE_CONFIRMED")

        # Subsequent rollback restores original value 50 and verifies read-back
        rb = self.gw.rollback_transaction(tx.transaction_id, self.pm_id)
        self.assertEqual(rb.status, ExecutionStatus.ROLLED_BACK)
        with sqlite3.connect(self.op_db) as conn:
            self.assertEqual(conn.execute("SELECT reorder_point FROM inventory WHERE sku='SKU-1' AND plant_id='plant_mumbai'").fetchone()[0], 50)

    # 19. CRASH MID-COMPENSATION RESUMES IDEMPOTENTLY (INSERT + UPDATE)
    def test_19_crash_mid_compensation_resumes_idempotently_with_insert_and_update(self):
        self._connect_rw()
        with sqlite3.connect(self.op_db) as conn:
            conn.execute("UPDATE inventory SET reorder_point = 99 WHERE sku='SKU-1' AND plant_id='plant_mumbai'")
            conn.commit()

        act = self._make_action()
        tx, _ = self.tx_svc.plan_transaction(act.action_id, self.op_id)
        old_ts = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
        tx.status = TransactionStatus.ROLLING_BACK
        tx.before_images = [
            {
                "table": "inventory", "pk_column": "sku", "pk_value": "SKU-1",
                "plant_id": "plant_mumbai", "has_plant_col": True, "op": "UPDATE",
                "before_row": {"sku": "SKU-1", "plant_id": "plant_mumbai", "reorder_point": 50, "quantity": 120, "location": "A-1"},
                "expected_after": {"reorder_point": 99},
                "rollback_state": "PENDING",
            },
            {
                "table": "orders", "pk_column": "order_id", "pk_value": "po_crash_1",
                "plant_id": "plant_mumbai", "has_plant_col": True, "op": "INSERT",
                "before_row": None,
                "expected_after": {"sku": "SKU-1", "quantity": 10, "status": "PLACED"},
                "rollback_state": "RESTORED_VERIFIED",
            },
        ]
        self.tx_repo.save(tx)
        with sqlite3.connect(self.tx_db) as conn:
            conn.execute("UPDATE transactions_v3 SET lease_acquired_at = ? WHERE transaction_id = ?", (old_ts, tx.transaction_id))
            conn.commit()

        rec = self.gw.reconcile_stale_transaction(tx.transaction_id, self.pm_id, stale_after_seconds=300)
        self.assertEqual(rec["status"], TransactionStatus.ROLLBACK_PENDING.value)
        rb = self.gw.rollback_transaction(tx.transaction_id, self.pm_id)
        self.assertEqual(rb.status, ExecutionStatus.ROLLED_BACK)
        self.assertEqual(rb.affected_rows, 2)
        with sqlite3.connect(self.op_db) as conn:
            self.assertEqual(conn.execute("SELECT reorder_point FROM inventory WHERE sku='SKU-1' AND plant_id='plant_mumbai'").fetchone()[0], 50)

        # Uncheckpointed missing INSERT row MUST fail closed (never fabricate success)
        act_u = self._make_action()
        tx_u, _ = self.tx_svc.plan_transaction(act_u.action_id, self.op_id)
        tx_u.status = TransactionStatus.COMMITTED
        tx_u.before_images = [
            {
                "table": "orders", "pk_column": "order_id", "pk_value": "po_uncheckpointed",
                "plant_id": "plant_mumbai", "has_plant_col": True, "op": "INSERT",
                "before_row": None, "rollback_state": "PENDING",
            }
        ]
        self.tx_repo.save(tx_u)
        with self.assertRaises(ExecutionGatewayException) as ctx_u:
            self.gw.rollback_transaction(tx_u.transaction_id, self.pm_id)
        self.assertEqual(ctx_u.exception.code, "ROLLBACK_FAILED")

    # 20. CRASH AFTER COMPENSATION BEFORE FINAL STATUS RECONCILES TO ROLLED_BACK
    def test_20_crash_after_compensation_before_final_status_reconciles_to_rolled_back(self):
        self._connect_rw()
        act = self._make_action()
        tx, _ = self.tx_svc.plan_transaction(act.action_id, self.op_id)
        old_ts = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
        tx.status = TransactionStatus.ROLLING_BACK
        tx.before_images = [
            {
                "table": "inventory", "pk_column": "sku", "pk_value": "SKU-1",
                "plant_id": "plant_mumbai", "has_plant_col": True, "op": "UPDATE",
                "before_row": {"sku": "SKU-1", "plant_id": "plant_mumbai", "reorder_point": 50, "quantity": 120, "location": "A-1"},
                "expected_after": {"reorder_point": 88},
                "rollback_state": "RESTORED_VERIFIED",
            }
        ]
        self.tx_repo.save(tx)
        with sqlite3.connect(self.tx_db) as conn:
            conn.execute("UPDATE transactions_v3 SET lease_acquired_at = ? WHERE transaction_id = ?", (old_ts, tx.transaction_id))
            conn.commit()
        rec = self.gw.reconcile_stale_transaction(tx.transaction_id, self.pm_id, stale_after_seconds=300)
        self.assertEqual(rec["status"], TransactionStatus.ROLLED_BACK.value)
        self.assertEqual(rec["reconciliation_code"], "CRASH_RECONCILED_ROLLED_BACK")
        self.assertEqual(self.tx_repo.get_by_id(tx.transaction_id, "tenant_a").status, TransactionStatus.ROLLED_BACK)

    # 21. DELETE, UNKNOWN OP, AND MISSING/WILDCARD PLANT PREIMAGES FAIL CLOSED
    def test_21_delete_and_unknown_compensation_and_missing_plant_preimage_fail_closed(self):
        self._connect_rw()
        bad_cases = [
            ("DELETE", "plant_mumbai", "DELETE_COMPENSATION_UNSUPPORTED"),
            ("TRUNCATE", "plant_mumbai", "UNSUPPORTED_COMPENSATION_OP"),
            ("UPDATE", "", "INVALID_PREIMAGE_METADATA"),
            ("UPDATE", "*", "INVALID_PREIMAGE_METADATA"),
        ]
        for op_name, plant_val, expected_err in bad_cases:
            with self.subTest(op=op_name, plant_id=plant_val):
                act = self._make_action()
                tx, _ = self.tx_svc.plan_transaction(act.action_id, self.op_id)
                tx.status = TransactionStatus.COMMITTED
                tx.before_images = [
                    {
                        "table": "inventory", "pk_column": "sku", "pk_value": "SKU-1",
                        "plant_id": plant_val, "has_plant_col": True, "op": op_name,
                        "before_row": {"sku": "SKU-1", "plant_id": "plant_mumbai", "reorder_point": 50, "quantity": 120, "location": "A-1"},
                    }
                ]
                self.tx_repo.save(tx)
                with self.assertRaises(ExecutionGatewayException) as ctx:
                    self.gw.rollback_transaction(tx.transaction_id, self.pm_id)
                self.assertEqual(ctx.exception.code, "ROLLBACK_FAILED")
                failed_steps = ctx.exception.details.get("failed_steps", [])
                self.assertTrue(any(expected_err in str(s.get("error", "")) for s in failed_steps), failed_steps)
                self.assertEqual(self.tx_repo.get_by_id(tx.transaction_id, "tenant_a").status, TransactionStatus.ROLLBACK_FAILED)
        with sqlite3.connect(self.op_db) as conn:
            self.assertEqual(conn.execute("SELECT reorder_point FROM inventory WHERE sku='SKU-1' AND plant_id='plant_mumbai'").fetchone()[0], 50)

    # 22. STRICT_EQ, POST-COMMIT READ-BACK MISMATCH & SERVER LIFESPAN PROD GUARD
    def test_22_post_commit_readback_strict_eq_and_server_lifespan_blocks_simulator_in_prod(self):
        self.assertFalse(_strict_eq(True, 1))
        self.assertFalse(_strict_eq(False, 0))
        self.assertTrue(_strict_eq(1, 1))
        self.assertTrue(_strict_eq(True, True))

        # Simulate external row tamper between commit and POST_COMMIT read-back
        self._connect_rw()
        act = self._make_action(params={"sku": "SKU-1", "new_reorder_point": 68})
        tx, _ = self.tx_svc.plan_transaction(act.action_id, self.op_id)
        self.tx_repo.update_status(tx.transaction_id, "tenant_a", TransactionStatus.READY)
        rec_conn = self.conn_reg.list_for_session("tenant_a", "ws_a", "sess_a")[-1]
        _, real_eng, _, _ = self.db_gw.manager.get_connection(
            tenant_id=rec_conn.tenant_id,
            workspace_id=rec_conn.workspace_id,
            session_id=rec_conn.session_id,
            connection_id=rec_conn.connection_id,
        )
        from contextlib import contextmanager
        orig_begin = real_eng.begin
        orig_connect = real_eng.connect
        tx_state = {"committed": False}
        op_db_path = self.op_db

        @contextmanager
        def _flagged_begin():
            with orig_begin() as c:
                yield c
            tx_state["committed"] = True

        def _tampering_connect():
            if tx_state["committed"]:
                with sqlite3.connect(op_db_path) as c:
                    c.execute("UPDATE inventory SET reorder_point = 999 WHERE sku='SKU-1' AND plant_id='plant_mumbai'")
                    c.commit()
            return orig_connect()

        with (
            patch.object(real_eng, "begin", side_effect=_flagged_begin),
            patch.object(real_eng, "connect", side_effect=_tampering_connect),
        ):
            with self.assertRaises(ExecutionGatewayException) as ctx_pc:
                self.gw.execute_transaction(tx.transaction_id, self.pm_id)
        self.assertEqual(ctx_pc.exception.code, "POST_COMMIT_VERIFICATION_FAILED")
        # Write already committed, so status MUST be FAILED_OR_UNKNOWN (never FAILED)
        self.assertEqual(
            self.tx_repo.get_by_id(tx.transaction_id, "tenant_a").status,
            TransactionStatus.FAILED_OR_UNKNOWN,
        )

        # Real server.lifespan MUST NOT launch factory simulator when IS_PRODUCTION=True even if SAGE_SIMULATOR_ENABLED=True
        class _FakeBus:
            def start(self):
                pass

            async def stop(self):
                pass

        async def _run_lifespan():
            with (
                patch.object(config_mod, "IS_PRODUCTION", True),
                patch.object(config_mod, "SAGE_SIMULATOR_ENABLED", True),
                patch.object(server_mod, "verify_production_boot_guards"),
                patch.object(server_mod, "get_event_bus", return_value=_FakeBus()),
                patch.object(server_mod.auth_session_service, "start_background_workers"),
                patch.object(server_mod.auth_session_service, "stop_background_workers"),
                patch.object(server_mod, "run_factory_simulation_loop") as mock_sim,
            ):
                async with server_mod.lifespan(server_mod.app):
                    pass
                mock_sim.assert_not_called()

        asyncio.run(_run_lifespan())

    # 23. MISSING / UNREADABLE / AMBIGUOUS MACHINE & LINE PRECONDITION TABLES FAIL CLOSED
    def test_23_missing_unreadable_and_ambiguous_machine_and_line_tables_fail_closed(self):
        self._connect_rw()

        # Positive paths succeed when authoritative tables exist and report healthy unique state
        with sqlite3.connect(self.op_db) as conn:
            conn.execute("INSERT INTO production_plans VALUES ('PLAN-OK', 'plant_mumbai', 500)")
            conn.commit()
        act_m_ok = self._make_action(
            act_type=ActionType.SCHEDULE_MAINTENANCE, res_type=ResourceType.MACHINE,
            res_id="M-OK", params={"machine_id": "M-OK"},
        )
        self.assertEqual(self.gw.execute_action(act_m_ok.action_id, self.pm_id).affected_rows, 1)
        act_l_ok = self._make_action(
            act_type=ActionType.RESCHEDULE_PRODUCTION, res_type=ResourceType.PRODUCTION_LINE,
            res_id="L-ON", params={"line_id": "L-ON", "shift_hours": 10},
        )
        self.assertEqual(self.gw.execute_action(act_l_ok.action_id, self.pm_id).affected_rows, 1)

        # (a) Missing machines row -> PRECONDITION_FAILED, 0 rows added
        with sqlite3.connect(self.op_db) as conn:
            sched_before = conn.execute("SELECT COUNT(*) FROM maintenance_schedules").fetchone()[0]
        act_m_missing_row = self._make_action(
            act_type=ActionType.SCHEDULE_MAINTENANCE, res_type=ResourceType.MACHINE,
            res_id="M-NONE", params={"machine_id": "M-NONE"},
        )
        with self.assertRaises(ExecutionGatewayException) as ctx_mr:
            self.gw.execute_action(act_m_missing_row.action_id, self.pm_id)
        self.assertEqual(ctx_mr.exception.code, "PRECONDITION_FAILED")

        # (b) Duplicate machine rows -> ambiguous state fails closed
        with sqlite3.connect(self.op_db) as conn:
            conn.execute("DROP TABLE machines")
            conn.execute("CREATE TABLE machines (machine_id TEXT, status TEXT)")
            conn.execute("INSERT INTO machines VALUES ('M-DUP', 'OPERATIONAL'), ('M-DUP', 'OPERATIONAL')")
            conn.commit()
        act_m_dup = self._make_action(
            act_type=ActionType.CREATE_MAINTENANCE_WORK_ORDER, res_type=ResourceType.MACHINE,
            res_id="M-DUP", params={"machine_id": "M-DUP"},
        )
        with self.assertRaises(ExecutionGatewayException) as ctx_md:
            self.gw.execute_action(act_m_dup.action_id, self.pm_id)
        self.assertEqual(ctx_md.exception.code, "PRECONDITION_FAILED")

        # (c) Unreadable machines table (missing status column) -> fails closed
        with sqlite3.connect(self.op_db) as conn:
            conn.execute("DROP TABLE machines")
            conn.execute("CREATE TABLE machines (machine_id TEXT)")
            conn.execute("INSERT INTO machines VALUES ('M-OK')")
            conn.commit()
        act_m_bad = self._make_action(
            act_type=ActionType.SCHEDULE_MAINTENANCE, res_type=ResourceType.MACHINE,
            res_id="M-OK", params={"machine_id": "M-OK"},
        )
        with self.assertRaises(ExecutionGatewayException) as ctx_mb:
            self.gw.execute_action(act_m_bad.action_id, self.pm_id)
        self.assertEqual(ctx_mb.exception.code, "PRECONDITION_FAILED")

        # (d) Missing machines table entirely -> MUST NOT bypass precondition check!
        with sqlite3.connect(self.op_db) as conn:
            conn.execute("DROP TABLE machines")
            conn.commit()
        for atype in (ActionType.SCHEDULE_MAINTENANCE, ActionType.CREATE_MAINTENANCE_WORK_ORDER):
            act_mt = self._make_action(
                act_type=atype, res_type=ResourceType.MACHINE,
                res_id="M-OK", params={"machine_id": "M-OK"},
            )
            with self.assertRaises(ExecutionGatewayException) as ctx_mt:
                self.gw.execute_action(act_mt.action_id, self.pm_id)
            self.assertEqual(ctx_mt.exception.code, "PRECONDITION_FAILED")
        with sqlite3.connect(self.op_db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM maintenance_schedules").fetchone()[0], sched_before)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM work_orders").fetchone()[0], 0)

        # (e) Missing, unreadable, null-status, and duplicate production_lines table -> all fail closed
        with sqlite3.connect(self.op_db) as conn:
            conn.execute("DROP TABLE production_lines")
            conn.execute("CREATE TABLE production_lines (line_id TEXT, status TEXT)")
            conn.execute("INSERT INTO production_lines VALUES ('L-DUP', 'ACTIVE'), ('L-DUP', 'ACTIVE'), ('L-NULL', NULL)")
            conn.commit()
        for lid, ptype, rtype, params in (
            ("L-NONE", ActionType.RESCHEDULE_PRODUCTION, ResourceType.PRODUCTION_LINE, {"line_id": "L-NONE", "shift_hours": 8}),
            ("L-DUP", ActionType.RESCHEDULE_PRODUCTION, ResourceType.PRODUCTION_LINE, {"line_id": "L-DUP", "shift_hours": 8}),
            ("L-NULL", ActionType.CHANGE_PRODUCTION_PLAN, ResourceType.PRODUCTION_PLAN, {"production_plan_id": "PLAN-OK", "line_id": "L-NULL", "target_units": 900}),
        ):
            act_l = self._make_action(act_type=ptype, res_type=rtype, res_id=lid, params=params)
            with self.assertRaises(ExecutionGatewayException) as ctx_l:
                self.gw.execute_action(act_l.action_id, self.pm_id)
            self.assertEqual(ctx_l.exception.code, "PRECONDITION_FAILED")

        with sqlite3.connect(self.op_db) as conn:
            conn.execute("DROP TABLE production_lines")
            conn.execute("CREATE TABLE production_lines (line_id TEXT)")
            conn.commit()
        act_l_badcol = self._make_action(
            act_type=ActionType.CHANGE_PRODUCTION_PLAN, res_type=ResourceType.PRODUCTION_PLAN,
            res_id="PLAN-OK", params={"production_plan_id": "PLAN-OK", "line_id": "L-ON", "target_units": 900},
        )
        with self.assertRaises(ExecutionGatewayException) as ctx_lbc:
            self.gw.execute_action(act_l_badcol.action_id, self.pm_id)
        self.assertEqual(ctx_lbc.exception.code, "PRECONDITION_FAILED")

        with sqlite3.connect(self.op_db) as conn:
            conn.execute("DROP TABLE production_lines")
            conn.commit()
        for ptype, rtype, rid, params in (
            (ActionType.RESCHEDULE_PRODUCTION, ResourceType.PRODUCTION_LINE, "L-ON", {"line_id": "L-ON", "shift_hours": 12}),
            (ActionType.CHANGE_PRODUCTION_PLAN, ResourceType.PRODUCTION_PLAN, "PLAN-OK", {"production_plan_id": "PLAN-OK", "line_id": "L-ON", "target_units": 900}),
        ):
            act_lt = self._make_action(act_type=ptype, res_type=rtype, res_id=rid, params=params)
            with self.assertRaises(ExecutionGatewayException) as ctx_lt:
                self.gw.execute_action(act_lt.action_id, self.pm_id)
            self.assertEqual(ctx_lt.exception.code, "PRECONDITION_FAILED")
        with sqlite3.connect(self.op_db) as conn:
            self.assertEqual(conn.execute("SELECT shift_hours FROM production_schedules WHERE line_id='L-ON'").fetchone()[0], 10)
            self.assertEqual(conn.execute("SELECT target_units FROM production_plans WHERE plan_id='PLAN-OK'").fetchone()[0], 500)

    # 24. NON-UNIQUE SCHEMA, DUPLICATE KEYS & MULTI-ROW UPDATE ROLLBACK
    def test_24_duplicate_keys_non_unique_schema_and_multi_row_updates_fail_closed(self):
        dup_db = os.path.join(self.tmpdir.name, "dup.sqlite").replace("\\", "/")
        with sqlite3.connect(dup_db) as conn:
            conn.execute("""
                CREATE TABLE inventory (
                    sku TEXT NOT NULL,
                    plant_id TEXT NOT NULL,
                    reorder_point INT NOT NULL,
                    quantity INT NOT NULL,
                    location TEXT NOT NULL
                )
            """)
            conn.execute("INSERT INTO inventory VALUES ('SKU-DUP', 'plant_mumbai', 50, 100, 'A-1')")
            conn.execute("INSERT INTO inventory VALUES ('SKU-DUP', 'plant_mumbai', 50, 100, 'A-2')")
            conn.execute("CREATE TABLE production_lines (line_id TEXT PRIMARY KEY, status TEXT NOT NULL)")
            conn.execute("INSERT INTO production_lines VALUES ('L-ON', 'ACTIVE')")
            conn.execute("CREATE TABLE production_schedules (line_id TEXT NOT NULL, plant_id TEXT NOT NULL, shift_hours INT NOT NULL)")
            conn.execute("INSERT INTO production_schedules VALUES ('L-ON', 'plant_mumbai', 8), ('L-ON', 'plant_mumbai', 8)")
            conn.execute("CREATE TABLE execution_fence_v3 (transaction_id TEXT PRIMARY KEY, fencing_token INTEGER NOT NULL, worker_id TEXT NOT NULL, updated_at TEXT NOT NULL)")
            conn.commit()
        self.db_gw.create_connection(
            DBConnectionRequest(
                database_type="SQLITE", connection_string=f"sqlite:///{dup_db}",
                access_mode=AccessMode.READ_WRITE, connection_id="conn_dup_rw", plant_id="plant_mumbai",
            ),
            identity=self.pm_id,
        )

        # (a) Schema without PK/UNIQUE covering predicate fails closed BEFORE writing
        act_dup = self._make_action(res_id="SKU-DUP", params={"sku": "SKU-DUP", "new_reorder_point": 77})
        with self.assertRaises(ExecutionGatewayException) as ctx_nu:
            self.gw.execute_action(act_dup.action_id, self.pm_id)
        self.assertEqual(ctx_nu.exception.status_code, 424)
        self.assertEqual(ctx_nu.exception.code, "NON_UNIQUE_TARGET_KEY")

        act_sched = self._make_action(
            act_type=ActionType.RESCHEDULE_PRODUCTION, res_type=ResourceType.PRODUCTION_LINE,
            res_id="L-ON", params={"line_id": "L-ON", "shift_hours": 12},
        )
        with self.assertRaises(ExecutionGatewayException) as ctx_sn:
            self.gw.execute_action(act_sched.action_id, self.pm_id)
        self.assertEqual(ctx_sn.exception.code, "NON_UNIQUE_TARGET_KEY")

        # (b) Even if schema check is bypassed, multi-row SELECT/UPDATE rolls back and fails closed
        act_bypass = self._make_action(res_id="SKU-DUP", params={"sku": "SKU-DUP", "new_reorder_point": 88})
        with patch.object(self.gw, "_assert_unique_target_key"):
            with self.assertRaises(ExecutionGatewayException) as ctx_mr:
                self.gw.execute_action(act_bypass.action_id, self.pm_id)
        self.assertEqual(ctx_mr.exception.code, "AMBIGUOUS_TARGET_ROW")
        with sqlite3.connect(dup_db) as conn:
            vals = [r[0] for r in conn.execute("SELECT reorder_point FROM inventory WHERE sku='SKU-DUP' AND plant_id='plant_mumbai'").fetchall()]
            self.assertEqual(vals, [50, 50])

        # (b2) Even if pre-write SELECT only saw 1 row (e.g., concurrent insert before UPDATE), rowcount==2 rolls back -> AMBIGUOUS_TARGET_UPDATE
        act_upd = self._make_action(res_id="SKU-DUP", params={"sku": "SKU-DUP", "new_reorder_point": 91})
        orig_sel = exec_gw_mod.text
        class _FakeMappingSingle:
            def __init__(self, real_res):
                self._real = real_res
            def mappings(self):
                return self
            def fetchmany(self, n):
                return self._real.mappings().fetchmany(1)
        from sqlalchemy import engine as _sa_eng
        orig_conn_exec = _sa_eng.Connection.execute
        def _single_select_conn_exec(conn_self, stmt, *a, **kw):
            res = orig_conn_exec(conn_self, stmt, *a, **kw)
            if "SELECT * FROM inventory WHERE sku = :sku AND plant_id = :plant_id" in str(stmt):
                return _FakeMappingSingle(res)
            return res
        with (
            patch.object(self.gw, "_assert_unique_target_key"),
            patch.object(_sa_eng.Connection, "execute", _single_select_conn_exec),
        ):
            with self.assertRaises(ExecutionGatewayException) as ctx_au:
                self.gw.execute_action(act_upd.action_id, self.pm_id)
        self.assertEqual(ctx_au.exception.code, "AMBIGUOUS_TARGET_UPDATE")
        with sqlite3.connect(dup_db) as conn:
            vals2 = [r[0] for r in conn.execute("SELECT reorder_point FROM inventory WHERE sku='SKU-DUP' AND plant_id='plant_mumbai'").fetchall()]
            self.assertEqual(vals2, [50, 50])

        # (c) Composite PK (sku, plant_id, location) is NOT covered by WHERE (sku, plant_id) -> rejected
        comp_db = os.path.join(self.tmpdir.name, "comp.sqlite").replace("\\", "/")
        with sqlite3.connect(comp_db) as conn:
            conn.execute("""
                CREATE TABLE inventory (
                    sku TEXT NOT NULL,
                    plant_id TEXT NOT NULL,
                    location TEXT NOT NULL,
                    reorder_point INT NOT NULL,
                    quantity INT NOT NULL,
                    PRIMARY KEY (sku, plant_id, location)
                )
            """)
            conn.execute("INSERT INTO inventory VALUES ('SKU-C', 'plant_mumbai', 'L1', 50, 100)")
            conn.execute("INSERT INTO inventory VALUES ('SKU-C', 'plant_mumbai', 'L2', 50, 100)")
            conn.commit()
        self.db_gw.create_connection(
            DBConnectionRequest(
                database_type="SQLITE", connection_string=f"sqlite:///{comp_db}",
                access_mode=AccessMode.READ_WRITE, connection_id="conn_comp_rw", plant_id="plant_mumbai",
            ),
            identity=self.pm_id,
        )
        act_comp = self._make_action(res_id="SKU-C", params={"sku": "SKU-C", "new_reorder_point": 61})
        with self.assertRaises(ExecutionGatewayException) as ctx_comp:
            self.gw.execute_action(act_comp.action_id, self.pm_id)
        self.assertEqual(ctx_comp.exception.code, "NON_UNIQUE_TARGET_KEY")

        # (d) Direct read-back duplicate check rejects 2 matching rows via fetchmany(2)
        eng_dup = create_engine(f"sqlite:///{dup_db}")
        try:
            with eng_dup.connect() as c:
                with self.assertRaises(ExecutionGatewayException) as ctx_rb:
                    self.gw._verify_single_row_readback(
                        c, "inventory", "sku", "SKU-DUP", {"reorder_point": 50}, True, "plant_mumbai"
                    )
                self.assertEqual(ctx_rb.exception.code, "AMBIGUOUS_TARGET_READBACK")
        finally:
            eng_dup.dispose()

        # (e) Single-column PK (sku) IS a subset of WHERE (sku, plant_id) -> succeeds cleanly on 1 row
        pk1_db = os.path.join(self.tmpdir.name, "pk1.sqlite").replace("\\", "/")
        with sqlite3.connect(pk1_db) as conn:
            conn.execute("CREATE TABLE inventory (sku TEXT PRIMARY KEY, plant_id TEXT NOT NULL, reorder_point INT NOT NULL, quantity INT NOT NULL, location TEXT NOT NULL)")
            conn.execute("INSERT INTO inventory VALUES ('SKU-1', 'plant_mumbai', 50, 100, 'A-1')")
            conn.commit()
        self.db_gw.create_connection(
            DBConnectionRequest(
                database_type="SQLITE", connection_string=f"sqlite:///{pk1_db}",
                access_mode=AccessMode.READ_WRITE, connection_id="conn_pk1_rw", plant_id="plant_mumbai",
            ),
            identity=self.pm_id,
        )
        act_pk1 = self._make_action(res_id="SKU-1", params={"sku": "SKU-1", "new_reorder_point": 64})
        self.assertEqual(self.gw.execute_action(act_pk1.action_id, self.pm_id).affected_rows, 1)

    # 25. MONOTONIC WORKER FENCING ACROSS CONCURRENT WORKERS & TWO DATABASES
    def test_25_worker_fencing_blocks_paused_worker_late_write_and_clobber(self):
        self._connect_rw()

        # Scenario 1: Worker A pauses AFTER passing coordination-DB fence check right before op DB write.
        # Reconciler reclaims stale lease and bumps token in BOTH transactions_v3 & execution_fence_v3.
        # When Worker A resumes, execution_fence_v3 atomically rejects the late write (LEASE_FENCED_OUT).
        repo_a = SQLiteTransactionRepository(db_path=self.tx_db)
        repo_b = SQLiteTransactionRepository(db_path=self.tx_db)
        repo_rec = SQLiteTransactionRepository(db_path=self.tx_db)
        gw_a = ExecutionGateway(store=self.act_store, tx_repo=repo_a, gateway=self.db_gw, conn_reg=self.conn_reg, ledger=self.ledger)
        gw_b = ExecutionGateway(store=self.act_store, tx_repo=repo_b, gateway=self.db_gw, conn_reg=self.conn_reg, ledger=self.ledger)
        gw_rec = ExecutionGateway(store=self.act_store, tx_repo=repo_rec, gateway=self.db_gw, conn_reg=self.conn_reg, ledger=self.ledger)
        gw_a._worker_id = "worker_a"
        gw_b._worker_id = "worker_b"
        gw_rec._worker_id = "reconciler_1"

        act_1 = self._make_action(params={"sku": "SKU-1", "new_reorder_point": 999})
        tx_1, _ = self.tx_svc.plan_transaction(act_1.action_id, self.op_id)
        self.tx_repo.update_status(tx_1.transaction_id, "tenant_a", TransactionStatus.READY)

        paused_a = threading.Event()
        resume_a = threading.Event()
        real_verify_a = repo_a.verify_lease_fence_atomic
        pause_once = {"done": False}

        def _pausing_verify_a(*args, **kwargs):
            res = real_verify_a(*args, **kwargs)
            if res[0] and not pause_once["done"]:
                pause_once["done"] = True
                paused_a.set()
                resume_a.wait(timeout=10)
            return res

        worker_a_out = []

        def _run_worker_a():
            try:
                gw_a.execute_transaction(tx_1.transaction_id, self.op_id)
                worker_a_out.append(("ok", None))
            except ExecutionGatewayException as ex:
                worker_a_out.append(("err", ex.code))

        with patch.object(repo_a, "verify_lease_fence_atomic", side_effect=_pausing_verify_a):
            ta = threading.Thread(target=_run_worker_a)
            ta.start()
            self.assertTrue(paused_a.wait(timeout=10), "Worker A never hit pre-write fence pause")

            old_ts = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
            with sqlite3.connect(self.tx_db) as conn:
                conn.execute("UPDATE transactions_v3 SET lease_acquired_at = ? WHERE transaction_id = ?", (old_ts, tx_1.transaction_id))
                conn.commit()
            rec_1 = gw_rec.reconcile_stale_transaction(tx_1.transaction_id, self.pm_id, stale_after_seconds=300)
            self.assertEqual(rec_1["status"], TransactionStatus.FAILED_OR_UNKNOWN.value)

            # Direct coordination-DB fence enforcement checks on stale token 1
            self.assertFalse(repo_a.save_before_images_atomic(tx_1.transaction_id, "tenant_a", [{"table": "inventory"}], expected_worker_id="worker_a", expected_fencing_token=1))
            self.assertFalse(repo_a.record_execution_outcome_atomic(tx_1.transaction_id, "tenant_a", TransactionStatus.COMMITTED, expected_worker_id="worker_a", expected_fencing_token=1))

            resume_a.set()
            ta.join(timeout=10)

        self.assertEqual(worker_a_out, [("err", "LEASE_FENCED_OUT")])
        with sqlite3.connect(self.op_db) as conn:
            self.assertEqual(conn.execute("SELECT reorder_point FROM inventory WHERE sku='SKU-1' AND plant_id='plant_mumbai'").fetchone()[0], 50)
        self.assertEqual(self.tx_repo.get_by_id(tx_1.transaction_id, "tenant_a").status, TransactionStatus.FAILED_OR_UNKNOWN)
        self.assertNotEqual(self.act_store.get_by_id(act_1.action_id, "tenant_a").status, ActionStatus.SUCCEEDED)

        # Scenario 2: Worker A paused during rollback, Reconciler reclaims (tok bumped),
        # Worker B completes rollback (ROLLED_BACK), then Worker A resumes and is fenced out everywhere.
        with sqlite3.connect(self.op_db) as conn:
            conn.execute("UPDATE inventory SET reorder_point = 77 WHERE sku='SKU-1' AND plant_id='plant_mumbai'")
            conn.commit()
        act_2 = self._make_action()
        tx_2, _ = self.tx_svc.plan_transaction(act_2.action_id, self.op_id)
        tx_2.status = TransactionStatus.COMMITTED
        tx_2.before_images = [{
            "table": "inventory", "pk_column": "sku", "pk_value": "SKU-1",
            "plant_id": "plant_mumbai", "has_plant_col": True, "op": "UPDATE",
            "before_row": {"sku": "SKU-1", "plant_id": "plant_mumbai", "reorder_point": 50, "quantity": 120, "location": "A-1"},
            "expected_after": {"reorder_point": 77},
            "rollback_state": "PENDING",
        }]
        self.tx_repo.save(tx_2)

        paused_rb = threading.Event()
        resume_rb = threading.Event()
        pause_rb_once = {"done": False}

        def _pausing_verify_rb(*args, **kwargs):
            res = real_verify_a(*args, **kwargs)
            if res[0] and not pause_rb_once["done"]:
                pause_rb_once["done"] = True
                paused_rb.set()
                resume_rb.wait(timeout=10)
            return res

        rb_a_out = []

        def _run_rb_a():
            try:
                gw_a.rollback_transaction(tx_2.transaction_id, self.pm_id)
                rb_a_out.append(("ok", None))
            except ExecutionGatewayException as ex:
                rb_a_out.append(("err", ex.code))

        with patch.object(repo_a, "verify_lease_fence_atomic", side_effect=_pausing_verify_rb):
            ta2 = threading.Thread(target=_run_rb_a)
            ta2.start()
            self.assertTrue(paused_rb.wait(timeout=10), "Worker A never hit rollback fence pause")

            old_ts = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
            with sqlite3.connect(self.tx_db) as conn:
                conn.execute("UPDATE transactions_v3 SET lease_acquired_at = ? WHERE transaction_id = ?", (old_ts, tx_2.transaction_id))
                conn.commit()
            rec_2 = gw_rec.reconcile_stale_transaction(tx_2.transaction_id, self.pm_id, stale_after_seconds=300)
            self.assertEqual(rec_2["status"], TransactionStatus.ROLLBACK_PENDING.value)

            rb_b = gw_b.rollback_transaction(tx_2.transaction_id, self.pm_id)
            self.assertEqual(rb_b.status, ExecutionStatus.ROLLED_BACK)
            self.assertFalse(repo_a.update_before_image_step_state_atomic(tx_2.transaction_id, "tenant_a", 0, "FAILED", expected_worker_id="worker_a", expected_fencing_token=1))

            resume_rb.set()
            ta2.join(timeout=10)

        self.assertEqual(rb_a_out, [("err", "LEASE_FENCED_OUT")])
        self.assertEqual(self.tx_repo.get_by_id(tx_2.transaction_id, "tenant_a").status, TransactionStatus.ROLLED_BACK)
        with sqlite3.connect(self.op_db) as conn:
            self.assertEqual(conn.execute("SELECT reorder_point FROM inventory WHERE sku='SKU-1' AND plant_id='plant_mumbai'").fetchone()[0], 50)

        # Scenario 3: In production, missing execution_fence_v3 fails closed (424 FENCING_TABLE_MISSING)
        nofence_db = os.path.join(self.tmpdir.name, "nofence.sqlite").replace("\\", "/")
        with sqlite3.connect(nofence_db) as conn:
            conn.execute("CREATE TABLE inventory (sku TEXT NOT NULL, plant_id TEXT NOT NULL, reorder_point INT NOT NULL, quantity INT NOT NULL, location TEXT NOT NULL, PRIMARY KEY (sku, plant_id))")
            conn.execute("INSERT INTO inventory VALUES ('SKU-1', 'plant_mumbai', 50, 120, 'A-1')")
            conn.commit()
        self.db_gw.create_connection(
            DBConnectionRequest(
                database_type="SQLITE", connection_string=f"sqlite:///{nofence_db}",
                access_mode=AccessMode.READ_WRITE, connection_id="conn_nofence", plant_id="plant_mumbai",
            ),
            identity=self.pm_id,
        )
        act_nf = self._make_action()
        tx_nf, _ = self.tx_svc.plan_transaction(act_nf.action_id, self.op_id)
        self.tx_repo.update_status(tx_nf.transaction_id, "tenant_a", TransactionStatus.READY)
        with patch.object(config_mod, "IS_PRODUCTION", True):
            with self.assertRaises(ExecutionGatewayException) as ctx_nf:
                self.gw.execute_transaction(tx_nf.transaction_id, self.pm_id)
        self.assertEqual(ctx_nf.exception.status_code, 424)
        self.assertEqual(ctx_nf.exception.code, "FENCING_TABLE_MISSING")

    # 26. LEGACY SQLITE MIGRATION ADDS MONOTONIC FENCING_TOKEN
    def test_26_monotonic_fencing_token_migration_on_legacy_sqlite_db(self):
        legacy_db = os.path.join(self.tmpdir.name, "legacy_tx.sqlite")
        with sqlite3.connect(legacy_db) as conn:
            conn.execute("""
                CREATE TABLE transactions_v3 (
                    transaction_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    plant_id TEXT,
                    action_id TEXT NOT NULL,
                    action_version TEXT NOT NULL,
                    status TEXT NOT NULL,
                    transaction_type TEXT NOT NULL,
                    data_mode TEXT NOT NULL,
                    access_mode TEXT NOT NULL,
                    idempotency_key TEXT,
                    transaction_plan_hash TEXT NOT NULL,
                    plan_json TEXT NOT NULL,
                    failure_reason TEXT,
                    failure_code TEXT,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            conn.commit()
        repo = SQLiteTransactionRepository(db_path=legacy_db)
        with sqlite3.connect(legacy_db) as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(transactions_v3)").fetchall()}
        self.assertIn("fencing_token", cols)

        act = self._make_action()
        tx, _ = self.tx_svc.plan_transaction(act.action_id, self.op_id)
        tx.status = TransactionStatus.READY
        repo.save(tx)

        ok1, _, _, tok1 = repo.claim_for_execution_atomic(tx.transaction_id, "tenant_a", "ws_a", [TransactionStatus.READY], "w1")
        self.assertTrue(ok1)
        old_ts = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
        with sqlite3.connect(legacy_db) as conn:
            conn.execute("UPDATE transactions_v3 SET lease_acquired_at = ? WHERE transaction_id = ?", (old_ts, tx.transaction_id))
            conn.commit()
        ok2, _, _, tok2 = repo.begin_stale_lease_reconciliation_atomic(tx.transaction_id, "tenant_a", "ws_a", 300, "rec_1")
        self.assertTrue(ok2)
        self.assertTrue(repo.record_execution_outcome_atomic(tx.transaction_id, "tenant_a", TransactionStatus.ROLLBACK_PENDING, expected_worker_id="rec_1", expected_fencing_token=tok2))
        ok3, _, _, tok3 = repo.claim_for_rollback_atomic(tx.transaction_id, "tenant_a", "ws_a", "w2")
        self.assertTrue(ok3)
        self.assertEqual((tok1, tok2, tok3), (1, 2, 3))


if __name__ == "__main__":
    unittest.main()
