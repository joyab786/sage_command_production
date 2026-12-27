// Base URL for the FastAPI backend; defaults to local dev server when env var is unset.
const API_BASE = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";

// Reads a non-HttpOnly browser cookie (used for double-submit CSRF token extraction).
function getCookieValue(name: string): string | null {
  if (typeof document === "undefined") return null;
  const escaped = name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const match = document.cookie.match(new RegExp("(?:^|; )" + escaped + "=([^;]*)"));
  return match ? decodeURIComponent(match[1]) : null;
}

export function getCsrfToken(): string | null {
  return getCookieValue("sage_csrf_token");
}

// Generates or reuses a client-side session identifier in localStorage for legacy header callers.
export function getClientSessionId(): string {
  if (typeof window === "undefined") return "session_dev_client";
  let sid = localStorage.getItem("sage_session_id");
  if (!sid) {
    if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
      sid = "session_" + crypto.randomUUID();
    } else {
      sid = "session_" + Math.random().toString(36).substring(2, 10);
    }
    localStorage.setItem("sage_session_id", sid);
  }
  return sid;
}

// Clears client-side session/token storage keys (HttpOnly cookies are cleared by the backend).
export function resetClientSession(): void {
  if (typeof window !== "undefined") {
    localStorage.removeItem("sage_session_id");
    localStorage.removeItem("sage_token");
  }
}

// --- AUTH SESSION & REVOCATION API ---
// Exchanges an external IdP Bearer token for server-managed HttpOnly session cookies.
export async function exchangeIdpSession(idpJwt: string) {
  const res = await fetch(`${API_BASE}/api/v3/auth/session/exchange`, {
    method: "POST",
    credentials: "include",
    headers: { Authorization: `Bearer ${idpJwt}` },
  });
  if (!res.ok) {
    throw new Error(`Session exchange failed: ${res.status}`);
  }
  return res.json();
}

// Rotates the HttpOnly refresh cookie; requires matching X-CSRF-Token header.
export async function refreshAuthSession(tenantId: string, workspaceId: string) {
  const csrf = getCsrfToken();
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (csrf) headers["X-CSRF-Token"] = csrf;
  const res = await fetch(`${API_BASE}/api/v3/auth/refresh`, {
    method: "POST",
    credentials: "include",
    headers,
    body: JSON.stringify({ tenant_id: tenantId, workspace_id: workspaceId }),
  });
  if (!res.ok) {
    throw new Error(`Session refresh failed: ${res.status}`);
  }
  return res.json();
}

// Revokes the active server session and clears localStorage session keys even if request fails.
export async function logoutAuthSession() {
  const csrf = getCsrfToken();
  const headers: Record<string, string> = {};
  if (csrf) headers["X-CSRF-Token"] = csrf;
  const res = await fetch(`${API_BASE}/api/v3/auth/logout`, {
    method: "POST",
    credentials: "include",
    headers,
  });
  resetClientSession();
  if (!res.ok) {
    throw new Error(`Logout failed: ${res.status}`);
  }
  return res.json();
}

export async function listAuthSessions(activeOnly: boolean = true) {
  return fetchSage(`/api/v3/auth/sessions?active_only=${activeOnly}`);
}

export async function revokeAuthSession(sessionId: string, reason: string = "user_revoked") {
  return fetchSage(`/api/v3/auth/sessions/${encodeURIComponent(sessionId)}/revoke`, {
    method: "POST",
    body: JSON.stringify({ reason }),
  });
}

