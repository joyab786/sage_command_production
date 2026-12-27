# backend/data/schemas/event_contract.py
"""
SageCommand V3 — Canonical Event Model
Prompt 16 Foundation layer for immutable event records, deterministic fingerprinting,
and standardized scoping.
"""
import uuid
import json
import hashlib
from enum import Enum
from typing import Dict, Any, Optional, Literal, List
from datetime import datetime
from pydantic import BaseModel, Field


class EventSeverity(str, Enum):
    INFO = "INFO"
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class EventLifecycle(str, Enum):
    RECORDED = "RECORDED"
    ACTIVE = "ACTIVE"
    RESOLVED = "RESOLVED"
    SUPERSEDED = "SUPERSEDED"
    INVALIDATED = "INVALIDATED"


class EventCategory(str, Enum):
    SYSTEM = "SYSTEM"
    TELEMETRY = "TELEMETRY"
    STATE_CHANGE = "STATE_CHANGE"
    ANOMALY = "ANOMALY"
    QUALITY = "QUALITY"
    MAINTENANCE = "MAINTENANCE"
    PRODUCTION = "PRODUCTION"
    INVENTORY = "INVENTORY"
    SECURITY = "SECURITY"
    OPERATOR = "OPERATOR"
    SIMULATION = "SIMULATION"
    KNOWLEDGE = "KNOWLEDGE"
    TWIN = "TWIN"


# Cross-subsystem links connecting a canonical event to ontology, twin, KG, and anomaly records.
class EventReferences(BaseModel):
    """Structured references to objects/entities related to an event."""
    ontology_id: Optional[str] = Field(None, description="Ontology entity canonical ID")
    twin_id: Optional[str] = Field(None, description="Digital Twin entity ID")
    kg_node_id: Optional[str] = Field(None, description="Knowledge Graph node ID")
    anomaly_id: Optional[str] = Field(None, description="Related Anomaly Detection ID")
    source_system: Optional[str] = Field(None, description="System emitting this event")
    source_record_id: Optional[str] = Field(None, description="ID in the source system")


class CanonicalEvent(BaseModel):
    """
    The Canonical Event Contract for SageCommand V3.
    Represents an immutable occurrence within the enterprise environment.
    """
    event_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    schema_version: str = Field(default="event.v1")
    event_fingerprint: str = Field(default="")

    # Scope boundaries (MANDATORY)
    tenant_id: str = Field(..., description="Authoritative tenant isolation boundary")
    workspace_id: str = Field(default="", description="Workspace isolation boundary")
    plant_id: str = Field(default="", description="Physical plant boundary")

    # Classification
    category: EventCategory = Field(...)
    event_type: str = Field(..., description="Specific event type, e.g. inventory.depleted")
    severity: EventSeverity = Field(default=EventSeverity.INFO)
    lifecycle: EventLifecycle = Field(default=EventLifecycle.RECORDED)

    # Temporal Semantics
    occurred_at: str = Field(..., description="ISO timestamp when the event actually happened")
    observed_at: str = Field(..., description="ISO timestamp when the event was observed by a system")
    recorded_at: str = Field(
        default_factory=lambda: datetime.utcnow().isoformat() + "Z", 
        description="ISO timestamp when the event was permanently recorded in SageCommand"
    )

    # Correlation / Causation
    correlation_id: Optional[str] = Field(None, description="Identifier linking related events")
    causation_id: Optional[str] = Field(None, description="Identifier of the event that directly caused this one")

    # Provenance
    provenance: str = Field(default="system", description="Origin of the event, e.g. operator, telemetry, discovery")

    # Object References
    references: EventReferences = Field(default_factory=EventReferences)

    # Payload
    payload: Dict[str, Any] = Field(default_factory=dict, description="Structured data payload")

    def compute_fingerprint(self) -> str:
        """
        Computes a deterministic SHA-256 fingerprint binding all security-relevant
        event scope and canonical content into an unambiguous canonical JSON structure.
        
        Binds:
        - schema_version: Contract schema version
        - tenant_id: Authoritative tenant isolation boundary
        - workspace_id: Workspace isolation boundary
        - plant_id: Physical plant boundary
        - category: High-level classification
        - event_type: Specific event type
        - occurred_at: ISO timestamp of physical reality occurrence
        - provenance: Origin source
        - payload: Canonicalized dictionary (sorted keys)

        Fields excluded:
        - event_id: Transient database/UUID identifier
        - event_fingerprint: The fingerprint itself (cannot be self-referential)
        - recorded_at: Server-side ingest timestamp
        - observed_at: Observation timestamp
        - severity: Operational alert rating
        - lifecycle: Mutable state machine status (RECORDED -> ACTIVE -> RESOLVED)
        - correlation_id, causation_id: Distributed tracing references
        - references: Object links
        """
        category_val = self.category.value if hasattr(self.category, "value") else str(self.category)
        canonical_dict = {
            "category": category_val,
            "event_type": str(self.event_type),
            "occurred_at": str(self.occurred_at),
            "payload": self.payload,
            "plant_id": str(self.plant_id or ""),
            "provenance": str(self.provenance or ""),
            "schema_version": str(self.schema_version),
            "tenant_id": str(self.tenant_id),
            "workspace_id": str(self.workspace_id or ""),
        }
        # Unambiguous canonical JSON: sort_keys=True ensures key-order independence,
        # separators=(',', ':') eliminates whitespace variance.
        canonical_bytes = json.dumps(canonical_dict, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(canonical_bytes).hexdigest()

    def compute_legacy_fingerprint(self) -> str:
        """
        Computes the pre-Prompt 37B legacy fingerprint for compatibility detection and migration checks.
        Legacy algorithm omitted workspace_id and plant_id and used naive pipe-delimited serialization.
        """
        payload_str = json.dumps(self.payload, sort_keys=True)
        category_val = self.category.value if hasattr(self.category, "value") else str(self.category)
        components = [
            self.schema_version,
            self.tenant_id,
            category_val,
            self.event_type,
            self.occurred_at,
            self.provenance,
            payload_str
        ]
        canonical_string = "|".join(str(c) for c in components)
        return hashlib.sha256(canonical_string.encode("utf-8")).hexdigest()

    def apply_fingerprint(self):
        """Sets the event_fingerprint field using compute_fingerprint."""
        self.event_fingerprint = self.compute_fingerprint()

