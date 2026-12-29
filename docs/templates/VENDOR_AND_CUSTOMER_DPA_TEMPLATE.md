# Vendor & Customer Data Processing Agreement (DPA) Template (`S5.4`)

> **DRAFT TEMPLATE — REQUIRES QUALIFIED INDIAN LEGAL COUNSEL REVIEW BEFORE EXECUTION.**

## 1. Parties & Role Definitions
- **Data Fiduciary:** Partner Insurer / Garage / Fleet / Agent Organisation (`org_id`)
- **Data Processor:** ClaimSathi AI Platform Operator
- **Sub-Processors Covered:**
  1. **Indian Cloud Infrastructure Host** (`ap-south-1` Mumbai / `ap-south-2` Hyderabad — PostgreSQL & WORM S3 Object Storage).
  2. **Speech-to-Text / Text-to-Speech Provider** (Gnani Prisma v3.0 / Timbre v2.5 — VPC/India-region hosting per `docs/adr/ADR-002-data-residency.md`).
  3. **Reasoning LLM Provider** (standard mode: PII-redacted outbound payloads only; `india_only` mode: fails closed unless Indian-region contractually pinned endpoint is configured).

## 2. Mandatory Technical & Organizational Measures
- **No-Training Guarantee:** Sub-processors MUST NOT retain or use claimant audio, photos, transcripts, or dossiers to train foundation models.
- **Data Minimization:** Phone numbers, emails, PAN, Aadhaar, and plate identifiers are redacted prior to external LLM extraction where applicable.
- **Encryption & Integrity:** TLS 1.3 in transit, AES-256 at rest, WORM S3 Object Lock on originals, hash-chained `evidence_ledger`, and PAdES cryptographic signature on PDF/A-3B dossiers.
- **Residency Mode:** Organisations flagged `processing_mode = 'india_only'` restrict external egress strictly to approved Indian endpoints.
- **Audit & Breach Cooperation:** Notify Data Fiduciary promptly upon confirmed security incident affecting processed personal data; preserve audit logs for 365 days minimum.

## 3. Execution Sign-Off Placeholders
- **Data Fiduciary Authorized Signatory:** `PENDING_SIGNATURE` · Date: `PENDING`
- **Data Processor Authorized Signatory:** `PENDING_SIGNATURE` · Date: `PENDING`
- **Legal Counsel Review:** `PENDING_EXTERNAL_LEGAL_COUNSEL_SIGNOFF`
