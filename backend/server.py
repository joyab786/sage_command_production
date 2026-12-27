# backend/server.py
"""
SageCommand V3 FastAPI Server Entrypoint
Mounts CORS middleware, Security Headers, Request Size Limiter, API routes, WebSocket nervous system, and background simulation loop.
"""

import asyncio
from contextlib import asynccontextmanager
import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

# Dual import shim supports running both from backend/ (PYTHONPATH=backend) and repo root (backend.*).
try:
    from core import config as config_mod
    from core.config import SAGE_ALLOWED_ORIGINS, IS_PRODUCTION
    from core.auth import verify_production_boot_guards
    from migrations.auth_revocation.runner import LATEST_AUTH_SCHEMA_VERSION
    from services.auth_session_service import auth_session_service
    from governance.middleware import (
        SecurityHeadersMiddleware,
        RequestSizeLimiterMiddleware,
        safe_production_exception_handler
    )
    from services.simulator import run_factory_simulation_loop
    from api.routes import router as api_router
    from api.auth_routes import router as auth_router
    from api.websocket import router as ws_router
    from api.database_routes import router as database_router
    from api.action_routes import router as action_router
    from api.policy_routes import router as policy_router
    from api.authorization_routes import router as authorization_router
    from api.audit_routes import router as audit_router
    from api.transaction_routes import router as transaction_router
    from api.ontology_routes import router as ontology_router
    from api.knowledge_graph_routes import router as knowledge_graph_router
    from api.digital_twin_routes import router as digital_twin_router
    from api.data_quality_routes import router as data_quality_router
    from api.anomaly_routes import router as anomaly_router
    from api.event_routes import router as event_router
    from api.event_bus_routes import router as event_bus_router
    from api.incident_routes import router as incident_router
    from api.rca_routes import router as rca_router
    from api.blast_radius_routes import router as blast_radius_router
    from api.predictive_maintenance_routes import router as predictive_maintenance_router
    from api.demand_forecasting_routes import router as demand_forecasting_router
    from api.supplier_risk_routes import router as supplier_risk_router
    from api.sla_customer_risk_routes import router as sla_customer_risk_router
    from api.financial_impact_routes import router as financial_impact_router
    from api.sustainability_routes import router as sustainability_router
    from api.sensor_fusion_routes import router as sensor_fusion_router
    from api.what_if_simulation_routes import router as what_if_simulation_router
    from api.optimization_routes import router as optimization_router
    from api.decision_engine_routes import router as decision_engine_router
    from api.evidence_explainability_routes import router as evidence_explainability_router
    from api.confidence_uncertainty_routes import router as confidence_uncertainty_router
    from api.sop_rag_routes import router as sop_rag_router
    from api.organizational_memory_routes import router as organizational_memory_router
    from api.mission_routes import router as mission_router
    from api.verification_routes import router as verification_router, feedback_router
    from api.autonomy_routes import router as autonomy_router
    from api.outcome_learning_routes import router as outcome_learning_router
    from services.outcome_learning_event_handler import outcome_learning_event_handler
    from services.event_bus import get_event_bus
    from services.verification_trigger_coordinator import get_verification_trigger_coordinator
    from core.config import (
        SAGE_CLOSED_LOOP_ENABLED,
        SAGE_VERIFICATION_EVENT_TRIGGER_ENABLED,
        SAGE_CLOSED_LOOP_SUBSCRIPTION_SCOPES,
        SAGE_OUTCOME_EVALUATION_ENABLED,
    )


