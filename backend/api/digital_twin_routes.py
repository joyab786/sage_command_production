# backend/api/digital_twin_routes.py
"""
SageCommand V3 — Digital Twin REST API Routes (Prompt 13)
Exposes read/write endpoints for Digital Twin state, snapshots, scenarios,
state comparison, and consistency validation.

Cardinal Invariant:
These endpoints are a state representation and simulation-context API.
They NEVER execute physical actions, write to PLCs, or bypass the Execution Gateway.
"""

import logging
from fastapi import APIRouter, Depends, HTTPException

try:
    from core.auth import Identity, require_permission
    from services.digital_twin_service import DigitalTwinService, digital_twin_service
    from data.schemas.digital_twin_contract import (
        StateIngestRequest,
        SnapshotCreateRequest,
        ScenarioCreateRequest,
        StateCompareRequest,
        TwinEntityResponse,
        TwinHistoryResponse,
        SnapshotResponse,
        ScenarioResponse,
        CompareResponse,
        ValidationResponse,
    )
except ModuleNotFoundError:
    from backend.core.auth import Identity, require_permission
    from backend.services.digital_twin_service import DigitalTwinService, digital_twin_service
    from backend.data.schemas.digital_twin_contract import (
        StateIngestRequest,
        SnapshotCreateRequest,
        ScenarioCreateRequest,
        StateCompareRequest,
        TwinEntityResponse,
        TwinHistoryResponse,
        SnapshotResponse,
        ScenarioResponse,
        CompareResponse,
        ValidationResponse,
    )

logger = logging.getLogger("sagecommand.digital_twin.api")

router = APIRouter(prefix="/api/v3/digital-twin", tags=["Digital Twin"])


# =========================================================================
# TWIN ENTITY ENDPOINTS
# =========================================================================

