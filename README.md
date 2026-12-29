# ClaimSathi AI — Multilingual Motor Insurance Claims & Evidence Integrity Platform

> **Voice-First, Multi-Org Motor Insurance Claims Intake, Evidence Integrity & Explainable Decision-Support Platform for India.**  
> Designed for alignment with **IRDAI motor claim safeguards (`< ₹50,000` own-damage digital assessment)**, **BSA, 2023 Section 63(4) draft evidence hash attestation**, and the **DPDP Act, 2023 and the DPDP Rules, 2025**. *(Engineering guidance only — not legal advice; external counsel sign-off required prior to commercial launch.)*

### Quick Navigation
- **Phase 2 Progress (`26/26` prompts, `51/51` work items):** [`phase2_tracker/STATUS.md`](./phase2_tracker/STATUS.md) · [`phase2_tracker/dashboard.html`](./phase2_tracker/dashboard.html)
- **Full Roadmap & Scope:** [`PHASE2_FIX_AND_BUILD_PLAN_README.md`](./PHASE2_FIX_AND_BUILD_PLAN_README.md) · [`docs/SCOPE_NOTE.md`](./docs/SCOPE_NOTE.md) · [`docs/CLAIMS_REGISTER.md`](./docs/CLAIMS_REGISTER.md)
- **Commercial & Insurer Pack (`S5.7`):** [`docs/insurer_pack/README.md`](./docs/insurer_pack/README.md) · [`docs/pricing/UNIT_ECONOMICS.md`](./docs/pricing/UNIT_ECONOMICS.md)
- **Shadow Pilot & SRE Reports:** [`docs/pilot/SHADOW_PILOT_REPORT.md`](./docs/pilot/SHADOW_PILOT_REPORT.md) · [`docs/runbooks/GAME_DAY_01_REPORT.md`](./docs/runbooks/GAME_DAY_01_REPORT.md) · [`docs/SLICE_EVALUATION_REPORT.md`](./docs/SLICE_EVALUATION_REPORT.md)
- **Security & Residency:** [`docs/SECURITY_ARCHITECTURE.md`](./docs/SECURITY_ARCHITECTURE.md) · [`docs/security/PENTEST_TRACKER.md`](./docs/security/PENTEST_TRACKER.md) · [`docs/adr/ADR-001-vision-licences.md`](./docs/adr/ADR-001-vision-licences.md) · [`docs/adr/ADR-002-data-residency.md`](./docs/adr/ADR-002-data-residency.md) · [`docs/adr/ADR-003-esignature.md`](./docs/adr/ADR-003-esignature.md)
- **Sarvam AI Migration Audit & Reports:** [`docs/SARVAM_MIGRATION_AUDIT.md`](./docs/SARVAM_MIGRATION_AUDIT.md) · [`docs/SARVAM_INTEGRATION_ARCHITECTURE.md`](./docs/SARVAM_INTEGRATION_ARCHITECTURE.md) · [`docs/SARVAM_MIGRATION_REPORT.md`](./docs/SARVAM_MIGRATION_REPORT.md) · [`docs/SARVAM_INTEGRATION_TEST_REPORT.md`](./docs/SARVAM_INTEGRATION_TEST_REPORT.md)
- **Demo Accounts & Samples:** [`USER_ACCOUNTS.md`](./USER_ACCOUNTS.md) · [`test_evidence_samples/README.md`](./test_evidence_samples/README.md)

---

## 1. End-to-End Platform Architecture

