// Client-side Next.js page because it holds live WebSocket state, DOM refs, and modal toggles.
"use client";
import React, { useState, useEffect, useRef } from "react";
import { motion } from "framer-motion";

// Components
import OmniHeader from "./components/OmniHeader";
import MetricsRow from "./components/MetricsRow";
import NeuralFlowGraph from "./components/NeuralFlowGraph";
import CopilotPanel from "./components/CopilotPanel";
import ExecutionFeed from "./components/ExecutionFeed";
import LiveDbModal from "./components/LiveDbModal";
import TimelineModal from "./components/TimelineModal";
import SecurityAlertModal from "./components/SecurityAlertModal";
import DecisionTimeline from "./components/DecisionTimeline";
import TransactionPlanModal from "./components/TransactionPlanModal";
import OntologyModal from "./components/OntologyModal";
import KnowledgeGraphModal from "./components/KnowledgeGraphModal";
import DigitalTwinModal from "./components/DigitalTwinModal";
import DataQualityModal from "./components/DataQualityModal";
import AnomalyModal from "./components/AnomalyModal";
import { RCAModal } from "./components/RCAModal";
import { BlastRadiusModal } from "./components/BlastRadiusModal";
import SensorFusionModal from "./components/SensorFusionModal";
import WhatIfSimulationModal from "./components/WhatIfSimulationModal";
import OptimizationModal from "./components/OptimizationModal";
import DecisionEngineModal from "./components/DecisionEngineModal";
import EvidenceExplainabilityModal from "./components/EvidenceExplainabilityModal";
import ConfidenceUncertaintyModal from "./components/ConfidenceUncertaintyModal";
import AutonomyModal from "./components/AutonomyModal";
import OutcomeLearningModal from "./components/OutcomeLearningModal";
import { getClientSessionId } from "@/lib/api";



