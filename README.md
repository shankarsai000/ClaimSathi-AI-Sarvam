# ClaimSathi AI — Sarvam AI Edition

> **A multilingual, voice-first motor insurance claims & evidence-integrity platform for India, powered exclusively by Sarvam AI.**  
> Policyholders report accidents naturally by voice in their own Indian language (web or 8 kHz phone call), while insurers and surveyors receive tamper-evident, hash-chained, reviewer-ready claim dossiers.  
> *Engineering guidance only — designed for alignment with Indian motor claim safeguards (`< ₹50,000` own-damage digital assessment), BSA, 2023 Section 63(4) draft hash attestation, and DPDP Act, 2023 / DPDP Rules, 2025 principles. External counsel sign-off is required prior to commercial launch.*

[![Sarvam AI](https://img.shields.io/badge/AI%20Provider-Sarvam%20AI%20Only-F59E0B)](https://docs.sarvam.ai/)
[![SDK](https://img.shields.io/badge/sarvamai-0.1.52-2563EB)](./backend/requirements.txt)
[![Languages](https://img.shields.io/badge/Languages-5%20Indian%20Languages-10B981)](#supported-indian-languages)
[![Build](https://img.shields.io/badge/Hackathon%20Build-Day%205%20Complete-10B981)](./HACKATHON_PROGRESS.md)

### Quick Links
- **Sarvam Architecture & Contracts:** [`docs/SARVAM_INTEGRATION_ARCHITECTURE.md`](./docs/SARVAM_INTEGRATION_ARCHITECTURE.md) · [`docs/SARVAM_MIGRATION_AUDIT.md`](./docs/SARVAM_MIGRATION_AUDIT.md) · [`docs/SARVAM_MIGRATION_REPORT.md`](./docs/SARVAM_MIGRATION_REPORT.md) · [`docs/SARVAM_INTEGRATION_TEST_REPORT.md`](./docs/SARVAM_INTEGRATION_TEST_REPORT.md)
- **5-Day Build Tracker:** [`HACKATHON_PROGRESS.md`](./HACKATHON_PROGRESS.md)
- **Demo Accounts:** [`USER_ACCOUNTS.md`](./USER_ACCOUNTS.md)
- **Security & Residency:** [`docs/EGRESS_NETWORK_POLICY.md`](./docs/EGRESS_NETWORK_POLICY.md) · [`docs/SECURITY_ARCHITECTURE.md`](./docs/SECURITY_ARCHITECTURE.md) · [`docs/runbooks/RUNBOOK_PROVIDER_OUTAGE_AND_INDIA_ONLY.md`](./docs/runbooks/RUNBOOK_PROVIDER_OUTAGE_AND_INDIA_ONLY.md)

---

Scope and supported claims: [`docs/SCOPE_NOTE.md`](./docs/SCOPE_NOTE.md) · [`docs/CLAIMS_REGISTER.md`](./docs/CLAIMS_REGISTER.md)

## What Problem It Solves (and for Whom)

- **For Policyholders (Two-Wheeler & Four-Wheeler owners):** Filing a motor claim after a stressful accident involves English-heavy forms and complex documentation. ClaimSathi AI lets claimants speak naturally in their own Indian language with empathetic read-back confirmation.
- **For Garages & B2B Filers:** On-behalf-of-customer claim filing with OTP consent and one-click insurer-ready ZIP bundles.
- **For Insurers, Surveyors & Reviewers:** Reduces inconsistent statements, reused/AI-edited damage photos, and slow manual triage with a 5-stage verification pipeline, deterministic estimate math, explainable zero-auto-decline triage, and tamper-evident dossiers.

---

## Sarvam AI Products & Models Used

ClaimSathi AI integrates **4 Sarvam AI products** via the official Python SDK (`sarvamai==0.1.52`) in [`backend/app/integrations/sarvam/`](./backend/app/integrations/sarvam/), with **zero fallback to any other external AI provider**.

| Sarvam Product | Model / Endpoint | Where & Why It Is Used |
|---|---|---|
| **Saaras v4** *(Speech-to-Text)* | `saaras:v4` · REST `/speech-to-text` & Realtime WS `wss://api.sarvam.ai/speech-to-text-realtime/ws` | Transcribes multilingual and code-mixed motor accident statements from web uploads and 8 kHz G.711 (`mulaw`/`alaw`) telephony calls. Injects up to **50 Indian motor-domain keyterms** (vehicle models, insurers, RTO codes, damaged parts) tuned during live API testing. |
| **Bulbul v4 Flash** *(Text-to-Speech)* | `bulbul:v4-flash` · REST `/text-to-speech` | Speaks natural empathetic replies, missing-field questions, and read-back confirmations using verified persona voices (`simran_en_customer`, `ritu_hi_customer_warm`, `chaitra_kn_conversation`, `pooja_te_conversation`, `gokul_ta_narration`). Uses **`24 kHz` WAV** for crisp browser playback and **`8 kHz`** for G.711 telephony. |
| **Sarvam 105B** *(Chat Completions V2)* | `sarvam-105b` & `sarvam-105b-conversations` · `POST /v2/chat/completions` | Powers multilingual conversational reasoning, strict JSON Schema extraction with `source_span` grounding, and allowlisted read-only tool calling (`request_missing_field`, `propose_readback`) after local PII redaction. Never mutates DB state, estimates, or approvals. |
| **Document AI** *(Async Parse & Extract)* | `/doc-ai/v1/job/parse` & `/doc-ai/v1/job/extract` | Asynchronously parses and extracts structured fields from insurance policies, RCs, driving licences, repair estimates, garage invoices, FIRs, and survey reports via the PostgreSQL `evidence_jobs` queue. Outputs are stored as derived JSON (`verified=false`) without overwriting original WORM files or hashes. |

---

## Supported Indian Languages

Strictly gated end-to-end across STT, TTS, Chat V2, read-back confirmation, localized DPDP privacy notices, and dossier rendering (`backend/app/i18n/language_matrix.py`):

| Language | BCP-47 Code | Default `bulbul:v4-flash` Speaker | Code-Mixed Support |
|---|---|---|---|
| **English (India)** | `en-IN` | `simran_en_customer` | Yes |
| **Hindi** | `hi-IN` | `ritu_hi_customer_warm` | Hinglish |
| **Kannada** | `kn-IN` | `chaitra_kn_conversation` | Kanglish |
| **Telugu** | `te-IN` | `pooja_te_conversation` | Tenglish |
| **Tamil** | `ta-IN` | `gokul_ta_narration` | Tanglish |

*(Unverified languages are intentionally disabled via the capability gate until localized privacy notices, dossier UI, and eval gates pass.)*

---

## End-to-End Architecture

```mermaid
flowchart LR
    U["Claimant / Garage Filer\n(React 18 PWA + /workspace)"] -->|HTTPS + httpOnly Cookie + CSRF| API["FastAPI Backend\n(RBAC + PG RLS)"]
    P["Inbound 8 kHz Phone\n(G.711 mu-law / A-law WS)"] --> API
    API --> SEC["ResidencyTransport\n+ SecretStr + Local PII Redactor"]
    SEC --> STT["Sarvam Saaras v4 (STT)"]
    SEC --> TTS["Sarvam Bulbul v4 Flash (TTS)"]
    SEC --> LLM["Sarvam 105B V2 (LLM)"]
    SEC --> DOC["Sarvam Document AI (/doc-ai/v1)"]
    API -->|Originals| S3["WORM S3 Storage\n(ap-south-1 Object Lock)"]
    API -->|Atomic Tx| PG["PostgreSQL 16 (pgvector)\nAlembic 0001 -> 0017"]
    PG --> W["Async Evidence & Doc-AI Workers\n(BSD-3-Clause CV + Spoof)"]
    API --> L["Append-Only evidence_ledger\n(Hash-Chained + KMS Heads)"]
    API --> ZIP["PAdES PDF/A-3B Dossier\n+ Draft BSA Sec 63(4) ZIP"]
```

---

## Security & Privacy By Design

- **Zero API keys or secrets in code:** `SARVAM_API_KEY` is read solely from backend environment variables as a Pydantic `SecretStr` (never exposed in frontend bundles, responses, or logs).
- **Fail-closed egress guard (`backend/app/privacy/egress_guard.py`):** Every `AsyncSarvamAI` HTTP client uses `ResidencyTransport`, enforcing `INDIA_ENDPOINT_ALLOWLIST` before opening any socket.
- **Local PII redaction:** Sensitive identifiers (plates, policies, phones, bank accounts, IFSC, DL) are masked locally before leaving the backend for Sarvam 105B.
- **Guardrails on AI output:** Read-only allowlisted tools only; deterministic estimate engine (`v2.0.0`) computes all financial math; zero-auto-decline triage routes every claim to human review (`fast_track`, `desk_review`, or `field_survey`).
- **Evidence preservation:** Original uploads remain immutable in WORM storage with SHA-256 hashes; Document AI outputs are stored separately as derived unverified artifacts.

---

## How to Run Locally (Step-by-Step)

### Prerequisites
- Python **3.11+**
- Node.js **20+**
- Docker Desktop *(for PostgreSQL 16 with `pgvector`)*
- A Sarvam AI API key *(optional — local dev, migrations, and offline tests run without a key)*

### 1. Clone & Start PostgreSQL
```bash
git clone https://github.com/shankarsai000/ClaimSathi-AI-Sarvam.git
cd ClaimSathi-AI-Sarvam
docker compose up -d postgres
```

### 2. Configure & Start Backend (FastAPI)
```bash
cd backend
cp .env.example .env       # On Windows PowerShell: copy .env.example .env
# Edit backend/.env and set SARVAM_API_KEY=<your-key> (never commit .env)

pip install -r requirements.txt
alembic upgrade head
uvicorn app.main:app --reload --host 127.0.0.1 --port 8080
```
- Swagger API Docs: `http://127.0.0.1:8080/docs`
- Health & Sarvam Readiness: `http://127.0.0.1:8080/api/health`

### 3. Start Local S3 WORM Emulator *(for local image/evidence uploads)*
In a second terminal inside `backend/`:
```bash
python -m tests.local_s3_worm_server --host 127.0.0.1 --port 9000
python -c "from app.storage import get_storage_service; get_storage_service().ensure_buckets_bootstrapped_sync()"
```

### 4. Start Frontend (React 18 + Vite)
In a third terminal:
```bash
cd frontend
npm ci
npm run dev -- --host 127.0.0.1 --port 5173
```
Open **`http://127.0.0.1:5173`**.

*(For local 5-stage CV verification, place your BSD-licensed `.pth` weights under `models/vehicle_detector/`, `models/damage_detector/`, and `models/efficientnet_spoof/` matching `models/MODEL_AND_DATASET_REGISTRY.yaml`.)*

---

## Test Accounts (Dev / Demo Mode)

Sign in at **`http://127.0.0.1:5173/login`** (full list in [`USER_ACCOUNTS.md`](./USER_ACCOUNTS.md); optional dev OTP: `123456`):

| User | Language | Email | Password |
|---|---|---|---|
| Rahul Sharma (`USR-100001`) | Kannada / English (`kn-IN`) | `rahul.sharma@claimsathi.in` | `Rahul@2026` |
| Sai Shankar Reddy (`USR-100002`) | Telugu / English (`te-IN`) | `saishankar.reddy@claimsathi.in` | `Shankar@2026` |
| Ananya Lakshmi Iyer (`USR-100003`) | Tamil / English (`ta-IN`) | `ananya.iyer@claimsathi.in` | `Ananya@2026` |
| Vikramaditya Deshmukh (`USR-100004`) | Hindi (`hi-IN`) | `vikram.deshmukh@claimsathi.in` | `Vikram@2026` |

---

## Verification & Live Test Results

### Offline Verification (No API Key Required)
```bash
cd backend
pytest tests/sarvam -v                              # 25 passed, 0 failed
cd ..
python scripts/check_wording.py                     # PASS: 0 violations
python eval/validate_datasets.py                    # PASS
python eval/run_eval.py --mode smoke --slices --enforce-gates  # PASS (14/14 slices)
cd frontend && npm run build                        # PASS (tsc -b && vite build)
```

### Opt-In Live Sarvam API Verification
```bash
cd backend
RUN_SARVAM_LIVE=1 pytest tests/sarvam_live -v       # bulbul:v4-flash TTS + sarvam-105b Chat V2: 2 passed
RUN_SARVAM_LIVE=1 python test_live_voice_pipeline.py
```

**Live end-to-end TTS → STT → Slot Extraction results:**
- **`kn-IN`:** `KA-01-MJ-4412`, `MG Road, Bengaluru`, `Yesterday`, `car`, `Bumper damaged.` — **`0` missing fields**
- **`te-IN`:** `M02024TS98765`, `Madhapur, Hyderabad`, `Yesterday Evening`, `car`, `Bumper broken / cracked.` — **`0` missing fields**
- **`hi-IN`:** `MOT-2026-MH-33901`, `Kothrud, Pune`, `Yesterday Afternoon`, `car`, `Bumper broken / cracked.` — **`0` missing fields**

**Key bugs caught & fixed during live testing:**
1. **`saaras:v4` keyterms cap:** Live API rejected `100` keyterms with `HTTP 400: At most 50 keyterms are allowed`. Capped keyterms to `50` across REST and realtime streaming.
2. **Browser TTS clarity:** Upgraded web `/api/voice/speak` synthesis from `8 kHz` → **`24 kHz`** WAV (while keeping `8 kHz` for G.711 telephony) and switched to warmer customer-facing personas.

---

## Current Limitations & Known Drawbacks

We are transparent about what works today and where this build still has real engineering limits:

1. **No Dynamic Emotion Control in TTS (`bulbul:v4-flash`):** Sarvam AI's `text_to_speech.convert` API (`sarvamai==0.1.52`) does **not** expose an `emotion` parameter or inline SSML emotion tags. Expressiveness is currently limited to static persona selection (e.g. `ritu_hi_customer_warm`, `simran_en_customer`) and acoustic knobs (`pace`, `pitch`, `loudness`, `temperature`). Warm/expressive personas are available for English and Hindi, while `kn-IN`, `te-IN`, and `ta-IN` currently only offer neutral conversation/narration personas.
2. **Five-Language Scope (Not All 11 Indic Languages Yet):** The platform enforces a five-language evaluation gate (`en-IN`, `hi-IN`, `kn-IN`, `te-IN`, `ta-IN`). Expanding to Bengali, Marathi, Gujarati, Odia, Malayalam, or Punjabi requires dedicated slot-extraction datasets and evaluation runs before enabling them.
3. **Cold-Start Latency on CPU-Only Hosting:** The three local PyTorch vision models (`Faster R-CNN`, `MobileNetV3-Small`, `EfficientNetV2-S`, ~155.8 MB total) run on CPU in the free/small Railway container. The first image verification after a cold restart takes ~20–40 seconds to load weights into memory; subsequent requests reuse cached models. GPU hosting or ONNX quantization is planned for lower latency.
4. **Demo Storage Fallback (Ephemeral Disk When S3 Is Unconfigured):** Production architecture is designed for AWS S3 Object Lock (WORM) in `ap-south-1`. On the hackathon demo container without an attached AWS S3 bucket, Stage 1 falls back to local disk storage (`/app/storage/evidence`, ephemeral across redeploys) via `CLAIMSATHI_ALLOW_LOCAL_EVIDENCE_STORAGE=true`, while still computing full SHA-256 hashes.
5. **Advisory AI Only — Human Reviewer Required:** Neither Sarvam 105B nor Document AI nor the CV models approve or reject claims or finalize payouts. Low-confidence, mismatched, or spoof-flagged evidence routes to `REVIEW` for a human adjuster.
6. **External Registry & Legal Integrations Are Stubbed/Opt-In:** Live DigiLocker/API Setu RC & DL checks require partner credentials (`DIGILOCKER_ENABLED=false` by default). Regulatory wording in this repo indicates engineering design intent (`designed for`), not formal legal or regulatory certification.
7. **Keyterm & Audio Constraints:** `saaras:v4` enforces a hard maximum of 50 keyterms per request; long TTS responses are split on sentence boundaries into <= 500-character chunks; browser playback uses 24 kHz WAV while telephony remains 8 kHz G.711 (mu-law / A-law).
8. **Synthetic Demo Data:** Pre-seeded accounts and claims are synthetic test data for hackathon evaluation only. No real policyholder evidence is transmitted during demo runs.

---

## Key API Endpoints

| Area | Endpoints |
|---|---|
| **Health & Languages** | `GET /api/health`, `GET /api/v1/languages` |
| **Voice & 8 kHz Telephony** | `POST /api/voice/{transcribe,speak}`, `POST /api/v1/voice/{converse,extract-slots,readback/confirm}`, `WS /api/v1/voice/stream`, `POST /api/v1/telephony/inbound`, `WS /api/v1/telephony/media/{call_id}` |
| **Sarvam Document AI** | `POST /api/claims/{claim_id}/documents/{evidence_id}/extract`, `GET /api/claims/{claim_id}/documents/{evidence_id}/extract` |
| **Evidence & Verification** | `POST /api/v1/evidence/{upload-intent,verify,whatsapp-handoff}`, `POST /api/v1/evidence/{id}/confirm`, `GET /api/v1/evidence/jobs/{job_id}` |
| **Claims, Dossier & Export** | `POST/GET /api/claims/`, `POST /api/claims/{id}/report`, `GET /api/claims/{id}/report/{pdf,json,localized}`, `GET /api/claims/{id}/export-bundle` |
| **Reviewer & B2B Workspace** | `GET /api/v1/reviewer/{queue,metrics}`, `POST /api/v1/reviewer/claims/{id}/override`, `POST /api/v1/organisations/onboard`, `POST /api/v1/organisations/{org_id}/claims/on-behalf` |