// Shared API fetch wrapper: sends HttpOnly cookies, attaches CSRF header on mutating
// HTTP verbs, resets local session on 401, and extracts FastAPI error details.
export async function fetchSage(endpoint: string, options: RequestInit = {}) {
  const method = (options.method || "GET").toUpperCase();
  const defaultHeaders: Record<string, string> = {};
  // Attach CSRF double-submit header on unsafe methods for HttpOnly cookie auth
  if (["POST", "PUT", "PATCH", "DELETE"].includes(method)) {
    const csrf = getCsrfToken();
    if (csrf) {
      defaultHeaders["X-CSRF-Token"] = csrf;
    }
  }
  if (options.body && typeof options.body === "string") {
    defaultHeaders["Content-Type"] = "application/json";
  }

  const res = await fetch(`${API_BASE}${endpoint}`, {
    ...options,
    credentials: "include",
    headers: {
      ...defaultHeaders,
      ...((options.headers as Record<string, string>) || {}),
    },
  });

  if (res.status === 401) {
    resetClientSession();
  }

  if (!res.ok) {
    let errorMsg = `API error: ${res.status}`;
    try {
      const errorJson = await res.json();
      if (errorJson?.detail) {
        if (typeof errorJson.detail === "string") {
          errorMsg = errorJson.detail;
        } else if (errorJson.detail.message) {
          errorMsg = errorJson.detail.message;
        } else {
          errorMsg = JSON.stringify(errorJson.detail);
        }
      }
    } catch {
      // ignore json parse error
    }
    throw new Error(errorMsg);
  }
  return res.json();
}

// --- BLAST RADIUS API ---
export async function analyzeBlastRadius(sourceEntityId: string) {
  return fetchSage("/v3/blast-radius/analyze", {
    method: "POST",
    body: JSON.stringify({ source_entity_id: sourceEntityId }),
  });
}

export async function getBlastRadiusAnalysis(analysisId: string) {
  return fetchSage(`/v3/blast-radius/${analysisId}`);
}

// --- PREDICTIVE MAINTENANCE API ---
export async function analyzePredictiveMaintenance(assetId: string, horizon: string = "P7D") {
  return fetchSage("/v3/predictive-maintenance/analyze", {
    method: "POST",
    body: JSON.stringify({ asset_id: assetId, prediction_horizon: horizon }),
  });
}

export async function getPredictiveMaintenanceAssessment(assessmentId: string) {
  return fetchSage(`/v3/predictive-maintenance/assessment/${assessmentId}`);
}

