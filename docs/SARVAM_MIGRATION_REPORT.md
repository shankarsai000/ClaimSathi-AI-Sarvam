# ClaimSathi AI — Sarvam AI Migration Report

**Migration Baseline Commit:** `27d61ac` (`main`)
**Single External AI Provider:** Sarvam AI (`sarvamai==0.1.52`)
**Live API Status:** Implementation complete; live API tests skipped pending owner-supplied `SARVAM_API_KEY` (`RUN_SARVAM_LIVE=1`).

---

## 1. Summary of Changes

### Removed External AI Providers & Fallbacks
- **Gnani.ai:** Removed `GnaniPrismaProvider`, `GnaniTimbreProvider`, `GNANI_TIMBRE_V3_ALLOWED_TAGS`, Gnani tag helpers, `GNANI_*` settings/env vars, and `api.vachana.ai` from `INDIA_ENDPOINT_ALLOWLIST`.
- **Google Gemini:** Removed `_call_gemini_reasoning`, Gemini model fallback chain, Gemini Vision ANPR pixel call in `evidence/vehicle_identity.py`, `GEMINI_*` settings/env vars, `generativelanguage.googleapis.com`, and `--include-gemini` eval flags.
- **Groq / OpenAI-compatible LLMs & Whisper:** Removed `_call_generic_llm_reasoning`, `transcribe_via_groq_whisper` STT failover, and `LLM_API_*` settings/env vars.
- **Ollama LLM Fallback:** Removed `_call_ollama_reasoning` and `OLLAMA_*` settings from production routing (deterministic rule-based engine remains for non-model resilience).

### Added Sarvam AI Integration (`backend/app/integrations/sarvam/`)
- `config.py`: `SarvamConfig`, `SARVAM_API_KEY` (`SecretStr`), 5-language verified `bulbul:v4-flash` speaker registry.
- `client.py`: Lazy `AsyncSarvamAI` singleton injected with `ResidencyTransport` (`create_residency_async_client`).
- `errors.py` & `retry.py`: Sanitized exception mapping (`to_http_exception`) and bounded exponential backoff retry.
- `schemas.py`: Typed Pydantic contracts for STT events, TTS output, Chat V2 responses, tool proposals, and Document AI job states.
- `stt.py`: `SarvamSaarasSTT` (`saaras:v4`) batch REST `transcribe()` + `stream_session()` realtime WebSocket wrapper supporting native 8 kHz `mulaw`/`alaw`/`linear16`.
- `tts.py`: `SarvamBulbulTTS` (`bulbul:v4-flash`) with sentence-boundary chunking, base64 decoding, WAV concatenation, and plain-text tag stripping.
- `llm.py` & `tools.py`: `SarvamChat` V2 (`sarvam-105b` / `sarvam-105b-conversations`) with strict JSON Schema validation and allowlisted tool registry (`request_missing_field`, `propose_readback`).
- `document_ai.py`: `SarvamDocumentAI` wrappers for `/doc-ai/v1/job/{parse,extract,{id}/status,{id}/results}`.
- `health.py`: Non-network capability status wired into `GET /api/health`.

### Document AI Workflow (Zero Schema Migration)
- `backend/app/documents/sarvam_extraction.py`: Per-type Pydantic extraction schemas (`insurance_policy`, `vehicle_rc`, `driving_licence`, `repair_estimate`, `garage_invoice`, `fir_document`, `survey_report`, `supporting_document`). All outputs are stored as derived JSON artifacts (`verified=False`) in the derived S3 bucket; WORM originals, SHA-256 hashes, timestamps, and chain-of-custody records are never modified.
- `backend/app/routes/documents.py`: `POST /api/claims/{claim_id}/documents/{evidence_id}/extract` and `GET ...` backed by existing `evidence_jobs` queue with explicit consent & egress enforcement.
- `backend/app/workers/evidence_worker.py` & `queue.py`: Added `job_kind == "sarvam_doc_ai"` dispatch and `get_job_by_idempotency_key()`.

### Preserved Subsystems
- BSD-licensed computer-vision pipeline (Faster R-CNN, MobileNet, OpenCV, spoof detection, image hashing/near-duplicates).
- Local `pytesseract` OCR and DigiLocker OAuth2/PKCE XML verification.
- Deterministic claim estimate engine (`v2.0.0`), zero-auto-decline triage, and 14-state claim lifecycle.
- PostgreSQL RLS, RBAC, asymmetric Ed25519 JWTs, WORM S3 Object Lock, KMS-signed append-only ledger, and `RedactionSession` PII scrubbing.
- `models/voice_llm/Modelfile` (untouched to preserve licence registry checksum tracking) and `evidence_engine.py` AI-image detector keyword list.

---

## 2. Config, CI & Frontend Updates
- `backend/requirements.txt`: Pinned `sarvamai==0.1.52`.
- `backend/.env.example`: Replaced legacy keys with `SARVAM_*` placeholder block (`SARVAM_API_KEY=` empty).
- `.github/workflows/ci.yml` & `nightly.yml`: Removed `GEMINI_API_KEY` / `LLM_API_KEY`; added `sarvamai==0.1.52` and opt-in `include_sarvam` / `SARVAM_API_KEY`.
- `eval/harness/provider_pricing.yaml`, `eval/harness/runner.py`, `eval/run_eval.py`: Migrated to Sarvam pricing placeholders (`TBD`) and `--include-sarvam`.
- `frontend/src/*`: Updated `ProviderBadge.tsx`, `NewClaim.tsx`, `ClaimDetail.tsx`, `landing/*`, `api.ts`, `types.ts`, and `utils/*` to Sarvam AI branding and `sarvam_*` health fields (`applied_audio_tags` + deprecated `applied_gnani_tags` alias). Confirmed zero `sarvam_api_key` references in frontend source.
- Docs updated: `README.md`, `docs/EGRESS_NETWORK_POLICY.md`, `docs/runbooks/RUNBOOK_PROVIDER_OUTAGE_AND_INDIA_ONLY.md`.

---

## 3. Remaining Blockers / Owner Actions
1. Supply `SARVAM_API_KEY` in backend secrets/env and run opt-in live tests (`RUN_SARVAM_LIVE=1 pytest tests/sarvam_live -v`).
2. Confirm Sarvam AI contractual data-residency, retention, and training-opt-out terms in written DPA/MSA before sending real customer evidence.
3. Verify exact Sarvam AI commercial unit pricing and update `eval/harness/provider_pricing.yaml` and `backend/app/observability/cost_ledger.py`.
4. Confirm `sarvamai` package licence metadata (`scan_licences.py` reports `UNKNOWN [OK]`) with vendor.
5. Optional follow-up: switch `routes/telephony.py` from buffered `end_of_speech` WAV transcription to continuous `SarvamSaarasSTT.stream_session()` once validated against live 8 kHz calls.
