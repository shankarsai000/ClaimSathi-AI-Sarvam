# ClaimSathi AI — Sarvam AI Migration Audit

**Baseline Commit:** `27d61acbbf00966d7f985d863409cfb485c26dd1` (`main`)
**Files Inspected (Recursive Non-Binary Scan):** `330` files (`86` matched provider/OCR keywords across `856` lines)
**Target Architecture:** Sarvam AI as the **sole** external AI provider (`saaras:v4`, `bulbul:v4-flash`, `sarvam-105b` / `sarvam-105b-conversations`, Document AI `/doc-ai/v1`).

---

## 1. Baseline Status (Before Edits)

- **Git status:** Clean working tree on `main` at `27d61ac`.
- **Python runtime:** Project virtual environment `Python 3.11.9`.
- **Frontend build (`npm run build`):** Initially failed because `node_modules` was not installed in this clone (`'tsc' is not recognized`). After `npm ci`, production build passes (`exit 0`).
- **Unscoped `pytest -q`:** Cancelled after >300s hang in this environment (MinIO port `9000` is not running locally; PostgreSQL port `5432` is running). Scoped CI regression & new Sarvam tests are reported in `docs/SARVAM_INTEGRATION_TEST_REPORT.md`.
- **Baseline Quality Gates:**
  - `scripts/check_wording.py` → `EXIT=0`
  - `scripts/scan_licences.py --strict-commercial` → `EXIT=1` (pre-existing Windows CRLF SHA-256 mismatch on `models/efficientnet_spoof/spoof_config.json` and `models/voice_llm/Modelfile`; untouched)
  - `eval/validate_datasets.py` → `EXIT=0`
  - `eval/run_eval.py --mode smoke --slices --enforce-gates` → `EXIT=0` (`slot_micro_f1=0.7534`, `exact_match=0.9091`, `injection_leaks=0`, 14 slices passed)
  - `eval/run_eval.py --mode full --slice telephony_8khz` → `EXIT=1` (pre-existing missing gitignored weights `models/vehicle_detector/vehicle_fasterrcnn_mbv3_coco.pth`)
  - `scripts/generate_pilot_report.py --verify-gate` → `EXIT=0`
  - `scripts/audit_retention_purge.py --offline-fixture --json` → `EXIT=0`

---

## 2. External AI Provider Inventory

| Existing provider | File location | Function/module | Current API/model | Dependency | API key variable | Replacement | Migration status | Tests |
|---|---|---|---|---|---|---|---|---|
| Gnani.ai (Prisma STT) | `backend/app/providers/transcription.py` | `GnaniPrismaProvider` | `https://api.vachana.ai/stt/v3` (`prisma-v3.0`, `prisma-v2.5`) | `httpx` | `GNANI_API_KEY_ID` | Sarvam Saaras v4 (`saaras:v4`) via `SarvamTranscriptionProvider` | Completed | `tests/sarvam/test_sarvam_integrations.py`, `tests/test_voice.py`, `tests/test_voice_statement_and_consent.py` |
| Gnani.ai (Custom Terms) | `backend/app/providers/custom_terms.py` | `get_gnani_custom_terms` | Prisma v3.0 `custom_terms` payload | stdlib | — | Renamed `get_custom_terms`, passed as Sarvam `keyterms` | Completed | `tests/test_voice_statement_and_consent.py` |
| Gnani.ai (Timbre TTS) | `backend/app/providers/speech.py` | `GnaniTimbreProvider`, `GNANI_TIMBRE_V3_ALLOWED_TAGS` | `https://api.vachana.ai/api/v1/tts/inference` (`timbre-v2.5`, `timbre-v3.0`) | `httpx` | `GNANI_API_KEY_ID` | Sarvam Bulbul v4 Flash (`bulbul:v4-flash`) via `SarvamSpeechProvider` + plain-text `strip_audio_tags` | Completed | `tests/sarvam/test_sarvam_integrations.py`, `tests/test_voice.py` |
| Groq (Whisper STT Failover) | `backend/app/providers/transcription.py` | `transcribe_via_groq_whisper` | `https://api.groq.com/openai/v1/audio/transcriptions` (`whisper-large-v3-turbo`) | `httpx` | `LLM_API_KEY` | Removed (no external fallback) | Completed | `tests/test_voice.py::test_transcribe_sarvam_402_has_no_alternative_stt_failover` |
| Google Gemini (LLM) | `backend/app/providers/conversation.py` | `_call_gemini_reasoning` | `generativelanguage.googleapis.com/v1beta` (`gemini-flash-lite-latest`, etc.) | `httpx` | `GEMINI_API_KEY` | Sarvam 105B V2 (`sarvam-105b-conversations`) via `SarvamChat` | Completed | `tests/sarvam/test_sarvam_integrations.py`, `tests/test_voice.py`, `tests/test_outbound_redaction_and_india_mode.py` |
| Google Gemini (Vision ANPR) | `backend/app/evidence/vehicle_identity.py` | `extract_plate_from_image_pixels` | `generativelanguage.googleapis.com/v1beta` inline image | `httpx` | `GEMINI_API_KEY` | Removed external Gemini Vision call; local Tesseract OCR & metadata regex preserved | Completed | Existing binding/duplicate tests |
| Groq / OpenAI-compatible LLM | `backend/app/providers/conversation.py` | `_call_generic_llm_reasoning` | `LLM_API_URL` (`api.groq.com/openai/v1/chat/completions`) | `httpx` | `LLM_API_KEY` | Removed (no external fallback) | Completed | `tests/test_outbound_redaction_and_india_mode.py` |
| Local Ollama LLM Fallback | `backend/app/providers/conversation.py` | `_call_ollama_reasoning` | `http://localhost:11434/api/chat` (`qwen2.5:1.5b`) | `httpx` | — | Removed from production fallback chain (deterministic rules remain when Sarvam unavailable) | Completed | `tests/test_voice.py::test_converse_deterministic_when_sarvam_unconfigured` |
| Multiple (Egress Allowlist) | `backend/app/config.py`, `backend/app/privacy/egress_guard.py` | `Settings.india_endpoint_allowlist` | `vachana.ai`, `ollama`, `asia-south1-aiplatform.googleapis.com` | `pydantic-settings` | `GEMINI_*`, `GNANI_*`, `OLLAMA_*`, `LLM_*` | `api.sarvam.ai`, `*.sarvam.ai`, `SARVAM_API_KEY` (`SecretStr`) | Completed | `tests/sarvam/test_sarvam_integrations.py`, `tests/test_outbound_redaction_and_india_mode.py` |
| Multiple (Cost & Eval) | `backend/app/observability/cost_ledger.py`, `eval/harness/provider_pricing.yaml`, `eval/harness/runner.py`, `eval/run_eval.py` | `DEFAULT_STAGE_PRICING_INR`, `evaluate_voice_gemini` | Legacy pricing & `--include-gemini` | `PyYAML` | `GEMINI_API_KEY` | Sarvam pricing placeholders (TBD) & `--include-sarvam` | Completed | `tests/test_eval_metrics.py`, `tests/test_observability_cost_and_load.py` |
| Legacy CI & Scripts | `.github/workflows/ci.yml`, `.github/workflows/nightly.yml`, `scripts/measure_v1_baseline.py`, `scripts/run_sre_gameday.py`, `backend/test_live_voice_pipeline.py` | Workflows & scripts | `GEMINI_API_KEY`, `LLM_API_KEY`, Gnani live script | GitHub Actions / Python | `GEMINI_API_KEY`, `LLM_API_KEY` | `SARVAM_API_KEY` (opt-in only) & Sarvam live script | Completed | Manual opt-in (`RUN_SARVAM_LIVE=1`) |
| Frontend Branding & Types | `frontend/src/components/ProviderBadge.tsx`, `frontend/src/pages/NewClaim.tsx`, `ClaimDetail.tsx`, `frontend/src/landing/*`, `frontend/src/types.ts`, `api.ts`, `utils/*` | UI labels & TS types | Gnani/Prisma/Timbre/Gemini copy & `gnani_*` health fields | React / TS | None exposed | Sarvam AI copy & `sarvam_*` health fields (`applied_audio_tags` + deprecated `applied_gnani_tags` alias) | Completed | `npm run build` (`tsc -b && vite build`) |

