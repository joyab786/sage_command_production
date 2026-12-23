# SageCommand V3 — Reproducible Test Verification Report

> **Assurance Policy:** Only independently executed CI runs with archived JUnit XML artifacts are cited here. Earlier static estimates ("963+ tests", "100% enterprise readiness") have been retired.

---

## 1. How to Reproduce

From the repository root:

```bash
PYTHONPATH=. pytest -v backend/
```

GitHub Actions executes this matrix on both **Python 3.11** and **Python 3.14** with a **PostgreSQL 16** service container (`.github/workflows/auth-revocation-p1.yml`), uploading raw logs, `pip freeze`, Python version files, and JUnit XML artifacts for every run.

---

## 2. Verified Baseline Run (Prior to Industrial Safety Remediation Branch)

- **Branch:** `feat/auth-revocation` (`1c763bac3d0206542f1b4b360e33b43c33e55729`)
- **CI Run:** `https://github.com/joyab786/sage_command_production/actions/runs/51341060297`
- **Python 3.11.18 & 3.14.11:**
  - `junit-auth-p1.xml`: 22/22 passed (11 SQLite + 11 PostgreSQL 16), 0 fail/error/skip
  - `junit-auth-e2e.xml`: 11/11 passed, 0 fail/error/skip
  - `junit-required-6.xml`: 172 passed + 38 subtests (210 JUnit testcases), 0 fail/error/skip
  - `junit-full-backend.xml`: 2,683 passed + 92 subtests (2,775 JUnit testcases, 50 modules), 0 fail/error/skip

Results for the `fix/industrial-execution-safety` branch (including the new industrial execution safety regression suite) are produced by its GitHub Actions workflow run upon push.

---

## 3. What Automated Tests Do **Not** Prove

- Passing unit/integration tests on SQLite and ephemeral PostgreSQL CI containers **do not** certify readiness for autonomous OT/factory equipment control.
- Real customer ERP/MES schema integration, external PostgreSQL HA failover, ISA/IEC 62443 security assessment, and signed stakeholder UAT remain required prior to production deployment.