// --- SLA / CUSTOMER RISK API ---
export async function analyzeSLACustomerRisk(payload: any) {
  return fetchSage("/api/v3/sla-customer-risk/analyze", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function getSLACustomerRiskSummary(customerId: string) {
  return fetchSage(`/api/v3/sla-customer-risk/customer/${customerId}/summary`);
}

// --- FINANCIAL IMPACT API ---
export async function analyzeFinancialImpact(payload: any) {
  return fetchSage("/api/v3/financial-impact/analyze", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function getFinancialImpactAssessment(assessmentId: string) {
  return fetchSage(`/api/v3/financial-impact/${assessmentId}`);
}

export async function listFinancialImpactSummary(limit: number = 50) {
  return fetchSage(`/api/v3/financial-impact/summary?limit=${limit}`);
}

// --- SUSTAINABILITY INTELLIGENCE API (Prompt 26 — ANALYTICAL ONLY) ---

export async function analyzeSustainability(payload: any) {
  return fetchSage("/api/v3/sustainability/analyze", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function runSustainabilityScenario(payload: any) {
  return fetchSage("/api/v3/sustainability/scenario", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function getSustainabilityAssessment(assessmentId: string) {
  return fetchSage(`/api/v3/sustainability/${assessmentId}`);
}

export async function listSustainabilityAssessments(
  limit: number = 50,
  plantId?: string,
  assetId?: string
) {
  const params = new URLSearchParams({ limit: String(limit) });
  if (plantId) params.append("plant_id", plantId);
  if (assetId) params.append("asset_id", assetId);
  return fetchSage(`/api/v3/sustainability?${params.toString()}`);
}

export async function listSustainabilitySummary(limit: number = 50) {
  return fetchSage(`/api/v3/sustainability/summary?limit=${limit}`);
}

// --- MULTIMODAL SENSOR FUSION API (Prompt 27 — ANALYTICAL ONLY) ---

export async function analyzeSensorFusion(payload: any) {
  return fetchSage("/api/v3/sensor-fusion/analyze", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function getSensorFusionAssessment(assessmentId: string) {
  return fetchSage(`/api/v3/sensor-fusion/assessment/${assessmentId}`);
}

export async function listSensorFusionAssessments(
  limit: number = 50,
  targetEntityId?: string,
  plantId?: string
) {
  const params = new URLSearchParams({ limit: String(limit) });
  if (targetEntityId) params.append("target_entity_id", targetEntityId);
  if (plantId) params.append("plant_id", plantId);
  return fetchSage(`/api/v3/sensor-fusion/assessments?${params.toString()}`);
}

export async function getSensorEntitySummary(entityId: string) {
  return fetchSage(`/api/v3/sensor-fusion/entities/${entityId}/summary`);
}

// --- WHAT-IF SIMULATION INTELLIGENCE API (Prompt 28 — ANALYTICAL ONLY) ---

export async function analyzeWhatIfSimulation(payload: any) {
  return fetchSage("/api/v3/what-if-simulation/analyze", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function getWhatIfSimulation(simulationId: string) {
  return fetchSage(`/api/v3/what-if-simulation/${simulationId}`);
}

export async function listWhatIfSimulations(
  limit: number = 50,
  workspaceId?: string,
  plantId?: string
) {
  const params = new URLSearchParams({ limit: String(limit) });
  if (workspaceId) params.append("workspace_id", workspaceId);
  if (plantId) params.append("plant_id", plantId);
  return fetchSage(`/api/v3/what-if-simulation?${params.toString()}`);
}

export async function getWhatIfSimulationImpact(simulationId: string) {
  return fetchSage(`/api/v3/what-if-simulation/${simulationId}/impact`);
}

export async function getWhatIfSimulationEvidence(simulationId: string) {
  return fetchSage(`/api/v3/what-if-simulation/${simulationId}/evidence`);
}

// --- OPTIMIZATION INTELLIGENCE API (Prompt 29 — ANALYTICAL DECISION SUPPORT ONLY) ---

export async function analyzeOptimization(payload: any) {
  return fetchSage("/api/v3/optimization/analyze", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function getOptimization(optimizationId: string) {
  return fetchSage(`/api/v3/optimization/${optimizationId}`);
}

export async function listOptimizations(
  limit: number = 50,
  workspaceId?: string,
  plantId?: string
) {
  const params = new URLSearchParams({ limit: String(limit) });
  if (workspaceId) params.append("workspace_id", workspaceId);
  if (plantId) params.append("plant_id", plantId);
  return fetchSage(`/api/v3/optimization?${params.toString()}`);
}

export async function getOptimizationCandidates(optimizationId: string) {
  return fetchSage(`/api/v3/optimization/${optimizationId}/candidates`);
}

export async function getOptimizationSensitivity(optimizationId: string) {
  return fetchSage(`/api/v3/optimization/${optimizationId}/sensitivity`);
}

export async function getOptimizationEvidence(optimizationId: string) {
  return fetchSage(`/api/v3/optimization/${optimizationId}/evidence`);
}

// --- DECISION ENGINE FOUNDATION API (Prompt 30 — ANALYTICAL DECISION SUPPORT ONLY) ---

export async function evaluateDecision(payload: any) {
  return fetchSage("/api/v3/decision-engine/evaluate", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function getDecision(decisionId: string) {
  return fetchSage(`/api/v3/decision-engine/${decisionId}`);
}

export async function listDecisions(
  limit: number = 50,
  workspaceId?: string,
  plantId?: string,
  decisionType?: string
) {
  const params = new URLSearchParams({ limit: String(limit) });
  if (workspaceId) params.append("workspace_id", workspaceId);
  if (plantId) params.append("plant_id", plantId);
  if (decisionType) params.append("decision_type", decisionType);
  return fetchSage(`/api/v3/decision-engine?${params.toString()}`);
}

export async function getDecisionAlternatives(decisionId: string) {
  return fetchSage(`/api/v3/decision-engine/${decisionId}/alternatives`);
}

export async function getDecisionEvidence(decisionId: string) {
  return fetchSage(`/api/v3/decision-engine/${decisionId}/evidence`);
}

export async function getDecisionAudit(decisionId: string) {
  return fetchSage(`/api/v3/decision-engine/${decisionId}/audit`);
}

// --- EVIDENCE AND EXPLAINABILITY API (Prompt 31 — READ-ONLY EXPLAINABILITY) ---

export async function explainEvidence(payload: any) {
  return fetchSage("/api/v3/evidence-explainability/explain", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function validateEvidence(payload: any) {
  return fetchSage("/api/v3/evidence-explainability/validate", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function getExplanation(explanationId: string) {
  return fetchSage(`/api/v3/evidence-explainability/${explanationId}`);
}

export async function getExplanationLineage(explanationId: string) {
  return fetchSage(`/api/v3/evidence-explainability/${explanationId}/lineage`);
}

export async function getExplanationEvidence(explanationId: string) {
  return fetchSage(`/api/v3/evidence-explainability/${explanationId}/evidence`);
}

export async function getExplanationAudit(explanationId: string) {
  return fetchSage(`/api/v3/evidence-explainability/${explanationId}/audit`);
}

export async function listExplanations(
  limit: number = 50,
  workspaceId?: string,
  plantId?: string,
  targetType?: string
) {
  const params = new URLSearchParams({ limit: String(limit) });
  if (workspaceId) params.append("workspace_id", workspaceId);
  if (plantId) params.append("plant_id", plantId);
  if (targetType) params.append("target_type", targetType);
  return fetchSage(`/api/v3/evidence-explainability?${params.toString()}`);
}
// --- CONFIDENCE AND UNCERTAINTY INTELLIGENCE API (Prompt 32 — READ-ONLY ANALYTICAL) ---

export async function assessConfidence(payload: any) {
  return fetchSage("/api/v3/confidence-uncertainty/assess", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function validateConfidence(payload: any) {
  return fetchSage("/api/v3/confidence-uncertainty/validate", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function getConfidenceAssessment(assessmentId: string) {
  return fetchSage(`/api/v3/confidence-uncertainty/${encodeURIComponent(assessmentId)}`);
}

export async function getConfidenceEvidence(assessmentId: string) {
  return fetchSage(`/api/v3/confidence-uncertainty/${encodeURIComponent(assessmentId)}/evidence`);
}

export async function getConfidenceHistory(assessmentId: string) {
  return fetchSage(`/api/v3/confidence-uncertainty/${encodeURIComponent(assessmentId)}/history`);
}

export async function getEntityConfidenceSummary(entityId: string) {
  return fetchSage(`/api/v3/confidence-uncertainty/entity/${encodeURIComponent(entityId)}/summary`);
}

export async function listConfidenceAssessments(
  limit: number = 50,
  offset: number = 0,
  workspaceId?: string,
  plantId?: string,
  targetType?: string
) {
  const params = new URLSearchParams({ limit: String(limit), offset: String(offset) });
  if (workspaceId) params.append("workspace_id", workspaceId);
  if (plantId) params.append("plant_id", plantId);
  if (targetType) params.append("target_type", targetType);
  return fetchSage(`/api/v3/confidence-uncertainty?${params.toString()}`);
}

// --- SOP / RAG INTELLIGENCE API (Prompt 33 — ADVISORY KNOWLEDGE ONLY) ---

export async function ingestSOPDocument(payload: any) {
  return fetchSage("/api/v3/sop-rag/documents/ingest", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function getSOPDocument(documentId: string, version?: string) {
  const q = version ? `?version=${encodeURIComponent(version)}` : "";
  return fetchSage(`/api/v3/sop-rag/documents/${encodeURIComponent(documentId)}${q}`);
}

export async function listSOPDocuments(params?: { plant_id?: string; status?: string; limit?: number }) {
  const query = new URLSearchParams();
  if (params?.plant_id) query.append("plant_id", params.plant_id);
  if (params?.status) query.append("status", params.status);
  if (params?.limit) query.append("limit", String(params.limit));
  const qs = query.toString() ? `?${query.toString()}` : "";
  return fetchSage(`/api/v3/sop-rag/documents${qs}`);
}

export async function updateSOPLifecycle(documentId: string, newStatus: string, version: string) {
  return fetchSage(
    `/api/v3/sop-rag/documents/${encodeURIComponent(documentId)}/lifecycle?new_status=${encodeURIComponent(newStatus)}&version=${encodeURIComponent(version)}`,
    {
      method: "PATCH",
    }
  );
}

export async function retrieveSOPPassages(payload: any) {
  return fetchSage("/api/v3/sop-rag/retrieve", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function querySOPRAG(payload: any) {
  return fetchSage("/api/v3/sop-rag/query", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function getSOPAudits(limit: number = 50) {
  return fetchSage(`/api/v3/sop-rag/audits?limit=${limit}`);
}

