# Enterprise User Acceptance Testing (UAT) Sign-Off — **TEMPLATE (UNSIGNED)**

> **Project**: SageCommand V3 (Supervised MES-Adjacent Industrial Operations Orchestration Prototype)
> **Document Status**: **TEMPLATE — NOT SIGNED / NOT APPROVED FOR PRODUCTION DEPLOYMENT**
> **Target Environment**: `<To be provisioned — independent customer staging cluster>`
> **Evaluation Date**: `<Pending>`

---

## 1. Important Assurance Notice

Earlier revisions of this file contained illustrative stakeholder names and a placeholder "99.8 / 100 APPROVED" score that were **not backed by signed attestations, independent assessment records, or live plant staging logs**. Those unverified claims have been removed.

SageCommand V3 **must not** be deployed for autonomous OT/plant-control execution. Deployment for supervised enterprise/MES-adjacent workflows requires:

1. Passing CI verification across Python 3.11 and 3.14 (including PostgreSQL 16 service tests).
2. Provisioning an external PostgreSQL 16 HA database for persistent JWT/session revocation.
3. Explicitly keeping `SAGE_SIMULATOR_ENABLED=false` and `SAGE_AUTONOMOUS_EXECUTION_ENABLED=false` in production.
4. Explicit customer database schema mapping (`SAGE_ALLOW_RUNTIME_SCHEMA_DDL=false`).
5. Completed ISA/IEC 62443 zone/conduit security review and NIST SP 800-82 Rev. 3 operational risk assessment.
6. Signed acceptance from named, real customer stakeholders below.

---

## 2. Acceptance Verification Matrix (Pending Customer Staging)

| Category | Verification Scenario | Acceptance Criteria | Evidence Artifact | Sign-Off |
|:---|:---|:---|:---|:---:|
| **Auth & Revocation** | Persistent JWT/session revocation | Logout, suspension, membership revoke block unexpired JWTs & WebSockets across nodes | CI JUnit + staging test log | `PENDING` |
| **Expiry Safety** | Transaction expires before/during approval | Expired tx transitions atomically to `EXPIRED`; never enters write path | Automated regression + staging log | `PENDING` |
| **Live Preconditions** | Machine/line state changes after planning | Live DB check blocks `DECOMMISSIONED` machine / inactive line & unknown state | Automated regression + staging log | `PENDING` |
| **Real Rollback** | Compensating rollback after write | Captured before-images restored and read-back verified; `PARTIALLY_RECOVERED` / `FAILED` honest | Automated regression + staging log | `PENDING` |
| **Durable Audit** | Audit store failure on REAL write | Write does not report clean `SUCCEEDED`; transitions to `FAILED_OR_UNKNOWN` | Automated regression + staging log | `PENDING` |
| **Zero-Row Updates** | Non-existent target or wrong `plant_id` | Returns `404 TARGET_NOT_FOUND`; never reports `max(rowcount, 1)` | Automated regression + staging log | `PENDING` |
| **Simulator Safety** | Production startup with default config | Simulator refuses to start or mutate tables when `SAGE_ENV=production` | Automated regression + staging log | `PENDING` |
| **OT Separation** | Equipment interlocks & PLC safety | Confirmed no PLC/SCADA write path; safety stays on plant controllers | Architecture review | `PENDING` |

---

## 3. Stakeholder Sign-Off (Blank Template)

- **Plant / Operations Lead:** `<Name / Title / Date / Signature — PENDING>`
- **Security Officer (CISO / Delegate):** `<Name / Title / Date / Signature — PENDING>`
- **Architecture / Platform Owner:** `<Name / Title / Date / Signature — PENDING>`

## 4. Deployment Clearance

- **Status:** `NOT GRANTED (PENDING STAGING ACCEPTANCE & EXTERNAL BLOCKERS)`
