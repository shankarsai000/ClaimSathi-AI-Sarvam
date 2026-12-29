# Incident Response & On-Call Runbook (`S5.5` / `G-17`)

## 1. Named Ownership & Rotation
| Role | Primary Owner | Backup Owner | Escalation Channel |
|---|---|---|---|
| **Incident Commander (IC)** | Engineering Lead *(assign name prior to pilot)* | Platform SRE Lead | Pager + Ops Bridge |
| **Database / PITR Owner** | Backend Platform Lead | Engineering Lead | `docs/RUNBOOK_POSTGRES_PITR.md` |
| **Security & Residency Owner** | Security Lead / DPO | Engineering Lead | `docs/runbooks/RUNBOOK_BREACH_RESPONSE.md` |
| **Claims & Pilot Liaison** | Claims Advisor *(external)* | Product Lead | Partner Workspace Channel |

## 2. Alert Response Playbooks
### A. `ClaimSathiApiHighLatencyP95` (`> 300ms`)
1. Inspect `GET /metrics` and trace IDs (`X-Trace-Id`) in structured JSON logs.
2. Check Postgres connection pool saturation and slow queries (`pg_stat_activity`).
3. Verify no synchronous ML inference slipped into HTTP request threads.

### B. `ClaimSathiEvidencePipelineSlowP95` (`> 20s`) / `QueueBacklog` (`> 50`)
1. Check `claimsathi_evidence_queue_depth` gauges across `queued`, `processing`, `failed_retryable`, `dead_letter`.
2. Restart crashed worker processes; verify stale lock reclamation completes cleanly.

### C. `ClaimSathiDeadLetterQueueNonZero` (`> 0`)
1. Query `evidence_jobs` / `outbox_events` where `status = 'dead_letter'`.
2. Inspect `last_error`, fix upstream transient/schema issue, and requeue safely (idempotency keys prevent duplicate verdicts/webhooks).

### D. Ledger Integrity Alert (Nightly Verify Failure)
1. Run `python -m app.ledger.verify` immediately.
2. Escalate directly to **SEV-1** (`docs/runbooks/RUNBOOK_BREACH_RESPONSE.md`) and compare against WORM S3 head anchors.