```mermaid
flowchart LR
    U["Claimant / Garage Filer\n(PWA + /workspace)"] -->|HTTPS + httpOnly Cookie + CSRF| API["FastAPI API Layer\n(RBAC + RLS Context)"]
    P["Inbound 8 kHz Phone\n(G.711 mu-law / A-law WS)"] --> API
    API -->|Originals| S3["Indian-Region WORM S3\n(ap-south-1 Object Lock)"]
    API -->|Atomic Tx| PG["PostgreSQL 17\n(Alembic 0001 -> 0017 | claimsathi_app NOBYPASSRLS)"]
    PG --> W["Async Evidence Workers\n(BSD-3-Clause Vision + Spoof)"]
    W --> S3D["Derived S3 Bucket\n(Overlays / Thumbnails)"]
    API --> L["Append-Only evidence_ledger\n(Hash-Chained + KMS WORM Heads)"]
    API --> D["PAdES-Signed PDF/A-3B\n+ BSA Sec 63(4) Draft Pack"]
    PG --> OB["Transactional Outbox\n(HMAC-SHA256 Webhooks)"]
    OB --> INS["Licensed Insurer\n& Surveyor/Adjuster"]
    API -->|Zero-Integration| ZIP["One-Click ZIP Bundle\n(PDF/A-3B + JSON + Cert + Manifest)"]
```

---

## 2. Capabilities Delivered Across Stages 0–5

### Stage 0 — Truth, Baseline & Governance (`S0.1`–`S0.7`)
- P0 security hotfixes, claims register, scope note, banned-phrase CI gate (`scripts/check_wording.py`), `v1-baseline` git tag, assumptions audit (`A1`–`A11`), risk register, `ADR-001` (vision licences), `ADR-002` (India data residency), automated licence scanner (`scripts/scan_licences.py`), and partner outreach kit.

### Stage 1 — Measurement First (`S1.1`–`S1.7`)
- Versioned golden datasets under `eval/datasets/{voice,evidence,attack,estimate}/` with Pydantic v2 schemas, `DATASHEET.md`, SHA-256 sync verifier (`scripts/sync_eval_datasets.py`), PII guard, and evaluation harness (`eval/run_eval.py`) with hand-computed metric unit tests and PR/nightly CI gates.

### Stage 2 — Backend Foundation (`S2.1`–`S2.10`)
- **PostgreSQL-Only Runtime:** Single Alembic migration chain (`0001_baseline_schema` through `0017_b2b_filer_workspace`) with timed physical PITR restore drill (`scripts/db_restore_drill.py`).
- **Multi-Org Tenancy & RLS:** Non-superuser `claimsathi_app` role (`NOBYPASSRLS`) enforcing strict `organisation_id = current_org_id()` isolation across 7 canonical RBAC roles plus least-privilege B2B `filer` role.
- **WORM Object Storage & Async Workers:** Indian-region (`ap-south-1`) WORM originals bucket separated from derived thumbnails bucket; transactional PostgreSQL job queue (`evidence_jobs`) with crash recovery and dead-letter queues.
- **State Machine & Insurer Adapter:** Explicit 14-state claim state machine, transactional outbox (`outbox_events`), and HMAC-SHA256 signed insurer callback handling.
- **Grounded LLM (Sarvam 105B), PII Redaction & `india_only` Mode:** Single external AI provider — **Sarvam AI** (`saaras:v4` STT, `bulbul:v4-flash` TTS, `sarvam-105b` / `sarvam-105b-conversations` Chat V2, and async Document AI `/doc-ai/v1`). See [`docs/SARVAM_INTEGRATION_ARCHITECTURE.md`](./docs/SARVAM_INTEGRATION_ARCHITECTURE.md) and [`docs/SARVAM_MIGRATION_REPORT.md`](./docs/SARVAM_MIGRATION_REPORT.md). Enforces `source_span`-grounded slot contracts, identifier redaction (`backend/app/privacy/redactor.py`), and fail-closed `india_only` egress guard (`backend/app/privacy/egress_guard.py`) with zero external provider fallback.
- **Auth Hardening & Observability:** Asymmetric JWT + `JWKS` rotation, `httpOnly`/`SameSite` refresh cookies + CSRF double-submit header, hashed OTP challenges, OpenTelemetry tracing, Prometheus metrics (`/metrics`), and per-claim INR cost ledger (`claim_cost_ledger`).

