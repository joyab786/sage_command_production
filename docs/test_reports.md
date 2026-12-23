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

## 2. Latest Verified CI Run (`fix/industrial-execution-safety`)

- **Branch:** `fix/industrial-execution-safety` (`8859d84b4e3f1e493b7e27409f2ca006bed3375a`)
- **CI Run:** https://github.com/joyab786/sage_command_production/actions/runs/51360435061 (`success` on first run)
- **Python 3.11.18** (`auth-revocation-py-3.11`, job `158678986095`, artifact `17674667343`, SHA-256 `a439df4dff3cb772fcefb8a7e216c2209e75636043d2be66735c9c8b0fbce59a`):
  - `junit-auth-p1.xml`: `22` passed, `0` fail, `0` error, `0` skip (`1` module, SQLite + PostgreSQL 16)
  - `junit-auth-e2e.xml`: `11` passed, `0` fail, `0` error, `0` skip (`1` module, SQLite + PostgreSQL 16)
  - `junit-required-6.xml`: `210` passed, `0` fail, `0` error, `0` skip (`6` modules)
  - `junit-industrial-safety.xml`: `38` passed, `0` fail, `0` error, `0` skip (`1` module — `test_01`–`test_26` + subtests)
  - `junit-full-backend.xml`: `2,813` passed, `0` fail, `0` error, `0` skip (`51` modules)
- **Python 3.14.11** (`auth-revocation-py-3.14`, job `158678985693`, artifact `17674383175`, SHA-256 `e03ddaea2bb270fb4174825475df50eb9defebfe5e565b7eeb0d371f3986d20d`):
  - `junit-auth-p1.xml`: `22` passed, `0` fail, `0` error, `0` skip (`1` module, SQLite + PostgreSQL 16)
  - `junit-auth-e2e.xml`: `11` passed, `0` fail, `0` error, `0` skip (`1` module, SQLite + PostgreSQL 16)
  - `junit-required-6.xml`: `210` passed, `0` fail, `0` error, `0` skip (`6` modules)
  - `junit-industrial-safety.xml`: `38` passed, `0` fail, `0` error, `0` skip (`1` module)
  - `junit-full-backend.xml`: `2,813` passed, `0` fail, `0` error, `0` skip (`51` modules)

### Prior Milestone Baseline (`feat/auth-revocation`)

- **Branch:** `feat/auth-revocation` (`1c763bac3d0206542f1b4b360e33b43c33e55729`)
- **CI Run:** https://github.com/joyab786/sage_command_production/actions/runs/51341060297
- **Python 3.11.18 & 3.14.11:** `junit-auth-p1.xml` 22/22, `junit-auth-e2e.xml` 11/11, `junit-required-6.xml` 210/210, `junit-full-backend.xml` 2,775/2,775 (50 modules), 0 fail/error/skip.

---

## 3. What Automated Tests Do **Not** Prove

- Passing unit/integration tests on SQLite and ephemeral PostgreSQL CI containers **do not** certify readiness for autonomous OT/factory equipment control.
- Real customer ERP/MES schema integration, external PostgreSQL HA failover, colocation of transaction and operational tables, `DELETE` compensation, `RS256`/JWKS, pinned dependencies, ISA/IEC 62443 security assessment, and signed stakeholder UAT remain required prior to production deployment.
