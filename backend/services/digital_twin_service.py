# backend/services/digital_twin_service.py
"""
SageCommand V3 — Digital Twin Domain Service (Prompt 13)
Orchestrates virtual operational state, typed property ingestion, state versioning,
temporal reconstruction, snapshot creation, scenario isolation, state comparison,
conflict handling, freshness evaluation, consistency validation, and graph integration.

Cardinal Invariant:
The Digital Twin is a deterministic virtual representation and simulation-context layer.
It NEVER performs physical actuation, operational mutations, or bypasses the execution pipeline.
It has ZERO imports of operational execution logic.
"""

import uuid
import json
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any, Tuple, Set

# Fallback import supports running from `backend/` or repository root.
try:
    from core.config import (
        SAGE_DT_FRESHNESS_STALE_SECONDS,
        SAGE_DT_FRESHNESS_EXPIRED_SECONDS,
        SAGE_DT_MAX_SNAPSHOT_ENTITIES,
        SAGE_DT_MAX_HISTORY_RECORDS,
        SAGE_KG_MAX_TRAVERSAL_DEPTH,
        SAGE_KG_MAX_TRAVERSAL_NODES,
    )
    from core.auth import Identity, get_authorized_plants, is_plant_authorized
    from data.schemas.ontology_contract import EntityType, EntitySource
    from data.schemas.knowledge_graph_contract import FreshnessState, FactSourceType
    from data.schemas.digital_twin_contract import (
        TwinStateClassification,
        TwinConfidence,
        TwinConflictState,
        TwinPropertyValueType,
        TwinEntity,
        TwinStateProperty,
        TwinStateVersion,
        TwinSnapshot,
        TwinScenario,
        TwinStateDiff,
        TwinValidationIssue,
        TwinValidationReport,
        TWIN_ELIGIBLE_ENTITY_TYPES,
    )
    from services.ontology_service import OntologyService, ontology_service
    from services.knowledge_graph_service import KnowledgeGraphService, knowledge_graph_service
    from services.digital_twin_repository import DigitalTwinRepository, digital_twin_repository
except ModuleNotFoundError:
    from backend.core.config import (
        SAGE_DT_FRESHNESS_STALE_SECONDS,
        SAGE_DT_FRESHNESS_EXPIRED_SECONDS,
        SAGE_DT_MAX_SNAPSHOT_ENTITIES,
        SAGE_DT_MAX_HISTORY_RECORDS,
        SAGE_KG_MAX_TRAVERSAL_DEPTH,
        SAGE_KG_MAX_TRAVERSAL_NODES,
    )
    from backend.core.auth import Identity, get_authorized_plants, is_plant_authorized
    from backend.data.schemas.ontology_contract import EntityType, EntitySource
    from backend.data.schemas.knowledge_graph_contract import FreshnessState, FactSourceType
    from backend.data.schemas.digital_twin_contract import (
        TwinStateClassification,
        TwinConfidence,
        TwinConflictState,
        TwinPropertyValueType,
        TwinEntity,
        TwinStateProperty,
        TwinStateVersion,
        TwinSnapshot,
        TwinScenario,
        TwinStateDiff,
        TwinValidationIssue,
        TwinValidationReport,
        TWIN_ELIGIBLE_ENTITY_TYPES,
    )
    from backend.services.ontology_service import OntologyService, ontology_service
    from backend.services.knowledge_graph_service import KnowledgeGraphService, knowledge_graph_service
    from backend.services.digital_twin_repository import DigitalTwinRepository, digital_twin_repository


logger = logging.getLogger("sagecommand.digital_twin")


