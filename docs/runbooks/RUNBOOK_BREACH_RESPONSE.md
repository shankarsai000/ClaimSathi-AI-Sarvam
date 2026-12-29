# Personal Data Breach Response Runbook (`S5.4` / `G-04`)

> **Owner:** Incident Commander (Security Lead) & Data Protection Officer (DPO) — *named individuals assigned prior to live partner claim #1*.  
> **Disclaimer:** Engineering operational checklist designed for alignment with the DPDP Act, 2023 and the DPDP Rules, 2025 and CERT-In incident reporting practices. Subject to external legal counsel sign-off.

## 1. Severity Classification
| Level | Example Trigger | Target Response | Notification Escalation |
|---|---|---|---|
| **SEV-1** | Confirmed unauthorized PII/media exposure, RLS bypass, stolen signing key, cross-org data leak | `<= 15 min` ack, `<= 1 hr` containment | Incident Commander + DPO + Legal Counsel immediately; CERT-In / Data Protection Board per counsel guidance |
| **SEV-2** | Suspected credential leakage, elevated `india_only` egress block spike, compromised staff account | `<= 30 min` ack, `<= 2 hr` containment | Incident Commander + Affected `org_admin` |
| **SEV-3** | Non-PII availability degradation, isolated failed worker job | `<= 2 hr` ack | Engineering On-Call |

## 2. Containment & Forensic Preservation Steps (First 60 Minutes)
1. **Isolate:** Revoke compromised refresh token families, rotate affected JWT signing keys (`JWKS` kid rotation), suspend impacted `memberships` row (`PATCH /api/v1/organisations/{org_id}/memberships/{user_id}` with `status='suspended'`).
2. **Preserve Evidence:** Snapshot `audit_logs`, `evidence_ledger`, and WORM head anchors (`python -m app.ledger.verify`). **Do NOT wipe or truncate audit tables.**
3. **Scope Assessment:** Query impacted `organisation_id`, `claim_id`, PII categories, and date range using read-only forensic credentials.
4. **Notification Workflow (Counsel-Reviewed):** Prepare plain-language notice for affected policyholders, partner `org_admin`s, CERT-In, and the Data Protection Board (exact statutory timelines confirmed by legal counsel).
5. **Post-Incident Review:** Publish blameless RCA within 5 business days and add regression test to `.github/workflows/ci.yml`.