except (ImportError, ModuleNotFoundError):
    from backend.core import config as config_mod
    from backend.core.config import SAGE_ALLOWED_ORIGINS, IS_PRODUCTION
    from backend.core.auth import verify_production_boot_guards
    from backend.migrations.auth_revocation.runner import LATEST_AUTH_SCHEMA_VERSION
    from backend.services.auth_session_service import auth_session_service
    from backend.governance.middleware import (
        SecurityHeadersMiddleware,
        RequestSizeLimiterMiddleware,
        safe_production_exception_handler
    )
    from backend.services.simulator import run_factory_simulation_loop
    from backend.api.routes import router as api_router
    from backend.api.auth_routes import router as auth_router
    from backend.api.websocket import router as ws_router
    from backend.api.database_routes import router as database_router
    from backend.api.action_routes import router as action_router
    from backend.api.policy_routes import router as policy_router
    from backend.api.authorization_routes import router as authorization_router
    from backend.api.audit_routes import router as audit_router
    from backend.api.transaction_routes import router as transaction_router
    from backend.api.ontology_routes import router as ontology_router
    from backend.api.knowledge_graph_routes import router as knowledge_graph_router
    from backend.api.digital_twin_routes import router as digital_twin_router
    from backend.api.data_quality_routes import router as data_quality_router
    from backend.api.anomaly_routes import router as anomaly_router
    from backend.api.event_routes import router as event_router
    from backend.api.event_bus_routes import router as event_bus_router
    from backend.api.incident_routes import router as incident_router
    from backend.api.rca_routes import router as rca_router
    from backend.api.blast_radius_routes import router as blast_radius_router
    from backend.api.predictive_maintenance_routes import router as predictive_maintenance_router
    from backend.api.demand_forecasting_routes import router as demand_forecasting_router
    from backend.api.supplier_risk_routes import router as supplier_risk_router
    from backend.api.sla_customer_risk_routes import router as sla_customer_risk_router
    from backend.api.financial_impact_routes import router as financial_impact_router
    from backend.api.sustainability_routes import router as sustainability_router
    from backend.api.sensor_fusion_routes import router as sensor_fusion_router
    from backend.api.what_if_simulation_routes import router as what_if_simulation_router
    from backend.api.optimization_routes import router as optimization_router
    from backend.api.decision_engine_routes import router as decision_engine_router
    from backend.api.evidence_explainability_routes import router as evidence_explainability_router
    from backend.api.confidence_uncertainty_routes import router as confidence_uncertainty_router
    from backend.api.sop_rag_routes import router as sop_rag_router
    from backend.api.organizational_memory_routes import router as organizational_memory_router
    from backend.api.mission_routes import router as mission_router
    from backend.api.verification_routes import router as verification_router, feedback_router
    from backend.api.autonomy_routes import router as autonomy_router
    from backend.api.outcome_learning_routes import router as outcome_learning_router
    from backend.services.outcome_learning_event_handler import outcome_learning_event_handler
    from backend.services.event_bus import get_event_bus
    from backend.services.verification_trigger_coordinator import get_verification_trigger_coordinator
    from backend.core.config import (
        SAGE_CLOSED_LOOP_ENABLED,
        SAGE_VERIFICATION_EVENT_TRIGGER_ENABLED,
        SAGE_CLOSED_LOOP_SUBSCRIPTION_SCOPES,
        SAGE_OUTCOME_EVALUATION_ENABLED,
    )