class DigitalTwinService:
    """
    Core domain service for the Digital Twin Foundation.
    Manages virtual operational state lifecycle without any operational execution capability.
    """

    def __init__(
        self,
        repo: DigitalTwinRepository = digital_twin_repository,
        ontology_svc: OntologyService = ontology_service,
        kg_svc: KnowledgeGraphService = knowledge_graph_service,
    ):
        self.repo = repo
        self.ontology_svc = ontology_svc
        self.kg_svc = kg_svc

    # =========================================================================
    # HELPERS
    # =========================================================================

    def _build_internal_identity(
        self,
        tenant_id: str,
        workspace_id: str,
        assigned_plants: Optional[List[str]] = None,
    ) -> Identity:
        """Build an explicit, least-privilege internal service identity for ontology/KG reads.

        Never uses an implicit default tenant/workspace scope.
        """
        norm_tenant = (tenant_id or "").strip() if isinstance(tenant_id, str) else ""
        norm_ws = (workspace_id or "").strip() if isinstance(workspace_id, str) else ""
        if not norm_tenant or not norm_ws:
            raise ValueError("Explicit non-empty tenant_id and workspace_id are required for internal Digital Twin identity.")
        clean_plants = [p.strip() for p in (assigned_plants or []) if isinstance(p, str) and p.strip()]
        return Identity(
            user_id="system:digital_twin",
            tenant_id=norm_tenant,
            workspace_id=norm_ws,
            roles=["VIEWER"],
            permissions=[],
            assigned_plants=clean_plants,
            status="ACTIVE",
            authentication_method="internal_service",
            is_server_authoritative=True,
        )

    def _require_auth_scope(
        self,
        identity: Optional[Identity],
        tenant_id: str,
        workspace_id: str,
    ) -> Tuple[str, str, bool, List[str]]:
        """Validate active caller identity and exact tenant/workspace scope. Fail closed."""
        if identity is None:
            raise PermissionError("Authenticated identity with explicit tenant, workspace, and plant scope is required.")
        if (getattr(identity, "status", "") or "").strip().upper() != "ACTIVE":
            raise PermissionError("Identity is not active.")

        norm_tenant = (tenant_id or "").strip() if isinstance(tenant_id, str) else ""
        id_tenant = (getattr(identity, "tenant_id", "") or "").strip()
        if not norm_tenant or not id_tenant or norm_tenant != id_tenant:
            raise PermissionError("Tenant scope is missing or does not match authenticated identity.")

        norm_ws = (workspace_id or "").strip() if isinstance(workspace_id, str) else ""
        id_ws = (getattr(identity, "workspace_id", "") or "").strip()
        if not norm_ws or not id_ws or norm_ws != id_ws:
            raise PermissionError("Workspace scope is missing or does not match authenticated identity.")

        has_wildcard, allowed_plants = get_authorized_plants(identity)
        return norm_tenant, norm_ws, has_wildcard, allowed_plants

    @staticmethod
    def _entity_to_dict(entity: Any) -> Dict[str, Any]:
        if isinstance(entity, dict):
            return entity
        if hasattr(entity, "model_dump"):
            return entity.model_dump()
        return entity.dict()

    def _assert_plant_scope(self, identity: Identity, plant_id: Optional[str], entity_id: str) -> None:
        if not is_plant_authorized(identity, plant_id):
            raise PermissionError(
                f"Caller is not authorized for plant scope of entity '{entity_id}'."
            )

    def _resolve_server_entity_scope(
        self,
        tenant_id: str,
        workspace_id: str,
        entity_id: str,
    ) -> Tuple[Optional[str], Optional[str]]:
        """Resolve (workspace_id, plant_id) for an entity strictly on the server."""
        twin = self.repo.get_twin_state(tenant_id, entity_id, workspace_id=workspace_id)
        if twin:
            return twin.get("workspace_id"), twin.get("plant_id")
        internal_ident = self._build_internal_identity(tenant_id, workspace_id)
        entity = self.ontology_svc.get_entity(entity_id=entity_id, identity=internal_ident)
        if not entity:
            return None, None
        entity_dict = self._entity_to_dict(entity)
        return entity_dict.get("workspace_id"), entity_dict.get("plant_id")

    # =========================================================================
    # ENTITY VALIDATION
    # =========================================================================

    def validate_twin_eligibility(
        self,
        tenant_id: str,
        entity_id: str,
        workspace_id: str = "",
        identity: Optional[Identity] = None,
    ) -> Tuple[bool, Optional[str], Optional[Dict]]:
        """
        Validate that an entity exists in the ontology within caller's tenant/workspace,
        is twin-eligible, and is within caller's authorized plant scope.
        Returns (is_valid, error_message, entity_dict).
        """
        norm_tenant, norm_ws, has_wildcard, allowed_plants = self._require_auth_scope(
            identity, tenant_id, workspace_id
        )
        scoped_plants = ["*"] if has_wildcard else allowed_plants
        internal_ident = self._build_internal_identity(norm_tenant, norm_ws, assigned_plants=scoped_plants)
        entity = self.ontology_svc.get_entity(entity_id=entity_id, identity=internal_ident)
        if not entity:
            return False, f"Entity '{entity_id}' not found in ontology for tenant '{norm_tenant}'.", None

        entity_dict = self._entity_to_dict(entity)
        entity_ws = (entity_dict.get("workspace_id") or "").strip()
        if not entity_ws or entity_ws != norm_ws:
            raise PermissionError(
                f"Entity '{entity_id}' is not accessible in workspace '{norm_ws}'."
            )

        self._assert_plant_scope(identity, entity_dict.get("plant_id"), entity_id)

        try:
            entity_type = EntityType(entity_dict.get("entity_type", ""))
        except ValueError:
            return False, f"Unknown entity type '{entity_dict.get('entity_type')}'.", None

        if entity_type not in TWIN_ELIGIBLE_ENTITY_TYPES:
            return False, f"Entity type '{entity_type.value}' is not twin-eligible.", None

        return True, None, entity_dict

    # =========================================================================
    # STATE INGESTION
    # =========================================================================

    def ingest_state(
        self,
        tenant_id: str,
        entity_id: str,
        properties: List[Dict[str, Any]],
        classification: str = "OBSERVED",
        source_type: str = "TELEMETRY",
        source_id: str = "system",
        observed_at: Optional[str] = None,
        effective_at: Optional[str] = None,
        confidence: str = "UNKNOWN",
        metadata: Optional[Dict[str, Any]] = None,
        workspace_id: str = "",
        actor_id: str = "system",
        identity: Optional[Identity] = None,
    ) -> Tuple[bool, str, Optional[TwinEntity]]:
        """
        Ingest observed/derived/simulated state into the Digital Twin.
        Creates version history atomically. Never destroys previous state.
        Client-supplied plant_id is never trusted for authorization.
        """
        norm_tenant, norm_ws, _, _ = self._require_auth_scope(identity, tenant_id, workspace_id)

        now = datetime.now(timezone.utc).isoformat()
        if not observed_at:
            observed_at = now
        if not effective_at:
            effective_at = now

        # Validate entity eligibility, workspace ownership, and server-resolved plant scope
        is_valid, error, entity_dict = self.validate_twin_eligibility(
            norm_tenant, entity_id, workspace_id=norm_ws, identity=identity
        )
        if not is_valid:
            return False, error, None

        entity_type = entity_dict["entity_type"]
        plant_id = entity_dict.get("plant_id")

        # Lookup existing twin strictly within (tenant_id, workspace_id)
        existing = self.repo.get_twin_state(norm_tenant, entity_id, workspace_id=norm_ws)
        if existing:
            self._assert_plant_scope(identity, existing.get("plant_id"), entity_id)
            twin_id = existing["twin_id"]
            current_version = existing.get("state_version", 0)
        else:
            twin_id = f"twin_{uuid.uuid4().hex[:12]}"
            current_version = 0

        new_version = current_version + 1

        # Build property list
        prop_list = []
        for p in properties:
            prop_list.append({
                "property_name": p.get("property_name", p.get("name", "")),
                "value_type": p.get("value_type", "STRING"),
                "value": p.get("value"),
                "unit": p.get("unit"),
                "classification": classification,
                "confidence": confidence,
                "source_type": source_type,
                "source_id": source_id,
                "observed_at": observed_at,
                "effective_at": effective_at,
                "recorded_at": now,
                "metadata": p.get("metadata", {}),
            })

        # Check for conflicts: same entity, overlapping effective_at
        conflict_state = "NONE"
        if existing and existing.get("effective_at") == effective_at:
            # Potential conflict — deterministic resolution: latest recorded_at wins
            if existing.get("recorded_at", "") >= now:
                conflict_state = "CONFLICT"
            else:
                conflict_state = "RESOLVED"

        # Calculate freshness
        freshness = self._calculate_freshness(observed_at)

        version_record = {
            "version_id": f"ver_{uuid.uuid4().hex[:12]}",
            "state_version": new_version,
            "properties_json": json.dumps(prop_list),
            "effective_at": effective_at,
            "recorded_at": now,
            "classification": classification,
            "conflict_state": conflict_state,
        }

        # Validate enums and build response models BEFORE persisting so invalid
        # values (e.g. unsupported value_type) fail closed with zero partial DB writes.
        try:
            twin_props = [TwinStateProperty(
                property_name=p["property_name"],
                value_type=TwinPropertyValueType(p.get("value_type", "STRING")),
                value=p["value"],
                unit=p.get("unit"),
                classification=TwinStateClassification(classification),
                confidence=TwinConfidence(confidence),
                source_type=FactSourceType(source_type),
                source_id=source_id,
                observed_at=observed_at,
                effective_at=effective_at,
                recorded_at=now,
                metadata=p.get("metadata", {}),
            ) for p in prop_list]

            twin = TwinEntity(
                twin_id=twin_id,
                entity_id=entity_id,
                tenant_id=norm_tenant,
                workspace_id=norm_ws,
                plant_id=plant_id,
                entity_type=EntityType(entity_type),
                properties=twin_props,
                state_version=new_version,
                observed_at=observed_at,
                effective_at=effective_at,
                recorded_at=now,
                freshness=FreshnessState(freshness),
                conflict_state=TwinConflictState(conflict_state),
                metadata=metadata or {},
            )
        except Exception as validation_err:
            return False, str(validation_err), None

        # Persist current state + version history atomically (only after full validation)
        self.repo.upsert_twin_state(
            twin_id=twin_id,
            entity_id=entity_id,
            tenant_id=norm_tenant,
            workspace_id=norm_ws,
            plant_id=plant_id,
            entity_type=entity_type,
            state_version=new_version,
            observed_at=observed_at,
            effective_at=effective_at,
            recorded_at=now,
            freshness=freshness,
            conflict_state=conflict_state,
            metadata=metadata or {},
            properties=prop_list,
            version_record=version_record,
        )

        logger.info(f"Twin state ingested: entity={entity_id} version={new_version} classification={classification}")
        return True, f"State ingested (v{new_version}).", twin

    # =========================================================================
    # STATE RETRIEVAL
    # =========================================================================

    def get_twin_entity(
        self,
        tenant_id: str,
        entity_id: str,
        workspace_id: str = "",
        identity: Optional[Identity] = None,
    ) -> Optional[TwinEntity]:
        """Get current twin state for an entity within authorized tenant/workspace/plant scope."""
        norm_tenant, norm_ws, _, _ = self._require_auth_scope(identity, tenant_id, workspace_id)
        data = self.repo.get_twin_state(norm_tenant, entity_id, workspace_id=norm_ws)
        if not data:
            return None
        self._assert_plant_scope(identity, data.get("plant_id"), entity_id)
        return self._build_twin_entity(data)

    def get_state_history(
        self,
        tenant_id: str,
        entity_id: str,
        limit: int = 200,
        workspace_id: str = "",
        identity: Optional[Identity] = None,
    ) -> List[TwinStateVersion]:
        """Get historical state versions for an entity within authorized tenant/workspace/plant scope."""
        norm_tenant, norm_ws, _, _ = self._require_auth_scope(identity, tenant_id, workspace_id)
        twin = self.repo.get_twin_state(norm_tenant, entity_id, workspace_id=norm_ws)
        if not twin:
            return []
        self._assert_plant_scope(identity, twin.get("plant_id"), entity_id)
        limit = min(limit, SAGE_DT_MAX_HISTORY_RECORDS)
        versions = self.repo.get_state_history(norm_tenant, entity_id, limit=limit, workspace_id=norm_ws)
        results = []
        for v in versions:
            results.append(TwinStateVersion(
                version_id=v["version_id"],
                twin_id=v["twin_id"],
                entity_id=v["entity_id"],
                tenant_id=v["tenant_id"],
                state_version=v["state_version"],
                properties=[TwinStateProperty(**p) if isinstance(p, dict) else p for p in v.get("properties", [])],
                effective_at=v["effective_at"],
                recorded_at=v["recorded_at"],
                classification=TwinStateClassification(v.get("classification", "OBSERVED")),
                conflict_state=TwinConflictState(v.get("conflict_state", "NONE")),
            ))
        return results

    def get_state_at_time(
        self,
        tenant_id: str,
        entity_id: str,
        timestamp: str,
        workspace_id: str = "",
        identity: Optional[Identity] = None,
    ) -> Optional[TwinStateVersion]:
        """Reconstruct state at a specific point in time within authorized scope."""
        norm_tenant, norm_ws, _, _ = self._require_auth_scope(identity, tenant_id, workspace_id)
        twin = self.repo.get_twin_state(norm_tenant, entity_id, workspace_id=norm_ws)
        if not twin:
            return None
        self._assert_plant_scope(identity, twin.get("plant_id"), entity_id)
        data = self.repo.get_state_at_time(norm_tenant, entity_id, timestamp, workspace_id=norm_ws)
        if not data:
            return None
        return TwinStateVersion(
            version_id=data["version_id"],
            twin_id=data["twin_id"],
            entity_id=data["entity_id"],
            tenant_id=data["tenant_id"],
            state_version=data["state_version"],
            properties=[TwinStateProperty(**p) if isinstance(p, dict) else p for p in data.get("properties", [])],
            effective_at=data["effective_at"],
            recorded_at=data["recorded_at"],
            classification=TwinStateClassification(data.get("classification", "OBSERVED")),
            conflict_state=TwinConflictState(data.get("conflict_state", "NONE")),
        )

    # =========================================================================
    # GRAPH CONTEXT INTEGRATION (READ-ONLY)
    # =========================================================================

    def get_entity_context(
        self,
        tenant_id: str,
        entity_id: str,
        workspace_id: str = "",
        identity: Optional[Identity] = None,
    ) -> Dict[str, Any]:
        """
        Get relationship context from the Knowledge Graph for a twin entity.
        Uses bounded traversal and strictly enforces workspace and plant scope
        on both the target entity and returned neighbors. Read-only.
        """
        norm_tenant, norm_ws, has_wildcard, allowed_plants = self._require_auth_scope(
            identity, tenant_id, workspace_id
        )
        scoped_plants = ["*"] if has_wildcard else allowed_plants
        internal_ident = self._build_internal_identity(norm_tenant, norm_ws, assigned_plants=scoped_plants)

        root_ent = self.ontology_svc.get_entity(entity_id=entity_id, identity=internal_ident)
        if not root_ent:
            raise PermissionError(f"Entity '{entity_id}' is not accessible in current scope.")
        root_dict = self._entity_to_dict(root_ent)
        root_ws = (root_dict.get("workspace_id") or "").strip()
        if not root_ws or root_ws != norm_ws:
            raise PermissionError(f"Entity '{entity_id}' is not accessible in workspace '{norm_ws}'.")
        self._assert_plant_scope(identity, root_dict.get("plant_id"), entity_id)

        try:
            raw_neighbors = self.kg_svc.get_neighbors(
                entity_id=entity_id,
                identity=internal_ident,
            )
            filtered_neighbors = []
            for nb in (raw_neighbors if isinstance(raw_neighbors, list) else []):
                nb_id = nb.get("entity_id") if isinstance(nb, dict) else getattr(nb, "entity_id", None)
                if not nb_id:
                    continue
                nb_ent = self.ontology_svc.get_entity(entity_id=nb_id, identity=internal_ident)
                if not nb_ent:
                    continue
                nb_dict = self._entity_to_dict(nb_ent)
                if (nb_dict.get("workspace_id") or "").strip() != norm_ws:
                    continue
                if not is_plant_authorized(identity, nb_dict.get("plant_id")):
                    continue
                filtered_neighbors.append(nb)

            return {
                "entity_id": entity_id,
                "neighbors": filtered_neighbors,
                "source": "knowledge_graph",
                "bounded": True,
            }
        except Exception as e:
            logger.warning(f"Failed to get graph context for {entity_id}: {e}")
            return {
                "entity_id": entity_id,
                "neighbors": [],
                "source": "knowledge_graph",
                "bounded": True,
                "error": "Knowledge graph context retrieval failed.",
            }

    # =========================================================================
    # SNAPSHOTS
    # =========================================================================

    def create_snapshot(
        self,
        tenant_id: str,
        workspace_id: str = "",
        snapshot_timestamp: Optional[str] = None,
        entity_ids: Optional[List[str]] = None,
        description: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        created_by: str = "system",
        identity: Optional[Identity] = None,
    ) -> TwinSnapshot:
        """
        Create an immutable point-in-time snapshot scoped to tenant, workspace, and
        authorized plant scope.
        Consistency rule: for each entity, uses latest state WHERE effective_at <= snapshot_timestamp.
        """
        norm_tenant, norm_ws, has_wildcard, allowed_plants = self._require_auth_scope(
            identity, tenant_id, workspace_id
        )
        if not has_wildcard and not allowed_plants:
            raise PermissionError("Explicit authorized plant scope is required to create a snapshot.")

        now = datetime.now(timezone.utc).isoformat()
        if not snapshot_timestamp:
            snapshot_timestamp = now

        snapshot_id = f"snap_{uuid.uuid4().hex[:12]}"

        # Determine which entities to include (explicit [] stays empty; None is aggregate)
        if entity_ids is not None:
            target_ids = entity_ids[:SAGE_DT_MAX_SNAPSHOT_ENTITIES]
            for eid in target_ids:
                twin = self.repo.get_twin_state(norm_tenant, eid, workspace_id=norm_ws)
                if not twin:
                    raise PermissionError(
                        f"Entity '{eid}' is not accessible in tenant/workspace scope."
                    )
                self._assert_plant_scope(identity, twin.get("plant_id"), eid)
        else:
            target_ids = self.repo.get_all_entity_ids(
                norm_tenant,
                workspace_id=norm_ws,
                allowed_plants=allowed_plants,
                include_all_plants=has_wildcard,
            )[:SAGE_DT_MAX_SNAPSHOT_ENTITIES]

        entries = []
        entry_plants: Set[str] = set()
        for eid in target_ids:
            twin = self.repo.get_twin_state(norm_tenant, eid, workspace_id=norm_ws)
            if not twin:
                continue
            self._assert_plant_scope(identity, twin.get("plant_id"), eid)
            if twin.get("plant_id"):
                entry_plants.add(str(twin["plant_id"]).strip())
            # Use temporal query: latest version WHERE effective_at <= snapshot_timestamp
            version_data = self.repo.get_state_at_time(
                norm_tenant, eid, snapshot_timestamp, workspace_id=norm_ws
            )
            if version_data:
                props = version_data.get("properties", [])
                entries.append({
                    "entity_id": eid,
                    "entity_type": self._get_entity_type_for_twin(norm_tenant, norm_ws, eid),
                    "state_version": version_data.get("state_version"),
                    "properties": props,
                    "observed_at": version_data.get("recorded_at"),
                    "effective_at": version_data.get("effective_at"),
                    "freshness": self._calculate_freshness(version_data.get("recorded_at", now)),
                    "conflict_state": version_data.get("conflict_state", "NONE"),
                })

        # Bind snapshot plant_id deterministically when single-plant scoped
        snapshot_plant_id: Optional[str] = None
        if len(entry_plants) == 1:
            snapshot_plant_id = next(iter(entry_plants))
        elif not entry_plants and not has_wildcard and len(allowed_plants) == 1:
            snapshot_plant_id = allowed_plants[0]

        self.repo.create_snapshot(
            snapshot_id=snapshot_id,
            tenant_id=norm_tenant,
            workspace_id=norm_ws,
            plant_id=snapshot_plant_id,
            snapshot_timestamp=snapshot_timestamp,
            entity_count=len(entries),
            created_at=now,
            created_by=created_by,
            description=description,
            metadata=metadata or {},
            entries=entries,
        )

        # Build response model
        snap_entities = []
        for entry in entries:
            snap_entities.append(TwinEntity(
                twin_id=f"snap_entry_{entry['entity_id']}",
                entity_id=entry["entity_id"],
                tenant_id=norm_tenant,
                workspace_id=norm_ws,
                entity_type=EntityType(entry["entity_type"]) if entry.get("entity_type") else EntityType.MACHINE,
                properties=[TwinStateProperty(**p) if isinstance(p, dict) else p for p in entry.get("properties", [])],
                state_version=entry.get("state_version", 1),
                observed_at=entry.get("observed_at", now),
                effective_at=entry.get("effective_at", now),
                freshness=FreshnessState(entry.get("freshness", "UNKNOWN")),
                conflict_state=TwinConflictState(entry.get("conflict_state", "NONE")),
            ))

        return TwinSnapshot(
            snapshot_id=snapshot_id,
            tenant_id=norm_tenant,
            workspace_id=norm_ws,
            plant_id=snapshot_plant_id,
            snapshot_timestamp=snapshot_timestamp,
            entities=snap_entities,
            entity_count=len(entries),
            created_at=now,
            created_by=created_by,
            description=description,
            metadata=metadata or {},
        )

    def get_snapshot(
        self,
        tenant_id: str,
        snapshot_id: str,
        workspace_id: str = "",
        identity: Optional[Identity] = None,
    ) -> Optional[TwinSnapshot]:
        """Retrieve an existing snapshot within authorized tenant/workspace/plant scope."""
        norm_tenant, norm_ws, has_wildcard, allowed_plants = self._require_auth_scope(
            identity, tenant_id, workspace_id
        )
        data = self.repo.get_snapshot(norm_tenant, snapshot_id, workspace_id=norm_ws)
        if not data:
            return None

        if data.get("plant_id"):
            self._assert_plant_scope(identity, data["plant_id"], snapshot_id)
        elif not data.get("entries") and not has_wildcard and not allowed_plants:
            raise PermissionError("Explicit authorized plant scope is required to access snapshots.")

        entities = []
        for entry in data.get("entries", []):
            entry_eid = entry.get("entity_id", "")
            entry_ws, entry_plant = self._resolve_server_entity_scope(norm_tenant, norm_ws, entry_eid)
            if entry_ws != norm_ws:
                raise PermissionError(
                    f"Snapshot entry entity '{entry_eid}' is not accessible in workspace '{norm_ws}'."
                )
            self._assert_plant_scope(identity, entry_plant, entry_eid)

            entities.append(TwinEntity(
                twin_id=f"snap_entry_{entry_eid}",
                entity_id=entry_eid,
                tenant_id=norm_tenant,
                workspace_id=norm_ws,
                plant_id=entry_plant,
                entity_type=EntityType(entry["entity_type"]) if entry.get("entity_type") else EntityType.MACHINE,
                properties=[TwinStateProperty(**p) if isinstance(p, dict) else p for p in entry.get("properties", [])],
                state_version=entry.get("state_version", 1),
                observed_at=entry.get("observed_at", data.get("created_at", "")),
                effective_at=entry.get("effective_at", data.get("snapshot_timestamp", "")),
                freshness=FreshnessState(entry.get("freshness", "UNKNOWN")),
                conflict_state=TwinConflictState(entry.get("conflict_state", "NONE")),
            ))

        return TwinSnapshot(
            snapshot_id=data["snapshot_id"],
            tenant_id=norm_tenant,
            workspace_id=data["workspace_id"],
            plant_id=data.get("plant_id"),
            snapshot_timestamp=data["snapshot_timestamp"],
            entities=entities,
            entity_count=data.get("entity_count", len(entities)),
            created_at=data.get("created_at", ""),
            created_by=data.get("created_by", "system"),
            description=data.get("description"),
            metadata=data.get("metadata", {}),
        )

    # =========================================================================
    # SCENARIOS
    # =========================================================================

    def create_scenario(
        self,
        tenant_id: str,
        base_snapshot_id: str,
        name: str,
        description: Optional[str] = None,
        overrides: Optional[List[Dict[str, Any]]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        workspace_id: str = "",
        created_by: str = "system",
        identity: Optional[Identity] = None,
    ) -> Tuple[bool, str, Optional[TwinScenario]]:
        """
        Create a simulation scenario isolated from observed state.
        Scenario references cannot cross workspace or plant boundaries.
        """
        norm_tenant, norm_ws, _, _ = self._require_auth_scope(identity, tenant_id, workspace_id)

        # Validate base snapshot exists in caller's workspace and plant scope
        snapshot = self.get_snapshot(
            norm_tenant, base_snapshot_id, workspace_id=norm_ws, identity=identity
        )
        if not snapshot:
            return False, f"Base snapshot '{base_snapshot_id}' not found.", None

        # Authorize every overridden entity server-side
        for ovr in (overrides or []):
            ovr_eid = (ovr.get("entity_id") or "").strip()
            if not ovr_eid:
                return False, "Override entity_id is required.", None
            ovr_ws, ovr_plant = self._resolve_server_entity_scope(norm_tenant, norm_ws, ovr_eid)
            if ovr_ws != norm_ws:
                raise PermissionError(
                    f"Override entity '{ovr_eid}' is not accessible in workspace '{norm_ws}'."
                )
            self._assert_plant_scope(identity, ovr_plant, ovr_eid)

        now = datetime.now(timezone.utc).isoformat()
        scenario_id = f"scen_{uuid.uuid4().hex[:12]}"

        self.repo.create_scenario(
            scenario_id=scenario_id,
            tenant_id=norm_tenant,
            workspace_id=norm_ws,
            base_snapshot_id=base_snapshot_id,
            name=name,
            description=description,
            created_at=now,
            created_by=created_by,
            metadata=metadata or {},
            overrides=overrides or [],
        )

        scenario = TwinScenario(
            scenario_id=scenario_id,
            tenant_id=norm_tenant,
            workspace_id=norm_ws,
            base_snapshot_id=base_snapshot_id,
            name=name,
            description=description,
            overrides=overrides or [],
            created_at=now,
            created_by=created_by,
            metadata=metadata or {},
        )

        return True, "Scenario created.", scenario

    def get_scenario(
        self,
        tenant_id: str,
        scenario_id: str,
        workspace_id: str = "",
        identity: Optional[Identity] = None,
    ) -> Optional[TwinScenario]:
        """Retrieve a scenario with its overrides within authorized tenant/workspace/plant scope."""
        norm_tenant, norm_ws, _, _ = self._require_auth_scope(identity, tenant_id, workspace_id)
        data = self.repo.get_scenario(norm_tenant, scenario_id, workspace_id=norm_ws)
        if not data:
            return None

        # Verify base snapshot and override targets remain authorized
        base_snap = self.get_snapshot(
            norm_tenant, data["base_snapshot_id"], workspace_id=norm_ws, identity=identity
        )
        if not base_snap:
            raise PermissionError(
                f"Base snapshot for scenario '{scenario_id}' is not accessible."
            )
        for ovr in data.get("overrides", []):
            ovr_eid = (ovr.get("entity_id") or "").strip()
            ovr_ws, ovr_plant = self._resolve_server_entity_scope(norm_tenant, norm_ws, ovr_eid)
            if ovr_ws != norm_ws:
                raise PermissionError(
                    f"Scenario override entity '{ovr_eid}' is not accessible in workspace '{norm_ws}'."
                )
            self._assert_plant_scope(identity, ovr_plant, ovr_eid)

        return TwinScenario(
            scenario_id=data["scenario_id"],
            tenant_id=norm_tenant,
            workspace_id=data["workspace_id"],
            base_snapshot_id=data["base_snapshot_id"],
            name=data["name"],
            description=data.get("description"),
            overrides=data.get("overrides", []),
            created_at=data.get("created_at", ""),
            created_by=data.get("created_by", "system"),
            metadata=data.get("metadata", {}),
        )

    # =========================================================================
    # STATE COMPARISON
    # =========================================================================

    def compare_states(
        self,
        tenant_id: str,
        source_type: str,
        source_id: str,
        target_type: str,
        target_id: str,
        workspace_id: str = "",
        identity: Optional[Identity] = None,
    ) -> Tuple[bool, str, List[TwinStateDiff]]:
        """
        Deterministic state comparison. No LLM involved.
        Supports: snapshot vs snapshot, entity vs entity, scenario vs scenario.
        """
        norm_tenant, norm_ws, _, _ = self._require_auth_scope(identity, tenant_id, workspace_id)
        source_props = self._resolve_state_properties(
            norm_tenant, norm_ws, source_type, source_id, identity=identity
        )
        target_props = self._resolve_state_properties(
            norm_tenant, norm_ws, target_type, target_id, identity=identity
        )

        if source_props is None:
            return False, f"Source '{source_type}:{source_id}' not found.", []
        if target_props is None:
            return False, f"Target '{target_type}:{target_id}' not found.", []

        diffs = []
        all_keys = set()
        for entity_id, props in source_props.items():
            for prop_name in props:
                all_keys.add((entity_id, prop_name))
        for entity_id, props in target_props.items():
            for prop_name in props:
                all_keys.add((entity_id, prop_name))

        for entity_id, prop_name in sorted(all_keys):
            old = source_props.get(entity_id, {}).get(prop_name)
            new = target_props.get(entity_id, {}).get(prop_name)

            old_val = old.get("value") if old else None
            new_val = new.get("value") if new else None

            if old_val != new_val:
                diffs.append(TwinStateDiff(
                    entity_id=entity_id,
                    property_name=prop_name,
                    old_value=old_val,
                    new_value=new_val,
                    old_classification=old.get("classification") if old else None,
                    new_classification=new.get("classification") if new else None,
                    old_source=old.get("source_id") if old else None,
                    new_source=new.get("source_id") if new else None,
                    old_timestamp=old.get("effective_at") if old else None,
                    new_timestamp=new.get("effective_at") if new else None,
                ))

        return True, f"Comparison complete: {len(diffs)} differences.", diffs

    # =========================================================================
    # CONSISTENCY VALIDATION
    # =========================================================================

    def validate_consistency(
        self,
        tenant_id: str,
        workspace_id: str = "",
        identity: Optional[Identity] = None,
    ) -> TwinValidationReport:
        """
        Run consistency checks on twin entities strictly within caller's tenant,
        workspace, and authorized plant scope. Fails closed when plant scope is missing.
        """
        norm_tenant, norm_ws, has_wildcard, allowed_plants = self._require_auth_scope(
            identity, tenant_id, workspace_id
        )
        if not has_wildcard and not allowed_plants:
            raise PermissionError("Explicit authorized plant scope is required for consistency validation.")

        issues: List[TwinValidationIssue] = []
        twins, _ = self.repo.list_twin_states(
            norm_tenant,
            limit=1000,
            workspace_id=norm_ws,
            allowed_plants=allowed_plants,
            include_all_plants=has_wildcard,
        )

        scoped_plants = ["*"] if has_wildcard else allowed_plants
        internal_ident = self._build_internal_identity(norm_tenant, norm_ws, assigned_plants=scoped_plants)

        for twin in twins:
            entity_id = twin["entity_id"]

            # Check ontology entity exists
            entity = self.ontology_svc.get_entity(entity_id=entity_id, identity=internal_ident)
            if not entity:
                issues.append(TwinValidationIssue(
                    severity="ERROR",
                    issue_type="ORPHAN_TWIN",
                    entity_id=entity_id,
                    twin_id=twin.get("twin_id"),
                    message=f"Twin entity '{entity_id}' has no corresponding ontology entity.",
                ))
                continue

            entity_dict = self._entity_to_dict(entity)
            if (entity_dict.get("workspace_id") or "").strip() != norm_ws:
                issues.append(TwinValidationIssue(
                    severity="ERROR",
                    issue_type="WORKSPACE_MISMATCH",
                    entity_id=entity_id,
                    twin_id=twin.get("twin_id"),
                    message=f"Twin entity '{entity_id}' does not match ontology workspace.",
                ))
                continue

            # Check entity type is twin-eligible
            try:
                etype = EntityType(entity_dict.get("entity_type", ""))
                if etype not in TWIN_ELIGIBLE_ENTITY_TYPES:
                    issues.append(TwinValidationIssue(
                        severity="ERROR",
                        issue_type="INVALID_ENTITY_TYPE",
                        entity_id=entity_id,
                        twin_id=twin.get("twin_id"),
                        message=f"Entity type '{etype.value}' is not twin-eligible.",
                    ))
            except ValueError:
                issues.append(TwinValidationIssue(
                    severity="ERROR",
                    issue_type="UNKNOWN_ENTITY_TYPE",
                    entity_id=entity_id,
                    twin_id=twin.get("twin_id"),
                    message=f"Unknown entity type '{entity_dict.get('entity_type')}'.",
                ))

            # Check freshness
            freshness = twin.get("freshness", "UNKNOWN")
            if freshness == "EXPIRED":
                issues.append(TwinValidationIssue(
                    severity="WARNING",
                    issue_type="EXPIRED_STATE",
                    entity_id=entity_id,
                    twin_id=twin.get("twin_id"),
                    message=f"Twin state for '{entity_id}' has expired freshness.",
                ))

            # Check conflict state
            if twin.get("conflict_state") == "CONFLICT":
                issues.append(TwinValidationIssue(
                    severity="WARNING",
                    issue_type="UNRESOLVED_CONFLICT",
                    entity_id=entity_id,
                    twin_id=twin.get("twin_id"),
                    message=f"Twin state for '{entity_id}' has unresolved conflict.",
                ))

        error_count = sum(1 for i in issues if i.severity == "ERROR")
        warning_count = sum(1 for i in issues if i.severity == "WARNING")

        return TwinValidationReport(
            tenant_id=norm_tenant,
            is_valid=(error_count == 0),
            error_count=error_count,
            warning_count=warning_count,
            issues=issues,
        )

    # =========================================================================
    # HELPERS
    # =========================================================================

    def _calculate_freshness(self, observed_at: str) -> str:
        """Calculate freshness state based on observation timestamp."""
        try:
            obs_time = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
            now = datetime.now(timezone.utc)
            age_seconds = (now - obs_time).total_seconds()

            if age_seconds < 0:
                return FreshnessState.FRESH.value
            if age_seconds <= SAGE_DT_FRESHNESS_STALE_SECONDS:
                return FreshnessState.FRESH.value
            if age_seconds <= SAGE_DT_FRESHNESS_EXPIRED_SECONDS:
                return FreshnessState.STALE.value
            return FreshnessState.EXPIRED.value
        except (ValueError, TypeError):
            return FreshnessState.UNKNOWN.value

    def _build_twin_entity(self, data: Dict[str, Any]) -> TwinEntity:
        """Build a TwinEntity model from repository data."""
        ws_id = (data.get("workspace_id") or "").strip()
        if not ws_id:
            raise ValueError("Twin record is missing required workspace_id.")
        props = []
        for p in data.get("properties", []):
            props.append(TwinStateProperty(
                property_name=p.get("property_name", ""),
                value_type=TwinPropertyValueType(p.get("value_type", "STRING")),
                value=p.get("value"),
                unit=p.get("unit"),
                classification=TwinStateClassification(p.get("classification", "OBSERVED")),
                confidence=TwinConfidence(p.get("confidence", "UNKNOWN")),
                source_type=FactSourceType(p.get("source_type", "SYSTEM")),
                source_id=p.get("source_id", "system"),
                observed_at=p.get("observed_at", data.get("observed_at", "")),
                effective_at=p.get("effective_at", data.get("effective_at", "")),
                recorded_at=p.get("recorded_at", data.get("recorded_at", "")),
                metadata=p.get("metadata", {}),
            ))

        # Recalculate freshness
        freshness = self._calculate_freshness(data.get("observed_at", ""))

        return TwinEntity(
            twin_id=data["twin_id"],
            entity_id=data["entity_id"],
            tenant_id=data["tenant_id"],
            workspace_id=ws_id,
            plant_id=data.get("plant_id"),
            entity_type=EntityType(data.get("entity_type", "MACHINE")),
            properties=props,
            state_version=data.get("state_version", 1),
            observed_at=data.get("observed_at", ""),
            effective_at=data.get("effective_at", ""),
            recorded_at=data.get("recorded_at", ""),
            freshness=FreshnessState(freshness),
            conflict_state=TwinConflictState(data.get("conflict_state", "NONE")),
            metadata=data.get("metadata", {}),
        )

    def _get_entity_type_for_twin(self, tenant_id: str, workspace_id: str, entity_id: str) -> str:
        """Look up entity type from current twin state or ontology within explicit scope."""
        twin = self.repo.get_twin_state(tenant_id, entity_id, workspace_id=workspace_id)
        if twin:
            return twin.get("entity_type", "MACHINE")
        entity = self.ontology_svc.get_entity(
            entity_id=entity_id,
            identity=self._build_internal_identity(tenant_id, workspace_id),
        )
        if entity:
            entity_dict = self._entity_to_dict(entity)
            return entity_dict.get("entity_type", "MACHINE")
        return "MACHINE"

    def _resolve_state_properties(
        self,
        tenant_id: str,
        workspace_id: str,
        state_type: str,
        state_id: str,
        identity: Identity,
    ) -> Optional[Dict[str, Dict[str, Dict[str, Any]]]]:
        """
        Resolve state properties for comparison within authorized scope.
        Returns: {entity_id: {property_name: {value, classification, source_id, effective_at}}}
        """
        if state_type == "snapshot":
            snapshot = self.get_snapshot(tenant_id, state_id, workspace_id=workspace_id, identity=identity)
            if not snapshot:
                return None
            result: Dict[str, Dict[str, Dict[str, Any]]] = {}
            for entity in snapshot.entities:
                props = {}
                for p in entity.properties:
                    props[p.property_name] = {
                        "value": p.value,
                        "classification": p.classification.value if hasattr(p.classification, 'value') else str(p.classification),
                        "source_id": p.source_id,
                        "effective_at": p.effective_at,
                    }
                result[entity.entity_id] = props
            return result

        elif state_type == "entity":
            twin = self.get_twin_entity(tenant_id, state_id, workspace_id=workspace_id, identity=identity)
            if not twin:
                return None
            props = {}
            for p in twin.properties:
                props[p.property_name] = {
                    "value": p.value,
                    "classification": p.classification.value if hasattr(p.classification, 'value') else str(p.classification),
                    "source_id": p.source_id,
                    "effective_at": p.effective_at,
                }
            return {state_id: props}

        elif state_type == "scenario":
            scenario = self.get_scenario(tenant_id, state_id, workspace_id=workspace_id, identity=identity)
            if not scenario:
                return None
            # Start from base snapshot and apply overrides
            base_props = self._resolve_state_properties(
                tenant_id, workspace_id, "snapshot", scenario.base_snapshot_id, identity=identity
            )
            if base_props is None:
                return None
            for ovr in scenario.overrides:
                eid = ovr.get("entity_id", "")
                pname = ovr.get("property_name", "")
                if eid not in base_props:
                    base_props[eid] = {}
                base_props[eid][pname] = {
                    "value": ovr.get("value"),
                    "classification": "SIMULATED",
                    "source_id": f"scenario:{scenario.scenario_id}",
                    "effective_at": scenario.created_at,
                }
            return base_props

        return None


# Module-level singleton
digital_twin_service = DigitalTwinService()
