# PostgreSQL Point-In-Time Recovery (PITR) & Alembic Operations Runbook (`S2.1` / `G-07`)

- **Owner:** ClaimSathi AI Platform & Database Engineering
- **Architecture Reference:** `ADR-002` (Indian Data Residency `ap-south-1` Mumbai primary / `ap-south-2` Hyderabad DR backup)
- **Recovery Objectives:** **`RTO <= 4 hours (14,400 s)`** · **`RPO <= 15 minutes (900 s)`**

---

## 1. Latest Timed Verification Drill Record

Executed automatically via [`scripts/db_restore_drill.py`](../scripts/db_restore_drill.py) using real physical `pg_basebackup` + WAL archiving + `recovery.signal` replay:

| Metric | Observed Result | Stage 2 SLA / Target |
|---|---|---|
| **Executed At (UTC)** | `2026-12-06T15:30:33Z` | Monthly drill required (`S5.5`) |
| **PostgreSQL Version** | `17.10` (`timezone = UTC`) | PostgreSQL `16+` |
| **Recovery Target Timestamp** | `2026-12-06 15:30:04.824404+00` | Exact point before accidental `DELETE` |
| **WAL Segments Archived & Replayed** | `4` segments | Continuous WAL archive (`wal_level=replica`) |
| **Data Verified After Restore** | `CS-PITR-KEEP-001` (pre-backup) + `CS-PITR-RECOVER-002` (post-backup WAL) | 0 committed pre-incident claim loss |
| **Measured RTO** | **`27.988 s`** (`< 0.5 min`) | `<= 4 hours (14,400 s)` |
| **Measured RPO** | **`0.0 s`** (exact WAL boundary before fault) | `<= 15 minutes (900 s)` |
| **Drill Exit Status** | **`PASS`** | Required `exit 0` |

---

## 2. Production Indian-Region PITR Architecture (`ADR-002`)

1. **Primary Database (`ap-south-1`, Mumbai):**
   - Managed PostgreSQL (`16+`) with `timezone = UTC`, TLS enforced (`db_ssl_mode` never `disable` in production), `wal_level = replica`, and continuous WAL archiving (`archive_timeout <= 60s`–`300s`) into KMS-encrypted object storage inside `ap-south-1`.
2. **Cross-Region Disaster Recovery (`ap-south-2`, Hyderabad):**
   - Encrypted automated base snapshots and WAL archive replication inside `ap-south-2` exclusively (no non-India copies).
3. **Zero Dual-Database Drift (`S2.1`):**
   - SQLite (`aiosqlite` / `sqlite3` / `claimsathi.db`) is retired from runtime and tests and blocked at startup by `Settings.validate_postgres_database_url()`.
   - All DDL and RLS changes go exclusively through the single Alembic chain in `backend/alembic/versions/` (`0001_baseline_schema` -> `0002_rls_zero_bypass`).

---

## 3. Step-by-Step Incident PITR Procedure

1. **Freeze Writes & Identify Last Good UTC Timestamp:**
   - Put API workers in read-only/maintenance mode or scale write workers to `0`.
   - Inspect `audit_logs` / incident telemetry to pinpoint `recovery_target_time` (ISO-8601 UTC immediately prior to accidental DDL/DML or data corruption).
2. **Provision Clean Target Instance in `ap-south-1` (or `ap-south-2` failover):**
   - Never restore destructively over the corrupted primary volume until verification completes.
   - Restore the latest verified base backup prior to `recovery_target_time`.
3. **Configure Recovery Signal (`postgresql.conf` + `recovery.signal`):**
   - Configure `restore_command` pointing to the immutable WAL archive bucket.
   - Set `recovery_target_time = '<YYYY-MM-DD HH:MM:SS.microsec+00>'`, `recovery_target_inclusive = true`, and `recovery_target_action = 'promote'`.
4. **Verify Integrity Before Switching Traffic:**
   - Confirm `SELECT pg_is_in_recovery();` returns `false`.
   - Confirm `SHOW TIME ZONE;` returns `UTC`.
   - Confirm `SELECT version_num FROM alembic_version;` matches expected release head.
   - Run FK constraint validation and sample tenant RLS smoke queries before swapping `DATABASE_URL` and resuming workers.

---

## 4. Re-Running the Automated Restore Drill Locally

```powershell
& "backend/venv/Scripts/python.exe" scripts/db_restore_drill.py
```

And verify Alembic forward/rollback roundtrip locally with:

```powershell
Push-Location backend
& "venv/Scripts/alembic.exe" upgrade head
& "venv/Scripts/alembic.exe" downgrade base
& "venv/Scripts/alembic.exe" upgrade head
Pop-Location
```
