# SRE Game-Day 01 Report (`S5.5` / `G-17`)

- **Executed (UTC):** `2026-12-25T05:52:04Z`
- **Overall Result:** `PASS`
- **Runbooks Used:** `docs/runbooks/RUNBOOK_PROVIDER_OUTAGE_AND_INDIA_ONLY.md`, `docs/RUNBOOK_POSTGRES_PITR.md`

## Drill A — Primary Provider Outage Failover & `india_only` Egress Guard
- **Status:** `PASS`
- **Recovery Verification Time:** `2.025s` (budget `<= 15s` cold subprocess)
- **Checks:** `redacted_ok=True`, `deterministic_fallback_ok=True`, `india_only_blocked_before_io=True`

## Drill B — Timed PostgreSQL Physical PITR Restore
- **Status:** `PASS`
- **PostgreSQL Version:** `17.10`
- **Measured RTO:** `20.343s` (budget `<= 14400s` / `4h`)
- **Measured RPO:** `0.0s` (budget `<= 900s` / `15m`)
- **WAL Segments Archived:** `4`
- **Total Drill Duration:** `52.024s`

## Sign-Off
- **Automated Verification:** `PASS`
- **Human On-Call Owner Review:** `PENDING_NAMED_OWNER_ASSIGNMENT`
