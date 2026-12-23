# 🧠 SageCommand OS // V3.0 Enterprise

[![Next.js](https://img.shields.io/badge/Frontend-Next.js%2016-black?style=for-the-badge&logo=next.dotjs)](https://nextjs.org/)
[![React](https://img.shields.io/badge/UI-React%2019-blue?style=for-the-badge&logo=react)](https://react.dev/)
[![FastAPI](https://img.shields.io/badge/Backend-FastAPI-009688?style=for-the-badge&logo=fastapi)](https://fastapi.tiangolo.com/)
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=for-the-badge&logo=python)](https://www.python.org/)
[![LangGraph](https://img.shields.io/badge/Orchestrator-LangGraph-darkgreen?style=for-the-badge)](https://langchain-ai.github.io/langgraph/)
[![Gemini / Groq](https://img.shields.io/badge/LLM-Gemini%202.0%20%2F%20Groq%20Llama%203.3-blue?style=for-the-badge)](https://ai.google.dev/)
[![Zero Trust](https://img.shields.io/badge/Security-Zero%20Trust%20RBAC%20%2F%20ABAC-red?style=for-the-badge)](./docs/security-v3.md)
[![License](https://img.shields.io/badge/License-Proprietary%20%2F%20All%20Rights%20Reserved-red?style=for-the-badge)](./LICENSE)

> **Scope & Readiness Notice (December 2026):** **SageCommand OS V3** is a **supervised, MES-adjacent industrial operations orchestration prototype** (inventory, supplier, maintenance-scheduling, production-plan, and incident workflows connected to relational business databases). **It is NOT an autonomous OT/PLC/SCADA plant-control platform** — no native OPC UA, Modbus, MQTT, or PLC/safety-controller drivers are implemented. Autonomous writes are **disabled by default** (`SAGE_AUTONOMOUS_EXECUTION_ENABLED=false`), the factory simulator is **blocked in production**, and physical safety interlocks must remain on dedicated PLCs / safety controllers per **ISA-95 / IEC 62264**, **ISA/IEC 62443**, and **NIST SP 800-82 Rev. 3**.

---

## 🌐 About SageCommand OS

### The Challenge in Industrial Autonomy
Modern smart manufacturing plants, automated assembly lines, and supply chain networks manage thousands of concurrent telemetry channels. However, operators face a critical dilemma:
* **Legacy ERP, MES, and SCADA systems** operate in silos, requiring hours of manual triage when unexpected disruptions occur (bearing overheating, supplier delays, inventory depletion).
* **Standard Generative AI agents** are probabilistic and prone to hallucination, making them fundamentally unsafe to directly write to production databases or issue operational commands without deterministic guardrails.

### The Solution: Decoupled Cognitive Architecture
SageCommand OS bridges this gap by enforcing a **strict separation between cognitive AI reasoning and deterministic physical execution**:
1. **Intelligent Multi-Agent Synthesis**: A stateful LangGraph network continuously ingests multi-modal sensor telemetry, diagnoses anomalies, models cascading blast-radius risks, and searches global market contexts to formulate optimal resolution strategies.
2. **Deterministic Write Boundary**: Before any operational mutation can touch a connected relational business database, it must traverse a **10-Gate Execution Gateway** enforcing cryptographic plan/action hashes, RBAC/ABAC permissions, two-person approvals, expiry re-checks, live preconditions, unique-key single-row updates, monotonic worker fencing (`execution_fence_v3`), and business policy limits.
3. **Closed-Loop Self-Calibration (Opt-In)**: When explicitly enabled via configuration (`SAGE_CLOSED_LOOP_ENABLED=true`, `SAGE_OUTCOME_EVALUATION_ENABLED=true` — **both default to `false`**), a verification and outcome-evaluation pipeline tracks post-execution drift and scores strategy outcomes.

### Core Architectural Pillars
* 🛡️ **Supervised Execution by Default**: Autonomous/agent-initiated writes are disabled by default (`SAGE_AUTONOMOUS_EXECUTION_ENABLED=false`) and require explicit human approval for high-risk or approval-gated actions.
* ⚡ **Live Database Hot-Swapping**: Connect to PostgreSQL, MySQL, or SQLite (SQL Server requires optional `pyodbc`) with SSRF guardrails and explicit `READ_WRITE`/`ADMIN` mode enforcement — zero implicit `:memory:` fallback for `REAL` writes.
* 📜 **Tamper-Evident Audit Ledger**: Decisions, approvals, and verified executions are recorded in an append-only SHA-256 hash-chained ledger; on `REAL` writes, audit persistence failure transitions the transaction to `FAILED_OR_UNKNOWN` (`500 AUDIT_PERSISTENCE_FAILED`).
* 🔮 **Obsidian Cyberpunk Interface**: A Next.js 16 / React 19 command console providing real-time telemetry streaming and 37 modular interactive consoles.

---

## 📚 Complete Enterprise Documentation Suite

Full technical specifications, architectural baseline reports, API references, and runbooks are maintained in the [`docs/`](./docs) directory:

| Document | Description |
|:---|:---|
| 🗂️ **[Documentation Hub & Index](./docs/README.md)** | Master index separating **living current docs** from **frozen historical baseline reports**. |
| 🏗️ **[System Architecture & Topology](./docs/architecture.md)** | Decoupled orchestration, two-DB fenced execution saga, and storage layers. |
| 🔌 **[API & WebSocket Reference](./docs/api_docs.md)** | Auth revocation routes (`/api/v3/auth/*`), transaction approval/execution routes, and `/ws/sage` protocol. |
| 🔒 **[Security Architecture](./docs/security-v3.md)** | Zero-trust JWT (`HS256`), persistent session revocation, RBAC/ABAC, SSRF guardrails, and worker fencing. |
| 🚀 **[Deployment Guide](./docs/deployment_guide.md)** | Docker, PostgreSQL 16 auth revocation DB, `execution_fence_v3`, and fail-closed production env vars. |
| 🛠️ **[Operations & Maintenance Guide](./docs/maintenance_guide.md)** | Runbook for SQLite WAL mode, audit ledger verification, DLQ recovery, and failover. |
| 🔄 **[Release Changelog & History](./docs/changelog.md)** | Historical evolution across V1.0, V2.0, and V3.0. |
| 🧪 **[Automated Test Reports](./docs/test_reports.md)** | CI-backed verification results (Python 3.11 & 3.14, SQLite + PostgreSQL 16, 51 modules). |
| ✅ **[Enterprise UAT Sign-Off Template](./docs/uat_signoff.md)** | **Unsigned template** awaiting independent staging validation and stakeholder sign-off (not production-approved). |

---

## 🚀 Key Enterprise Capabilities

### ⚡ 1. Live Database Tethering & Multi-Engine Hot-Swapping
* **Zero-Downtime Dynamic Uplink**: Hot-swap the agent's live query engine between production database clusters (PostgreSQL, MySQL, SQLite) without interrupting background execution.
* **Instant Flat-File Compilation**: Ingests raw `.csv` or `.sqlite` uploads, automatically compiling them into relational database tables and mounting them on the fly.
* **Network & SSL Policy Enforcement**: Strict host and port allowlisting, automated SSL verification, and parameterized query execution with destructive query blocking (`DROP`, `DELETE`, `ALTER`, `TRUNCATE`).

### 🛡️ 2. The 10-Gate Deterministic Execution Gateway
To keep probabilistic AI decoupled from operational writes, state modifications must pass **10 sequential verification gates**:
1. **Authentication & Identity**: Validates active JWT/session token against persistent server-side revocation state (`auth_session_service`).
2. **RBAC/ABAC Revalidation**: Enforces explicit permissions (`action.execute`, `transaction.execute`, `transaction.rollback`); legacy role/clearance bypasses are removed, and `ADMINISTRATOR` is non-operational.
3. **Scope & Tenant Match**: Enforces tenant, workspace, and non-wildcard `plant_id` boundaries.
4. **State Machine Integrity**: Restricts execution to legal states (`APPROVED`/`READY` for actions; `READY` for approval-gated transactions).
5. **Canonical Hash, Envelope & Expiry**: Verifies `bound_action_hash`, envelope-to-plan consistency, full safety-field plan hash, and TTL expiry (re-checked atomically inside `BEGIN IMMEDIATE` and again inside the operational DB write transaction).
6. **Two-Person Approval Binding**: Requires distinct approver (`requested_by != approved_by`), non-empty `approval_reference`, and matching `approval_plan_hash`.
7. **Policy Revalidation**: Re-evaluates deterministic policies immediately before writing.
8. **Durable Scoped Idempotency**: Stores idempotency results in `execution_idempotency_v3` keyed by SHA-256 of `(tenant, workspace, user, session, action, transaction, params, dry_run, key)`.
9. **Monotonic Worker Fencing**: Issues monotonic `fencing_token` leases in `transactions_v3` and validates `execution_fence_v3` (mandatory in production) inside the operational DB write/rollback transaction so paused stale workers cannot commit late writes.
10. **Verified Write & Compensation**: Requires live authoritative precondition tables (`machines`, `production_lines`), schema uniqueness + exact single-row updates (`rowcount == 1`), `PRE_COMMIT` and `POST_COMMIT` `fetchmany(2)` strict read-back, durable before-images, and durable audit persistence.

### 🔄 3. Coordinated Two-DB Execution Saga & Before-Image Compensation
* **Honest Two-DB Boundary (No XA/2PC)**: `transactions_v3` (SQLite) and target operational databases are separate stores. Cross-DB safety relies on durable leases, monotonic `fencing_token` + `execution_fence_v3`, durable before-images, per-step recovery checkpoints (`RESTORED_VERIFIED`), and two-phase fenced stale-lease reconciliation (`reconcile_stale_transaction()`).
* **Verified Compensating Rollback**: `UPDATE` and `INSERT` capture before-images and execute reverse-order SQL compensation with strict read-back verification, reporting honest outcomes (`ROLLED_BACK`, `PARTIALLY_RECOVERED`, `ROLLBACK_FAILED`). `DELETE` compensation and missing preimages fail closed (`DELETE_COMPENSATION_UNSUPPORTED`, `ROLLBACK_PREIMAGE_MISSING`).

### 🤖 4. LangGraph Multi-Agent Orchestration Network
A directed cyclic graph coordinating specialized operational intelligence agents with state persistence via `sage_memory.sqlite`:
* **Security Agent (DEFCON 1)**: First line of defense. Scans inputs for prompt injections, oversized payloads, and SQL syntax, triggering automated red-line lockdowns.
* **Supervisor Agent**: Intelligently routes incoming operational tasks between conversational copilot and deep scanning flows.
* **Strategic Copilot**: Direct conversational partner equipped with live schema inspection, query execution, and web research tools.
* **Observe & Detect**: Continuously samples live telemetry tables for low-stock thresholds, cycle slowdowns, and sensor spikes.
* **Risk Analysis Agent**: Computes blast radius trees, financial exposures, and downstream plant vulnerabilities.
* **Strategy Worker**: Formulates 2–3 distinct operational resolution strategies with financial cost estimates.
* **Web Researcher**: Retrieves external market intelligence, weather alerts, and shipping delays via Tavily Search API.
* **Evaluator Node**: Scores options against weighted multi-criteria matrices and structures the final execution proposal.
* **Execution Node**: Governed by an `interrupt_before=["execution"]` gate requiring explicit Human-in-the-Loop authorization.

### 🔒 5. Zero-Trust Security & Persistent Session Revocation
* **Strict Session Isolation**: Client headers (`X-Clearance-Level`, `X-Assigned-Plants`) are ignored for privilege escalation; no implicit `workspace_default` or `session_default` fallbacks.
* **Cryptographic JWT Claims (`HS256`)**: Production accepts `HS256` only (`RS256`/JWKS deferred; `"none"` prohibited) with strict `exp`, `iss`, `aud`, `sub`, and `jti` checks.
* **Persistent JWT/Session Revocation**: Server-side session and `jti` revocation (PostgreSQL 16 required in production via `SAGE_AUTH_REVOCATION_DB_URL`; SQLite dev-only), periodic WebSocket re-auth (`SAGE_WS_REAUTH_INTERVAL_SECONDS`), and fail-closed behavior on revocation-store outages.
* **Tamper-Evident Audit Ledger**: Operational decisions, approvals, and security events are recorded in an append-only SHA-256 hash-chained ledger (`sage_audit_ledger.sqlite`).

### 🔄 6. Verification & Closed-Loop Learning (Opt-In)
* **Continuous Verification Engine**: Compares post-execution records against expected outcomes to flag divergence.
* **Closed-Loop Outcome Evaluation**: Disabled by default (`SAGE_CLOSED_LOOP_ENABLED=false`, `SAGE_OUTCOME_EVALUATION_ENABLED=false`) until explicit `tenant:workspace:plant` scopes are configured via `SAGE_CLOSED_LOOP_SUBSCRIPTION_SCOPES`.
* **Supervised Autonomy Controls**: Autonomous/agent-initiated writes are disabled by default (`SAGE_AUTONOMOUS_EXECUTION_ENABLED=false`) and backed by kill-switch revocation.

### 🏭 7. 30+ Enterprise Domain Intelligence Subsystems
* **Digital Twin Telemetry Mirror**: Real-time sensor state replication and historical trending.
* **Operational Knowledge Graph**: Enterprise entity relationship mapping and graph traversal.
* **Industrial Domain Ontology**: Standardized asset classifications, hierarchies, and failure modes.
* **Predictive Maintenance Intelligence**: Remaining useful life (RUL) curve estimation.
* **Multimodal Sensor Fusion**: Correlates vibration, thermal, acoustic, and electrical signals.
* **Sustainability Intelligence**: Scope 1 & 2 carbon footprint calculation and green energy modeling.
* **Financial Impact Intelligence**: Deterministic downtime loss calculation and currency normalization.
* **What-If Simulation & Optimization**: Discrete-event scenario perturbation and Pareto-optimal solvers.
* **SOP RAG & Organizational Memory**: Semantic retrieval of corporate SOPs and past incident lessons.
* **Mission Architecture**: Autonomous decomposition of high-level directives into dependency-linked DAGs.

---

## 🗺️ System Architecture

```mermaid
graph TD
    User([Human Operator Console]) <-->|WSS /ws/sage| Cortex[FastAPI Cortex Gateway]
    User <-->|HTTPS REST /api/v3/*| Cortex

    subgraph Security & Governance
        Cortex --> SecHeaders[Security Headers & Size Limiter]
        SecHeaders --> AuthProvider[Zero-Trust JWT / Session Auth]
        AuthProvider --> RBAC_ABAC[RBAC + ABAC Policy Engine]
    end

    subgraph LangGraph Cognitive Network
        RBAC_ABAC --> SecurityNode[Security Agent: DEFCON 1]
        SecurityNode --> Supervisor[Supervisor Agent]
        Supervisor --> Copilot[Strategic Copilot]
        Supervisor --> ObserveDetect[Observe & Detect Agent]
        ObserveDetect --> RiskAgent[Risk Analysis Agent]
        RiskAgent --> StrategyWorker[Strategy Worker Node]
        StrategyWorker --> WebResearcher[Web Researcher Node: Tavily]
        WebResearcher --> EvaluatorNode[Evaluator Agent Node]
        EvaluatorNode --> HITLGate{Human-in-the-Loop Intercept}
    end

    HITLGate -->|Authorized by Manager| ExecNode[Execution Node]
    HITLGate -->|Aborted by Operator| AbortState[Safe State Termination]

    subgraph Deterministic Write Boundary
        ExecNode --> ExecGateway[10-Gate Execution Gateway]
        ExecGateway --> PreImage[Capture Pre-Image Rollback Snapshot]
        PreImage --> DBGateway[Session-Scoped Database Gateway]
        DBGateway --> TargetDB[(Production Database / Cluster)]
    end

    subgraph Closed-Loop Learning
        ExecGateway --> EventBus[Durable Internal Event Bus]
        EventBus --> VerifEngine[Continuous Verification Engine]
        VerifEngine --> OutcomeLearning[Outcome Evaluation Service]
        OutcomeLearning --> DecisionTuning[Recalibrate Confidence Weights]
        DecisionTuning --> MemoryStore[(Organizational Memory)]
    end
```

---

## 🖥️ Obsidian Cyberpunk Command Center (UI)

The frontend is an **Obsidian Cyberpunk Command Center** engineered with Next.js 16, React 19, Tailwind CSS, and Framer Motion:
* **Curated Dark Palette**: `#020202` deep void background with neon cyan (`#00f3ff`) and neon purple (`#b026ff`) accents.
* **Neural Flow Graph**: Interactive **React Flow** network of the 9-node agent topology with live glowing edges and active node telemetry.
* **37 Interactive Modal Consoles**: Dedicated consoles for every domain subsystem (Blast Radius, Sensor Fusion, What-If Simulation, Autonomy Governance, Outcome Learning, Digital Twin, etc.).
* **Framer Motion RBAC Toggle**: Instant switching between Operator and Manager modes with animated sliding highlights.
* **Execution Feed**: Real-time terminal log feed featuring HITL Guardrail Intercept cards, verified rollback requests (supporting honest `ROLLED_BACK` / `PARTIALLY_RECOVERED` / `ROLLBACK_FAILED` outcomes), and multi-modal vision diagnostic results.

---

## 🛠️ Quick Start Guide

### Prerequisites
* **Node.js**: v18.x or v20.x LTS
* **Python**: 3.10+ (Python 3.11 recommended)
* **API Keys**: Groq API Key, Google Gemini API Key, Tavily Search API Key

---

### 1. Backend Setup

1. Navigate to the backend directory:
   ```bash
   cd backend
   ```
2. Create and activate a Python virtual environment:
   ```bash
   python -m venv venv
   # Windows PowerShell:
   .\venv\Scripts\activate
   # macOS/Linux:
   source venv/bin/activate
   ```
3. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
4. Configure your environment variables:
   ```bash
   cp .env.example .env
   # Edit .env and supply your GROQ_API_KEY, GEMINI_API_KEY, and TAVILY_API_KEY
   # Ensure SAGE_ENV=development is set for local development (production defaults to fail-closed)
   ```
5. Launch the FastAPI server:
   ```bash
   python server.py
   ```
   *The server starts at `http://127.0.0.1:8000`.*

---

### 2. Frontend Setup

1. Open a new terminal and navigate to the frontend directory:
   ```bash
   cd frontend
   ```
2. Install npm packages:
   ```bash
   npm install
   ```
3. Start the Next.js development server:
   ```bash
   npm run dev
   ```
   *The command console is available at `http://localhost:3000`.*

---

### OT / Industrial Control Boundary (ISA-95 / IEC 62264, ISA/IEC 62443, NIST SP 800-82 Rev. 3)

| Layer | Responsibility | Status in SageCommand V3 |
|:---|:---|:---|
| **Enterprise / MES-Adjacent Orchestration** | Inventory, supplier orders, production plans, maintenance work orders, incidents, approvals, audit | **Implemented** (relational DBs via SQLAlchemy; PostgreSQL/MySQL/SQLite; SQL Server requires optional `pyodbc`) |
| **Supervisory Governance & Write Boundary** | RBAC/ABAC, persistent JWT/session revocation, two-person approvals, expiry checks, before-image compensation with read-back | **Implemented** (autonomous writes off by default; simulator blocked in production) |
| **OT / Equipment Control (PLC / SCADA / Safety)** | Direct actuator commands, equipment interlocks, OPC UA / Modbus / MQTT protocols, hard real-time safety loops | **Out of Scope / Not Implemented** (must remain on dedicated industrial controllers) |

---

## 🧪 Test Suite & Reproducible CI Verification

Run the complete backend suite from repository root (with `PYTHONPATH` set):

```bash
PYTHONPATH=. pytest -v backend/
```

Historical static counts ("963+ tests") have been superseded by reproducible GitHub Actions CI runs (Python 3.11 & 3.14, SQLite + PostgreSQL 16 service container) with archived JUnit XML artifacts. See [docs/test_reports.md](./docs/test_reports.md) and [docs/uat_signoff.md](./docs/uat_signoff.md) for current verification status and open production blockers.

---

## ⚖️ Intellectual Property & Copyright
Copyright © 2026 Joyab. All rights reserved.

This software, architecture, algorithmic designs, and associated intellectual property are proprietary and confidential. Unauthorized copying, reproduction, distribution, sublicensing, reverse engineering, or commercial exploitation of this codebase, in whole or in part, without explicit prior written authorization is strictly prohibited.