### Stage 3 — Trust Layer (`S3.1`–`S3.11`)
- **Append-Only Hash-Chained Ledger:** PostgreSQL advisory-locked `evidence_ledger`, KMS-signed WORM head anchors, and `python -m app.ledger.verify` tamper/truncation detector.
- **Signed PDF/A-3B & Draft BSA Sec 63(4) Pack:** PAdES-signed archival PDF/A-3B dossier embedding `/AF` `canonical_claim.json`, plus draft BSA 2023 Section 63(4) certificate pack (Part A pre-filled 1:1 from ledger hashes; Part B strictly blank for qualified expert sign-off).
- **Guided Live Capture, Quarantine & Offline Resumable Uploads:** Multi-shot wizard (`wide_with_plate`, `damaged_side`, `close_up`), non-blocking quarantine `REVIEW` workflow, and IndexedDB-backed chunked resumable upload queue.
- **Multi-Modal Binding & Near-Duplicate Search:** ANPR/place/time/device binding plus multi-hash + `pgvector` duplicate detection (`reuse_recall=1.0`, `screen_recall=1.0`, `genuine_false_reject=0.0` on full eval).
- **Statement Integrity & Language Capability Gate:** Exactly **5 enabled languages** across STT, TTS, read-back confirmation, and localized dossier rendering: **`en-IN`, `hi-IN`, `kn-IN`, `te-IN`, `ta-IN`**. Unverified languages (such as `ur-IN`) are blocked cleanly (`HTTP 400` / WebSocket `4400`). Streaming WebSocket STT (`WS /api/v1/voice/stream`) with up to 200 Indian motor custom terms, native read-back confirmation, and 1-click consent withdrawal.

### Stage 4 — Decision Layer (`S4.1`–`S4.9`)
- **Licence-Clean Commercial Vision Stack:** Retired `ultralytics` (`AGPL-3.0`) and non-commercial CarDD weights; deployed BSD-3-Clause `fasterrcnn_mobilenet_v3_large_fpn` + `mobilenet_v3_small` + OpenCV (`Apache-2.0`) with SHA-256 startup verification, multi-angle part-damage deduplication, and `scripts/scan_licences.py --strict-commercial` CI gating (`0` AGPL/CarDD).
- **Deterministic Estimate Engine (`v2.0.0`):** Versioned SQL OEM parts (`809` rows), labour/paint rates, depreciation, consumables, and GST with Hypothesis monotonicity tests and `price_row_id`/`rate_row_id` traceability.
- **Explainable Zero-Auto-Decline Triage & Reviewer Loop:** Versioned `triage_table_v1.yaml` (`R01`–`R10`, `₹45,000` `fast_track` safety ceiling) emitting strictly `fast_track`, `desk_review`, or `field_survey` with reason codes — zero automated decline path. Includes `/reviewer-queue` override UI and PII-scrubbed golden-dataset export loop.
- **Consent-First DigiLocker & Multi-Slice Eval:** OAuth2/PKCE S256 DigiLocker RC/DL pull (ephemeral token discard + XML XXE guard + OCR fallback) and `--slices` fairness margin reporting (`14/14` slices PASS).