@router.get("/entities/{entity_id}")
async def get_twin_entity(
    entity_id: str,
    identity: Identity = Depends(require_permission("digital_twin.read")),
):
    """Get current Digital Twin state for an entity."""
    # Pass server-verified tenant, workspace, and full identity so service enforces plant scope.
    try:
        twin = digital_twin_service.get_twin_entity(
            tenant_id=identity.tenant_id,
            entity_id=entity_id,
            workspace_id=identity.workspace_id,
            identity=identity,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    if not twin:
        raise HTTPException(status_code=404, detail=f"No twin state found for entity '{entity_id}'.")
    return TwinEntityResponse(data=twin)


@router.get("/entities/{entity_id}/history")
async def get_twin_history(
    entity_id: str,
    limit: int = 50,
    identity: Identity = Depends(require_permission("digital_twin.read")),
):
    """Get historical state versions for an entity."""
    try:
        history = digital_twin_service.get_state_history(
            tenant_id=identity.tenant_id,
            entity_id=entity_id,
            limit=min(limit, 200),
            workspace_id=identity.workspace_id,
            identity=identity,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    return TwinHistoryResponse(data=history, total_count=len(history))


@router.get("/entities/{entity_id}/context")
async def get_twin_context(
    entity_id: str,
    identity: Identity = Depends(require_permission("digital_twin.read")),
):
    """Get Knowledge Graph relationship context for a twin entity."""
    try:
        context = digital_twin_service.get_entity_context(
            tenant_id=identity.tenant_id,
            entity_id=entity_id,
            workspace_id=identity.workspace_id,
            identity=identity,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    return {"success": True, "data": context}


# =========================================================================
# STATE INGESTION
# =========================================================================

@router.post("/state/ingest")
async def ingest_state(
    body: StateIngestRequest,
    identity: Identity = Depends(require_permission("digital_twin.manage")),
):
    """Ingest observed/derived/simulated state into the Digital Twin."""
    try:
        success, message, twin = digital_twin_service.ingest_state(
            tenant_id=identity.tenant_id,
            entity_id=body.entity_id,
            properties=body.properties,
            classification=body.classification.value,
            source_type=body.source_type.value,
            source_id=body.source_id,
            observed_at=body.observed_at,
            effective_at=body.effective_at,
            confidence=body.confidence.value,
            metadata=body.metadata,
            workspace_id=identity.workspace_id,
            actor_id=identity.user_id,
            identity=identity,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not success:
        raise HTTPException(status_code=400, detail=message)
    return TwinEntityResponse(data=twin, message=message)


# =========================================================================
# SNAPSHOTS
# =========================================================================

@router.post("/snapshot")
async def create_snapshot(
    body: SnapshotCreateRequest,
    identity: Identity = Depends(require_permission("digital_twin.manage")),
):
    """Create an immutable point-in-time snapshot."""
    try:
        snapshot = digital_twin_service.create_snapshot(
            tenant_id=identity.tenant_id,
            workspace_id=identity.workspace_id,
            snapshot_timestamp=body.snapshot_timestamp,
            entity_ids=body.entity_ids,
            description=body.description,
            metadata=body.metadata,
            created_by=identity.user_id,
            identity=identity,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return SnapshotResponse(data=snapshot, message="Snapshot created.")


@router.get("/snapshot/{snapshot_id}")
async def get_snapshot(
    snapshot_id: str,
    identity: Identity = Depends(require_permission("digital_twin.read")),
):
    """Retrieve an existing snapshot."""
    try:
        snapshot = digital_twin_service.get_snapshot(
            tenant_id=identity.tenant_id,
            snapshot_id=snapshot_id,
            workspace_id=identity.workspace_id,
            identity=identity,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    if not snapshot:
        raise HTTPException(status_code=404, detail=f"Snapshot '{snapshot_id}' not found.")
    return SnapshotResponse(data=snapshot)


# =========================================================================
# SCENARIOS
# =========================================================================

@router.post("/scenarios")
async def create_scenario(
    body: ScenarioCreateRequest,
    identity: Identity = Depends(require_permission("digital_twin.scenario")),
):
    """Create a simulation scenario isolated from observed state."""
    try:
        success, message, scenario = digital_twin_service.create_scenario(
            tenant_id=identity.tenant_id,
            base_snapshot_id=body.base_snapshot_id,
            name=body.name,
            description=body.description,
            overrides=body.overrides,
            metadata=body.metadata,
            workspace_id=identity.workspace_id,
            created_by=identity.user_id,
            identity=identity,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not success:
        raise HTTPException(status_code=400, detail=message)
    return ScenarioResponse(data=scenario, message=message)


@router.get("/scenarios/{scenario_id}")
async def get_scenario(
    scenario_id: str,
    identity: Identity = Depends(require_permission("digital_twin.read")),
):
    """Retrieve a scenario with its overrides."""
    try:
        scenario = digital_twin_service.get_scenario(
            tenant_id=identity.tenant_id,
            scenario_id=scenario_id,
            workspace_id=identity.workspace_id,
            identity=identity,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    if not scenario:
        raise HTTPException(status_code=404, detail=f"Scenario '{scenario_id}' not found.")
    return ScenarioResponse(data=scenario)


# =========================================================================
# STATE COMPARISON
# =========================================================================

@router.post("/state/compare")
async def compare_states(
    body: StateCompareRequest,
    identity: Identity = Depends(require_permission("digital_twin.read")),
):
    """Compare two twin states deterministically."""
    try:
        success, message, diffs = digital_twin_service.compare_states(
            tenant_id=identity.tenant_id,
            source_type=body.source_type,
            source_id=body.source_id,
            target_type=body.target_type,
            target_id=body.target_id,
            workspace_id=identity.workspace_id,
            identity=identity,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    if not success:
        raise HTTPException(status_code=400, detail=message)
    return CompareResponse(diffs=diffs, total_changes=len(diffs))


# =========================================================================
# VALIDATION
# =========================================================================

@router.post("/validate")
async def validate_consistency(
    identity: Identity = Depends(require_permission("digital_twin.read")),
):
    """Run consistency validation on all twin entities in caller's authorized scope."""
    try:
        report = digital_twin_service.validate_consistency(
            tenant_id=identity.tenant_id,
            workspace_id=identity.workspace_id,
            identity=identity,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    return ValidationResponse(report=report)