@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    FastAPI Lifespan Context Manager.
    Replaces deprecated @app.on_event startup and shutdown hooks.
    Enforces fail-closed production startup guards before accepting any traffic.
    """
    # 1. Production Startup Boot Guard (fail-closed before starting background tasks or accepting traffic)
    verify_production_boot_guards()

    # 2. Background Event Bus & Optional Dev/Test Simulator Initialization
    print(" [Server Startup] Launching Internal Event Bus workers...")
    event_bus = get_event_bus()
    event_bus.start()
    # Hard guard: factory simulator may never mutate operational DBs in production, even if enabled via env.
    sim_task = None
    if not config_mod.IS_PRODUCTION and config_mod.SAGE_SIMULATOR_ENABLED:
        print(" [Server Startup] Launching Factory Simulator background anomaly generator (non-production opt-in)...")
        sim_task = asyncio.create_task(run_factory_simulation_loop(interval_seconds=40))
    else:
        print(" [Server Startup] Factory Simulator disabled (production mode or SAGE_SIMULATOR_ENABLED=false).")

    # Closed-loop event triggering is opt-in and only registers explicit tenant:workspace:plant scopes.
    if SAGE_CLOSED_LOOP_ENABLED and SAGE_VERIFICATION_EVENT_TRIGGER_ENABLED:
        print(" [Server Startup] Initializing Closed-Loop Learning Coordinator...")
        coordinator = get_verification_trigger_coordinator()
        raw_scopes = SAGE_CLOSED_LOOP_SUBSCRIPTION_SCOPES.strip()
        if not raw_scopes:
            print(
                " [Server Startup] Closed-loop event triggering is enabled, but no authorized subscription scopes are configured. "
                "Automatic event-triggered subscription remains inactive (fail-closed)."
            )
        else:
            for scope_entry in raw_scopes.split(","):
                parts = [p.strip() for p in scope_entry.split(":") if p.strip()]
                if len(parts) == 3:
                    t, w, p = parts
                    if all(v and v not in ("*", "global", "default", "unknown") for v in (t, w, p)):
                        print(f" [Server Startup] Registering authorized closed-loop subscription for scope {t}/{w}/{p}...")
                        coordinator.register_tenant_subscription(t, workspace_id=w, plant_id=p)
                    else:
                        print(
                            f" [Server Startup] WARNING: Ignoring invalid closed-loop scope '{scope_entry}': "
                            "wildcards and manufactured scopes are forbidden."
                        )
                else:
                    print(
                        f" [Server Startup] WARNING: Ignoring invalid subscription scope format '{scope_entry}': "
                        "expected 'tenant:workspace:plant'."
                    )
    else:
        print(" [Server Startup] Closed-loop event-triggered verification is disabled by configuration.")

    # Outcome learning reacts to completed verification events only when explicitly enabled.
    if SAGE_OUTCOME_EVALUATION_ENABLED:
        print(" [Server Startup] Registering Closed-Loop Outcome Learning Event Handler...")
        outcome_learning_event_handler.register_subscriptions()

    # Auth revocation workers handle periodic cleanup/maintenance against the persistent session store.
    print(" [Server Startup] Starting Auth Revocation background workers...")
    auth_session_service.start_background_workers()

    yield

    # Shutdown in reverse order: stop revocation workers, cancel optional simulator task, then drain event bus.
    print(" [Server Shutdown] Stopping Auth Revocation background workers...")
    auth_session_service.stop_background_workers()
    if sim_task is not None:
        print(" [Server Shutdown] Cancelling Factory Simulator background anomaly generator...")
        sim_task.cancel()
        try:
            await sim_task
        except asyncio.CancelledError:
            pass
    print(" [Server Shutdown] Stopping Internal Event Bus workers...")
    event_bus = get_event_bus()
    await event_bus.stop()


app = FastAPI(
    title="SageCommand V3 Industrial Operations AI OS",
    lifespan=lifespan
)

# Production Exception Handler (Prevents internal tracebacks/credentials in 500 error responses)
app.add_exception_handler(Exception, safe_production_exception_handler)

# Security Middleware Pipeline (outermost added last wraps inner handlers on every HTTP request)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(RequestSizeLimiterMiddleware)

# CORS Configuration Hardening
# Production must NOT use allow_origins=["*"] together with allow_credentials=True.
raw_origins = SAGE_ALLOWED_ORIGINS if isinstance(SAGE_ALLOWED_ORIGINS, list) else [SAGE_ALLOWED_ORIGINS]
filtered_origins = [o.strip() for o in raw_origins if o and o.strip() != "*"]

if IS_PRODUCTION:
    # Fail safely: require explicit production origins; never allow wildcard with credentials
    cors_origins = filtered_origins
    allow_creds = True if cors_origins else False
else:
    # Development: permit explicit dev origins (default to localhost:3000 / 127.0.0.1:3000)
    cors_origins = filtered_origins if filtered_origins else ["http://localhost:3000", "http://127.0.0.1:3000"]
    allow_creds = True

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=allow_creds,
    allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
    allow_headers=["*"],
)

# Include API Routers: core/auth/WS, execution & governance, domain intelligence, and closed-loop modules
app.include_router(api_router)
app.include_router(auth_router)
app.include_router(ws_router)
app.include_router(database_router)
app.include_router(action_router)
app.include_router(policy_router)
app.include_router(authorization_router)
app.include_router(audit_router)
app.include_router(transaction_router)
app.include_router(ontology_router)
app.include_router(knowledge_graph_router)
app.include_router(digital_twin_router)
app.include_router(data_quality_router)
app.include_router(anomaly_router)
app.include_router(event_router)
app.include_router(event_bus_router)
app.include_router(incident_router)
app.include_router(rca_router)
app.include_router(blast_radius_router)
app.include_router(predictive_maintenance_router)
app.include_router(demand_forecasting_router)
app.include_router(supplier_risk_router)
app.include_router(sla_customer_risk_router)
app.include_router(financial_impact_router)
app.include_router(sustainability_router)
app.include_router(sensor_fusion_router)
app.include_router(what_if_simulation_router)
app.include_router(optimization_router)
app.include_router(decision_engine_router)
app.include_router(evidence_explainability_router)
app.include_router(confidence_uncertainty_router)
app.include_router(sop_rag_router)
app.include_router(organizational_memory_router)
app.include_router(mission_router)
app.include_router(verification_router)
app.include_router(feedback_router)
app.include_router(autonomy_router)
app.include_router(outcome_learning_router)


@app.get("/health/live", tags=["Health"])
async def health_live():
    """Process liveness endpoint (independent of external dependencies)."""
    return {"status": "alive"}


@app.get("/health/ready", tags=["Health"])
async def health_ready():
    """Readiness probe verifying persistent auth revocation store reachability and schema."""
    # Fail closed with 503 if the revocation store is down or its migration version drifts from code.
    if not auth_session_service.ping():
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "auth_store": "unreachable"},
        )
    try:
        schema_ver = auth_session_service.get_schema_version()
    except Exception:
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "auth_store": "schema_check_failed"},
        )
    if schema_ver != LATEST_AUTH_SCHEMA_VERSION:
        return JSONResponse(
            status_code=503,
            content={
                "status": "not_ready",
                "auth_store": "schema_mismatch",
                "applied_version": schema_ver,
                "expected_version": LATEST_AUTH_SCHEMA_VERSION,
            },
        )
    return {"status": "ready", "auth_store": "ok", "schema_version": schema_ver}


# BOOT SEQUENCE
if __name__ == "__main__":
    print(" Firing up the SageCommand V3 server...")
    uvicorn.run(app, host="127.0.0.1", port=8000)