### Stage 5 — Pilot & Market Entry (`S5.1`–`S5.7`)
- **Multi-Org B2B Filer Workspace (`/workspace`, `S5.1`):** Self-serve organisation onboarding, staff invites/membership management (`filer` role), safe CSS variable `--brand-accent` white-label branding (blocks raw HTML/CSS & `javascript:` URLs), on-behalf-of-customer OTP consent attributing ledger events to both `filer_user_id` and customer `otp_reference`, and one-click `GET /api/claims/{claim_id}/export-bundle` ZIP (signed PDF/A-3B + `canonical_claim.json` + BSA Sec 63(4) PDF & JSON + SHA-256 `manifest.json`).
- **8 kHz Inbound Phone Channel (`S5.2`):** Pure-Python ITU-T G.711 `mu-law`/`A-law` codecs (`backend/app/telephony/codecs.py`), `POST /api/v1/telephony/inbound`, `WS /api/v1/telephony/media/{call_id}`, shared conversation/read-back/WORM vault, idempotent SMS/WhatsApp live-capture handoff, and `eval/run_eval.py --mode full --slice telephony_8khz` (`slot_f1=1.0000`, `readback_exact_match=1.0000` across all 5 offered languages on G.711 codec fixtures).
- **Shadow Pilot, Security/DPDP, SRE Game-Day, Pricing & Insurer Pack (`S5.3`–`S5.7`):**
  - `scripts/generate_pilot_report.py --verify-gate` & `docs/pilot/SHADOW_PILOT_REPORT.md` (currently running on an explicitly tagged `pre_pilot_synthetic_validation` 105-claim cohort pending live partner MOUs).
  - `docs/security/{PENTEST_TRACKER,DPDP_REVIEW_CHECKLIST,RETENTION_AND_DELETION_SCHEDULE}.md`, `scripts/audit_retention_purge.py`, `docs/runbooks/RUNBOOK_BREACH_RESPONSE.md`, and `docs/templates/VENDOR_AND_CUSTOMER_DPA_TEMPLATE.md`.
  - `monitoring/alerts.yml`, operational runbooks, and live `scripts/run_sre_gameday.py` → `docs/runbooks/GAME_DAY_01_REPORT.md` (Drill A `india_only`+failover `2.025s`, Drill B live PG17 PITR restore **`RTO=20.343s`**, **`RPO=0.0s`**).
  - `docs/pricing/UNIT_ECONOMICS.md` (`59%–91%` positive gross margin in `india_only` mode), `docs/templates/PILOT_ORDER_FORM.md`, and complete 5-document `docs/insurer_pack/`.

---

## 3. Core API Surface

| Area | Key Endpoints |
|---|---|
| **Auth & JWKS** | `POST /api/auth/{register,login,request-otp,refresh,logout}`, `GET /api/auth/{me,vault}`, `GET /.well-known/jwks.json` |
| **Claims, Dossier & Export** | `POST/GET /api/claims/`, `GET/PUT/DELETE /api/claims/{id}`, `POST /api/claims/{id}/report`, `GET /api/claims/{id}/report/{pdf,json,localized}`, `GET /api/claims/{id}/certificate-pack`, `GET /api/claims/{id}/export-bundle`, `POST /api/claims/{id}/consents`, `POST /api/claims/{id}/consents/{cid}/withdraw` |
| **Evidence & Offline Queue** | `POST /api/v1/evidence/{upload-intent,verify,whatsapp-handoff}`, `POST /api/v1/evidence/{id}/confirm`, `GET /api/v1/evidence/jobs/{job_id}`, `POST/HEAD/PATCH/POST /api/v1/evidence/resumable/*`, `GET /api/v1/evidence/quarantine` |
| **Voice & 8 kHz Telephony** | `GET /api/v1/languages`, `POST /api/voice/{transcribe,speak}`, `WS /api/v1/voice/stream`, `POST /api/v1/voice/readback/confirm`, `POST /api/v1/telephony/inbound`, `WS /api/v1/telephony/media/{call_id}`, `GET /api/v1/telephony/calls/{call_id}` |
| **Sarvam Document AI** | `POST /api/claims/{claim_id}/documents/{evidence_id}/extract`, `GET /api/claims/{claim_id}/documents/{evidence_id}/extract` |
| **B2B Filer Workspace** | `POST /api/v1/organisations/onboard`, `GET /api/v1/organisations/{org_id}`, `GET/POST /api/v1/organisations/{org_id}/staff`, `PATCH /api/v1/organisations/{org_id}/memberships/{user_id}`, `PATCH /api/v1/organisations/{org_id}/branding`, `GET /api/v1/organisations/{org_id}/claims`, `POST /api/v1/organisations/{org_id}/claims/on-behalf`, `POST /api/v1/organisations/on-behalf/{claim_id}/verify-otp` |
| **Reviewer & Registries** | `GET /api/v1/reviewer/{queue,metrics}`, `POST /api/v1/reviewer/claims/{id}/override`, `POST /api/v1/reviewer/overrides/export`, `GET/POST /api/v1/registries/digilocker/*` |
| **Insurer Callbacks & Ops** | `POST /api/v1/insurer-callbacks/{partner}`, `GET /metrics`, `GET /api/v1/admin/cost-metrics`, `GET /verify/{report_id}` |