// Main SageCommand command-center shell: manages the live WebSocket tether, file/image uploads,
// RBAC role switcher state, and visibility toggles for every domain intelligence modal.
export default function ObsidianCommandCenter() {
  // --- CORE STATE ---
  const [ws, setWs] = useState<WebSocket | null>(null);
  const [systemStatus, setSystemStatus] = useState("DORMANT");
  const [chatInput, setChatInput] = useState("");
  const [chatLog, setChatLog] = useState<{ role: string; content: string }[]>([]);
  const [guardrailPayload, setGuardrailPayload] = useState<{ action?: string; justification?: string } | null>(null);
  const [logs, setLogs] = useState<string[]>(["[SYSTEM] > Neural Tether Initializing..."]);
  const [activeNode, setActiveNode] = useState<string | null>(null);

  // --- DATA INGESTION STATE ---
  const [activeDbName, setActiveDbName] = useState("No DB Mounted");
  const [isUploading, setIsUploading] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);

  // --- LIVE DB TETHER STATE ---
  const [showLiveDbModal, setShowLiveDbModal] = useState(false);
  const [liveDbUri, setLiveDbUri] = useState("");
  const [isLinking, setIsLinking] = useState(false);

  // --- TIME TRAVEL STATE ---
  const [showTimelineModal, setShowTimelineModal] = useState(false);
  const [checkpointHistory, setCheckpointHistory] = useState<Array<{ checkpoint_id: string; created_at?: string; step?: number }>>([]);

  // --- AUDIT LEDGER STATE ---
  const [showAuditModal, setShowAuditModal] = useState(false);

  // --- TRANSACTION PLAN STATE ---
  const [showTxModal, setShowTxModal] = useState(false);

  // --- INDUSTRIAL ONTOLOGY STATE ---
  const [showOntologyModal, setShowOntologyModal] = useState(false);

  // --- OPERATIONAL KNOWLEDGE GRAPH STATE ---
  const [showKnowledgeGraphModal, setShowKnowledgeGraphModal] = useState(false);

  // --- DIGITAL TWIN STATE ---
  const [showTwinModal, setShowTwinModal] = useState(false);

  // --- DATA QUALITY STATE ---
  const [showDataQualityModal, setShowDataQualityModal] = useState(false);

  // --- ANOMALY DETECTION STATE ---
  const [showAnomalyModal, setShowAnomalyModal] = useState(false);

  // --- ROOT CAUSE ANALYSIS STATE ---
  const [showRcaModal, setShowRcaModal] = useState(false);

  // --- BLAST RADIUS STATE ---
  const [showBlastRadiusModal, setShowBlastRadiusModal] = useState(false);

  // --- MULTIMODAL SENSOR FUSION STATE ---
  const [showSensorFusionModal, setShowSensorFusionModal] = useState(false);

  // --- WHAT-IF SIMULATION STATE ---
  const [showWhatIfModal, setShowWhatIfModal] = useState(false);

  // --- OPTIMIZATION INTELLIGENCE STATE ---
  const [showOptimizationModal, setShowOptimizationModal] = useState(false);

  // --- DECISION ENGINE FOUNDATION STATE ---
  const [showDecisionEngineModal, setShowDecisionEngineModal] = useState(false);

  // --- EVIDENCE & EXPLAINABILITY FOUNDATION STATE ---
  const [showEvidenceExplainabilityModal, setShowEvidenceExplainabilityModal] = useState(false);

  // --- CONFIDENCE & UNCERTAINTY INTELLIGENCE FOUNDATION STATE ---
  const [showConfidenceModal, setShowConfidenceModal] = useState(false);

  // --- AUTONOMY LEVELS & GUARDED DELEGATION STATE (Prompt 38) ---
  const [showAutonomyModal, setShowAutonomyModal] = useState(false);

  // --- CLOSED-LOOP OUTCOME LEARNING STATE (Prompt 39) ---
  const [showOutcomeLearningModal, setShowOutcomeLearningModal] = useState(false);



  // --- SECURITY INTRUSION ALERT STATE ---
  const [securityAlert, setSecurityAlert] = useState<{
    threat_level: string;
    details: string;
  } | null>(null);

  // --- BLAST RADIUS & RBAC STATE ---
  const [blastRadiusData, setBlastRadiusData] = useState<Record<string, unknown> | null>(null);
  const [userRole, setUserRole] = useState<"operator" | "manager">("operator");

  // --- MULTI-MODAL VISION STATE ---
  const [visionFinding, setVisionFinding] = useState<{ part_identified?: string; damage_assessment?: string; recommended_action?: string; severity?: string } | null>(null);
  const [isAnalyzingImage, setIsAnalyzingImage] = useState(false);
  const imageInputRef = useRef<HTMLInputElement>(null);

  // --- WEBSOCKET TETHER (HttpOnly cookie authenticated; no URL token/session params) ---
  // Routes real-time backend agent updates, security alerts, vision results, and chat replies
  // into React state; closes the socket cleanly on component unmount.
  useEffect(() => {
    const wsUrl =
      process.env.NEXT_PUBLIC_WS_URL || "ws://localhost:8000/ws/sage";
    const socket = new WebSocket(wsUrl);

    socket.onopen = () => {
      setSystemStatus("ONLINE");
      setWs(socket);
      setLogs((p) => [...p, "[SYSTEM] > Tether connection established."]);
    };

    socket.onmessage = (event) => {
      const data = JSON.parse(event.data);

      if (data.type === "node_update") {
        setLogs((p) => [...p, `[AGENT] > Executing ${data.node}...`]);
      } else if (data.type === "node_active") {
        setActiveNode(data.node);
        setLogs((p) => [...p, `[TELEMETRY] > Active Node: ${data.node}`]);
      } else if (data.type === "vision_result") {
        setVisionFinding(data.data);
        setIsAnalyzingImage(false);
        setLogs((p) => [
          ...p,
          `[VISION CORTEX] > Hardware Diagnosed: ${data.data?.part_identified}`,
        ]);
      } else if (data.type === "security_alert") {
        setSecurityAlert({
          threat_level: data.threat_level,
          details: data.details,
        });
        setSystemStatus("LOCKDOWN");
        setActiveNode(null);
        setLogs((p) => [
          ...p,
          `[CRITICAL SECURITY ALERT] > Threat Intercepted: ${data.details}`,
        ]);
      } else if (data.type === "blast_radius_data") {
        setBlastRadiusData(data.data);
        setLogs((p) => [
          ...p,
          `[RISK CORTEX] > Mapped Blast Radius: Urgency ${data.data?.urgency_rating}`,
        ]);
      } else if (data.type === "graph_status") {
        if (data.status === "INTERRUPTED") {
          setSystemStatus("INTERRUPTED");
          setActiveNode(null);
          setLogs((p) => [
            ...p,
            `[WARN] > Execution interrupted before '${data.node}' node.`,
          ]);
        }
      } else if (data.type === "unauthorized") {
        setLogs((p) => [...p, `[SECURITY ERROR] > ${data.message}`]);
      } else if (data.type === "chat_response") {
        setChatLog((prev) => [
          ...prev,
          { role: "SageCommand", content: data.text },
        ]);
        setActiveNode(null);
      } else if (data.type === "checkpoint_history") {
        setCheckpointHistory(data.history || []);
        setLogs((p) => [
          ...p,
          `[TIMELINE] > Retrieved ${data.history?.length || 0} state checkpoints.`,
        ]);
      } else if (data.type === "log") {
        setLogs((p) => [...p, data.message]);
      } else if (data.type === "guardrail_interrupt") {
        setGuardrailPayload(data.payload);
        setSystemStatus("INTERRUPTED");
        setLogs((p) => [
          ...p,
          "[WARN] > Execution halted by Heuristic Evaluator.",
        ]);
      } else if (data.type === "status") {
        setSystemStatus(data.status);
        if (data.status === "ONLINE") {
          setActiveNode(null);
        }
      }
    };

    socket.onclose = () => {
      setSystemStatus("OFFLINE");
      setLogs((p) => [...p, "[ERROR] > Tether disconnected."]);
    };

    return () => socket.close();
  }, []);

  // --- COMMAND ACTIONS ---
  const triggerScan = () => {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      setLogs((p) => [
        ...p,
        "[ERROR] > Cannot scan. Neural Tether is disconnected.",
      ]);
      return;
    }
    ws.send(JSON.stringify({ command: "scan" }));
    setGuardrailPayload(null);
    setActiveNode(null);
    setLogs((p) => [...p, "[SYSTEM] > Force manual scan initiated."]);
  };

  const approveExecution = () => {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      setLogs((p) => [
        ...p,
        "[ERROR] > Cannot approve. Neural Tether is disconnected.",
      ]);
      return;
    }
    ws.send(JSON.stringify({ command: "approve", user_role: userRole }));
    setLogs((p) => [
      ...p,
      `[SYSTEM] > Authorization requested by role: ${userRole.toUpperCase()}`,
    ]);
  };

  const handleImageUpload = (
    event: React.ChangeEvent<HTMLInputElement>
  ) => {
    const file = event.target.files?.[0];
    if (!file) return;
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      setLogs((p) => [
        ...p,
        "[ERROR] > Cannot upload image. Neural Tether is disconnected.",
      ]);
      return;
    }
    setIsAnalyzingImage(true);
    setLogs((p) => [
      ...p,
      `[VISION] > Processing image '${file.name}' for multi-modal hardware diagnostics...`,
    ]);
    const reader = new FileReader();
    reader.onload = (e) => {
      const base64String = e.target?.result as string;
      ws.send(
        JSON.stringify({
          command: "diagnostics_upload",
          image_data: base64String,
        })
      );
    };
    reader.readAsDataURL(file);
  };

  const fetchCheckpointHistory = () => {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      setLogs((p) => [...p, "[ERROR] > Neural Tether is disconnected."]);
      return;
    }
    ws.send(JSON.stringify({ command: "get_history" }));
    setShowTimelineModal(true);
  };

  const rollbackToCheckpoint = (checkpointId: string) => {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      setLogs((p) => [...p, "[ERROR] > Neural Tether is disconnected."]);
      return;
    }
    ws.send(
      JSON.stringify({ command: "rollback", checkpoint_id: checkpointId })
    );
    setGuardrailPayload(null);
    setActiveNode(null);
    setShowTimelineModal(false);
  };

  // Uploads a local SQLite/data file to `/upload-db` and prompts the copilot to inspect tables.
  // Note: uses a hardcoded localhost URL and legacy `X-Session-ID` header without `credentials: "include"`.
  const handleFileUpload = async (
    event: React.ChangeEvent<HTMLInputElement>
  ) => {
    const file = event.target.files?.[0];
    if (!file) return;
    setIsUploading(true);
    setLogs((p) => [
      ...p,
      `[SYSTEM] > Initiating uplink for ${file.name}...`,
    ]);
    const formData = new FormData();
    formData.append("file", file);
    try {
      const response = await fetch("http://localhost:8000/upload-db", {
        method: "POST",
        headers: {
          "X-Session-ID": getClientSessionId(),
        },
        body: formData,
      });
      const data = await response.json();
      if (data.status === "success") {
        setActiveDbName(file.name);
        setLogs((p) => [...p, `[SUCCESS] > ${data.message}`]);
        if (ws?.readyState === WebSocket.OPEN) {
          ws.send(
            JSON.stringify({
              command: "chat",
              text: `I just uploaded a new dataset named ${file.name}. List all the tables inside it.`,
            })
          );
        }
      } else {
        setLogs((p) => [...p, `[ERROR] > ${data.message}`]);
      }
    } catch {
      setLogs((p) => [...p, "[ERROR] > Datacore uplink failed."]);
    } finally {
      setIsUploading(false);
      if (fileInputRef.current) fileInputRef.current.value = "";
    }
  };

  // Connects a remote PostgreSQL/MySQL/SQLite URI through the V3 Database Connection Gateway
  // in READ_ONLY mode. Uses a hardcoded localhost URL and manual CSRF cookie header rather than `fetchSage`.
  const handleLiveDbConnect = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!liveDbUri.trim()) return;
    setIsLinking(true);
    setLogs((p) => [
      ...p,
      "[SYSTEM] > Establishing secure tunnel via V3 Database Connection Gateway...",
    ]);
    try {
      const dbType = liveDbUri.startsWith("postgres")
        ? "POSTGRESQL"
        : liveDbUri.startsWith("mysql")
        ? "MYSQL"
        : "SQLITE";

      const response = await fetch("http://localhost:8000/api/v3/database/connections", {
        method: "POST",
        credentials: "include",
        headers: {
          "Content-Type": "application/json",
          ...(typeof document !== "undefined" && document.cookie.includes("sage_csrf_token=")
            ? {
                "X-CSRF-Token": decodeURIComponent(
                  document.cookie.match(/(?:^|; )sage_csrf_token=([^;]*)/)?.[1] || ""
                ),
              }
            : {}),
        },
        body: JSON.stringify({
          database_type: dbType,
          connection_string: liveDbUri,
          access_mode: "READ_ONLY",
          data_mode: "REAL",
        }),
      });
      const data = await response.json();
      if (response.ok && data.success) {
        setActiveDbName(
          "LIVE: " +
            (liveDbUri.split("@")[1]?.split("/")[0] || "Remote Node")
        );
        setLogs((p) => [...p, `[SUCCESS] > V3 Gateway tether established safely. Connection ID: ${data.connection?.connection_id}`]);
        setShowLiveDbModal(false);
        setLiveDbUri("");
        if (ws?.readyState === WebSocket.OPEN) {
          ws.send(
            JSON.stringify({
              command: "chat",
              text: "I just connected a live database via V3 Gateway. Please map the schema and tell me what tables we have.",
            })
          );
        }
      } else {
        const errMsg = data.error?.message || data.message || "Connection failed";
        setLogs((p) => [...p, `[ERROR] > ${errMsg}`]);
      }
    } catch {
      setLogs((p) => [
        ...p,
        "[ERROR] > Live tether failed. Check network routing.",
      ]);
    } finally {
      setIsLinking(false);
    }
  };

  const handleSendMessage = (e: React.FormEvent) => {
    e.preventDefault();
    if (chatInput.trim() && ws?.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ command: "chat", text: chatInput }));
      setChatLog((prev) => [...prev, { role: "User", content: chatInput }]);
      setChatInput("");
    }
  };

  // --- RENDER ---
  return (
    <div className="w-screen h-screen bg-[#020202] text-gray-300 overflow-hidden flex flex-col selection:bg-cyan-500/30">
      {/* OMNI-HEADER */}
      <OmniHeader
        systemStatus={systemStatus}
        activeDbName={activeDbName}
        isUploading={isUploading}
        isAnalyzingImage={isAnalyzingImage}
        userRole={userRole}
        fileInputRef={fileInputRef}
        imageInputRef={imageInputRef}
        onFileUpload={handleFileUpload}
        onImageUpload={handleImageUpload}
        onMountFileClick={() => fileInputRef.current?.click()}
        onLiveUplinkClick={() => setShowLiveDbModal(true)}
        onTimeTravelClick={fetchCheckpointHistory}
        onAuditLedgerClick={() => setShowAuditModal(true)}
        onTransactionsClick={() => setShowTxModal(true)}
        onOntologyClick={() => setShowOntologyModal(true)}
        onKnowledgeGraphClick={() => setShowKnowledgeGraphModal(true)}
        onDigitalTwinClick={() => setShowTwinModal(true)}
        onDataQualityClick={() => setShowDataQualityModal(true)}
        onAnomalyClick={() => setShowAnomalyModal(true)}
        onRcaClick={() => setShowRcaModal(true)}
        onBlastRadiusClick={() => setShowBlastRadiusModal(true)}
        onSensorFusionClick={() => setShowSensorFusionModal(true)}
        onWhatIfClick={() => setShowWhatIfModal(true)}
        onOptimizationClick={() => setShowOptimizationModal(true)}
        onDecisionEngineClick={() => setShowDecisionEngineModal(true)}
        onExplainabilityClick={() => setShowEvidenceExplainabilityModal(true)}
        onConfidenceClick={() => setShowConfidenceModal(true)}
        onAutonomyClick={() => setShowAutonomyModal(true)}
        onOutcomeLearningClick={() => setShowOutcomeLearningModal(true)}
        onHardwareVisionClick={() => imageInputRef.current?.click()}

        onCoreScanClick={triggerScan}
        onRoleChange={setUserRole}
      />

      {/* MAIN DASHBOARD */}
      <motion.main
        initial={{ opacity: 0 }}
        animate={{ opacity: 1 }}
        transition={{ duration: 0.6, delay: 0.15 }}
        className="flex-1 grid grid-cols-12 gap-4 p-4 overflow-hidden"
      >
        {/* LEFT COLUMN (8 cols) */}
        <div className="col-span-8 flex flex-col gap-4 overflow-hidden">
          {/* Metrics Row */}
          <MetricsRow
            systemStatus={systemStatus}
            guardrailPayload={guardrailPayload}
          />

          {/* Neural Flow Graph + Execution Feed */}
          <div className="flex-1 grid grid-rows-2 gap-4 overflow-hidden">
            {/* React Flow Neural Graph */}
            <div className="min-h-0">
              <NeuralFlowGraph activeNode={activeNode} />
            </div>

            {/* Execution Feed */}
            <div className="min-h-0 overflow-hidden">
              <ExecutionFeed
                logs={logs}
                guardrailPayload={guardrailPayload}
                blastRadiusData={blastRadiusData}
                visionFinding={visionFinding}
                userRole={userRole}
                onApprove={approveExecution}
                onAbort={() => setGuardrailPayload(null)}
              />
            </div>
          </div>
        </div>

        {/* RIGHT COLUMN: Copilot (4 cols) */}
        <div className="col-span-4 overflow-hidden">
          <CopilotPanel
            chatLog={chatLog}
            chatInput={chatInput}
            onChatInputChange={setChatInput}
            onSendMessage={handleSendMessage}
            isConnected={systemStatus === "ONLINE"}
          />
        </div>
      </motion.main>

      {/* MODALS */}
      <LiveDbModal
        show={showLiveDbModal}
        liveDbUri={liveDbUri}
        isLinking={isLinking}
        onClose={() => setShowLiveDbModal(false)}
        onUriChange={setLiveDbUri}
        onSubmit={handleLiveDbConnect}
      />

      <TimelineModal
        show={showTimelineModal}
        history={checkpointHistory}
        onClose={() => setShowTimelineModal(false)}
        onRollback={rollbackToCheckpoint}
      />

      <SecurityAlertModal
        alert={securityAlert}
        onDismiss={() => {
          setSecurityAlert(null);
          setSystemStatus("ONLINE");
        }}
      />

      {/* Note: DecisionTimeline, TransactionPlanModal, OntologyModal, and KnowledgeGraphModal
          still receive a legacy placeholder `token="manager_token"` prop from earlier UI revisions. */}
      <DecisionTimeline
        isOpen={showAuditModal}
        onClose={() => setShowAuditModal(false)}
        token="manager_token"
      />

      <TransactionPlanModal
        isOpen={showTxModal}
        onClose={() => setShowTxModal(false)}
        token="manager_token"
      />

      <OntologyModal
        isOpen={showOntologyModal}
        onClose={() => setShowOntologyModal(false)}
        token="manager_token"
      />

      <KnowledgeGraphModal
        isOpen={showKnowledgeGraphModal}
        onClose={() => setShowKnowledgeGraphModal(false)}
        token="manager_token"
      />

      <DigitalTwinModal
        isOpen={showTwinModal}
        onClose={() => setShowTwinModal(false)}
      />

      <DataQualityModal
        isOpen={showDataQualityModal}
        onClose={() => setShowDataQualityModal(false)}
      />

      <AnomalyModal
        isOpen={showAnomalyModal}
        onClose={() => setShowAnomalyModal(false)}
      />

      {showRcaModal && (
        <RCAModal onClose={() => setShowRcaModal(false)} />
      )}

      {showBlastRadiusModal && (
        <BlastRadiusModal onClose={() => setShowBlastRadiusModal(false)} />
      )}

      <SensorFusionModal
        isOpen={showSensorFusionModal}
        onClose={() => setShowSensorFusionModal(false)}
      />

      <WhatIfSimulationModal
        isOpen={showWhatIfModal}
        onClose={() => setShowWhatIfModal(false)}
      />

      <OptimizationModal
        isOpen={showOptimizationModal}
        onClose={() => setShowOptimizationModal(false)}
      />

      <DecisionEngineModal
        isOpen={showDecisionEngineModal}
        onClose={() => setShowDecisionEngineModal(false)}
      />

      <EvidenceExplainabilityModal
        isOpen={showEvidenceExplainabilityModal}
        onClose={() => setShowEvidenceExplainabilityModal(false)}
      />

      <ConfidenceUncertaintyModal
        isOpen={showConfidenceModal}
        onClose={() => setShowConfidenceModal(false)}
      />

      <AutonomyModal
        isOpen={showAutonomyModal}
        onClose={() => setShowAutonomyModal(false)}
      />

      <OutcomeLearningModal
        isOpen={showOutcomeLearningModal}
        onClose={() => setShowOutcomeLearningModal(false)}
      />
    </div>

  );
}