### Non-Provider Components Preserved (Do NOT Remove)
- **BSD-licensed CV architecture:** Faster R-CNN, MobileNet, OpenCV image preprocessing, spoof detection, image hashing/near-duplicates (`backend/app/evidence/`).
- **Deterministic claim engine:** Cost estimation, triage rules, 14-state claim lifecycle, read-back confirmation, deterministic slot extraction (`extract_claim_fields`).
- **Evidence integrity & security:** SHA-256 hashing, WORM S3 Object Lock, KMS-signed append-only ledger, PostgreSQL RLS, RBAC, asymmetric Ed25519 JWTs, PII redaction (`RedactionSession`), fail-closed `india_only` egress guard.
- **Local OCR & DigiLocker:** Best-effort local `pytesseract` OCR (`vehicle_identity.py`, `integrations/digilocker.py`), DigiLocker OAuth2/PKCE XML verification.
- **Historical/registry artifacts:** `models/voice_llm/Modelfile` (untouched to avoid breaking `scan_licences.py` SHA-256 registry), `evidence_engine.py` software-detection list (`"OpenAI"`, `"DALL-E"`, etc. — detects AI-generated images, not an API client), `phase2_tracker/*` (historical audit records).

---

## 3. Provider Dependency Graph

```mermaid
flowchart LR
    subgraph Features["ClaimSathi AI Features"]
        F_STT["Voice Upload & 8kHz Telephony STT"]
        F_TTS["Assistant Speech & Read-Back TTS"]
        F_LLM["Multilingual Turn Reasoning & Slot Extraction"]
        F_DOC["Policy, RC, DL, Invoice, FIR & Survey Extraction"]
        F_CV["Damage Detection, Spoof & Duplicate Screening"]
        F_EST["Deterministic Claim Estimation & Ledger"]
    end

    subgraph External["External AI Provider (Single)"]
        S_STT["Sarvam Saaras v4 (saaras:v4)"]
        S_TTS["Sarvam Bulbul v4 Flash (bulbul:v4-flash)"]
        S_LLM["Sarvam 105B V2 (sarvam-105b-conversations / sarvam-105b)"]
        S_DOC["Sarvam Document AI (/doc-ai/v1/job/parse|extract)"]
    end

    subgraph Local["Local / First-Party Infrastructure"]
        L_DET["Deterministic Cognitive & Slot Rules"]
        L_CV["Torchvision / OpenCV / Tesseract OCR"]
        L_SEC["ResidencyTransport + RedactionSession + WORM S3 + PG RLS"]
    end

    F_STT --> S_STT
    F_TTS --> S_TTS
    F_LLM --> S_LLM
    F_LLM -. "unconfigured/outage" .-> L_DET
    F_DOC --> S_DOC
    F_CV --> L_CV
    F_EST --> L_SEC
    S_STT --> L_SEC
    S_TTS --> L_SEC
    S_LLM --> L_SEC
    S_DOC --> L_SEC
```