---

## 4. Quick Start & Local Verification

### Backend (PostgreSQL 17 + FastAPI)
```powershell
cd backend
copy .env.example .env    # Configure local/staging credentials (never commit .env)
alembic upgrade head
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8080
```
- OpenAPI docs: `http://127.0.0.1:8080/docs` · Health: `http://127.0.0.1:8080/api/health`

### Frontend (React 18 + TypeScript + Vite)
```powershell
cd frontend
npm install
npm run dev
```
- App routes: `/` (Landing), `/login`, `/dashboard`, `/claims/new`, `/claims/:id`, `/evidence-verify`, `/reviewer-queue`, `/workspace`.

### Verification Gates (CI-Enforced)
```powershell
python scripts/check_wording.py
python scripts/scan_licences.py --strict-commercial
python eval/validate_datasets.py
python scripts/sync_eval_datasets.py --split all --check
python eval/run_eval.py --mode smoke --slices --enforce-gates
python eval/run_eval.py --mode full --slice telephony_8khz
python scripts/generate_pilot_report.py --verify-gate
python scripts/audit_retention_purge.py --offline-fixture --json
```
*(In backend tests, `backend/tests/conftest.py` runs an isolated local PostgreSQL 17 cluster and verifies the full Alembic `0001 -> 0017_b2b_filer_workspace -> base -> 0017` roundtrip automatically.)*

---

## 5. Honest Engineering Status & Open External-Only Exit Gates

All **26 / 26** engineering prompts (`51 / 51` work items) are complete and verified in CI. To maintain zero overclaiming, the following **external-only** go-live gates remain transparently open in [`phase2_tracker/STATUS.md`](./phase2_tracker/STATUS.md) until completed with real external parties (no signatures or field claims have been fabricated):

- **`G0-6`:** `>= 2` signed partner data-sharing MOUs (`docs/PARTNER_OUTREACH_KIT.md`).
- **`G4-4`:** External licensed Claims Advisor sign-off on `triage_table_v1.yaml` (`docs/TRIAGE_SIGNOFF_RECORD.md`).
- **`G5-3`:** `>= 100` real consented partner claims processed in live shadow mode (`docs/pilot/SHADOW_PILOT_PROTOCOL.md`).
- **`G5-4`:** Independent / CERT-In empanelled external penetration test & external legal counsel sign-off (privacy notice, BSA Sec 63(4) draft pack, DPAs, claims register).
- **`G5-5`:** `>= 3` paying or written-committed partner organisations & named human on-call owners.
- **`G5-6`:** First live insurer meeting held with real shadow pilot data.

---

## 6. Pre-Seeded Demo Accounts

| Customer Name | Customer ID | Email | City & Vehicle |
| :--- | :--- | :--- | :--- |
| **Rahul Sharma** | `USR-100001` | `rahul.sharma@claimsathi.in` | Bengaluru · `KA-01-MJ-4412` (Car) |
| **Sai Shankar Reddy** | `USR-100002` | `saishankar.reddy@claimsathi.in` | Hyderabad · `TS-09-EA-9912` (Car) |
| **Ananya Lakshmi Iyer** | `USR-100003` | `ananya.iyer@claimsathi.in` | Chennai · `TN-07-BW-2041` (Bike) |
| **Vikramaditya Deshmukh** | `USR-100004` | `vikram.deshmukh@claimsathi.in` | Pune · `MH-12-RS-8833` (SUV) |

See [`USER_ACCOUNTS.md`](./USER_ACCOUNTS.md) for demo login credentials and OTP details (non-production only).
