# Insurer Adapter Integration Guide (`S5.7` / `S2.6`)

## Option 1 — Zero-Integration One-Click ZIP Bundle (Day 1)
Insurer claims desks can accept ClaimSathi packages with **zero API integration**:
- Endpoint: `GET /api/claims/{claim_id}/export-bundle` (accessible via B2B `/workspace` with org-scoped RBAC).
- Contents:
  1. `ClaimSathi_Dossier_{claim_id}_v{ver}.pdf` — PAdES-signed PDF/A-3B dossier with embedded `/AF` `canonical_claim.json`.
  2. `canonical_claim.json` — deterministic UTF-8 canonical schema (`v1.0`).
  3. `BSA_Sec63_4_Certificate_Pack_{claim_id}_v{ver}.pdf` — printable draft Part A hash table + blank Part B expert block.
  4. `BSA_Sec63_4_Hash_Report_{claim_id}_v{ver}.json` — machine-readable hash attestation matching `evidence_ledger` 1:1.
  5. `manifest.json` — SHA-256 digests of every file + safe plain-text tenant branding metadata.

## Option 2 — Versioned `InsurerAdapter` API & Transactional Outbox
1. **Outbound Submission:** Claim transitions into `outbox_events` inside the same PostgreSQL transaction as the state update (at-least-once delivery with exponential backoff & dead-letter queue).
2. **Idempotency:** Every outbound payload includes `idempotency_key` and canonical `schema_version`.
3. **Signed Status Callbacks:** Insurer updates post to `POST /api/v1/insurer-callbacks/{partner}` signed with `HMAC-SHA256` (`X-ClaimSathi-Signature` + timestamp replay window). Duplicate, out-of-order, and post-terminal callbacks are handled safely and recorded in `audit_logs`.
4. **Human Authority Guarantee:** ClaimSathi transmits structured decision-support signals (`fast_track`, `desk_review`, `field_survey`) with human-readable reason codes — **never** an automated claim decline.
