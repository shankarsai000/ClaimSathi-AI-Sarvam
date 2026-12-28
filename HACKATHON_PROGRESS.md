# ClaimSathi AI (Sarvam Edition) — 5-Day Hackathon Build Tracker

> **Active Status:** Day 3 of 5 complete — Sarvam 105B V2 reasoning, allowlisted tools & 8 kHz telephony added; Days 4–5 remain in development.

## Milestone Tracker

| Day | Milestone | Status | Key Deliverables |
|---|---|---|---|
| **Day 1** | Core FastAPI & Sarvam SDK Foundation | `[x]` Completed | FastAPI skeleton, `SecretStr` Sarvam configuration, lazy `AsyncSarvamAI` client factory, `ResidencyTransport` egress guard, typed schemas/errors/retry utilities, `/api/health`, offline unit tests |
| **Day 2** | Multilingual Voice Layer (STT + TTS) | `[x]` Completed | `saaras:v4` STT (REST + realtime streaming WS wrapper), `bulbul:v4-flash` TTS with 5-language persona registry, 5-language capability gate (`en-IN`, `hi-IN`, `kn-IN`, `te-IN`, `ta-IN`), local PII redactor |
| **Day 3** | Sarvam 105B Reasoning & 8 kHz Telephony | `[x]` Completed | Chat Completions V2 (`sarvam-105b` / `sarvam-105b-conversations`), `source_span`-grounded slot extraction, allowlisted tool calling, G.711 mu-law/A-law telephony bridge, PostgreSQL RLS & auth |
| **Day 4** | Async Document AI, Evidence Integrity & Dossier | `[ ]` In Progress | `/doc-ai/v1` async job extraction via `evidence_jobs`, WORM S3 object lock pipeline, BSD-3-Clause CV damage/spoof verification, append-only ledger, signed PDF/A-3B dossier & BSA Sec 63(4) draft pack |
| **Day 5** | React PWA, Evaluation Harness & CI Gates | `[ ]` Upcoming | React 18 TypeScript multilingual PWA & reviewer/workspace UI, golden dataset evaluation suite, CI/nightly workflows, full Sarvam integration & migration documentation |

## Day 1 Verification
- Offline unit tests (`pytest -q`): verifies API key validation, missing/disabled key handling, secret redaction in errors/logs, `/api/health` capability reporting, `ResidencyTransport` fail-closed egress checks, and bounded retry logic.
- Live Sarvam API verification is gated behind `SARVAM_API_KEY` + `RUN_SARVAM_LIVE=1`.

## Day 2 Live Verification & Fixes
- **Built:** Sarvam `saaras:v4` STT adapter (REST + realtime WS wrapper), `bulbul:v4-flash` TTS adapter with sentence chunking and 5-language persona registry, 5-language capability gate (`en-IN`, `hi-IN`, `kn-IN`, `te-IN`, `ta-IN`), and local PII redactor.
- **Bug Fixed:** Sarvam `saaras:v4` enforces a maximum of `50` keyterms (`HTTP 400` when sending `100`). Capped keyterms to `50` in `backend/app/integrations/sarvam/stt.py` and `backend/app/providers/transcription.py`.
- **Voice Quality Updated:** Upgraded default speaker personas (`en-IN`: `simran_en_customer`, `hi-IN`: `ritu_hi_customer_warm`, `kn-IN`: `chaitra_kn_conversation`, `te-IN`: `pooja_te_conversation`, `ta-IN`: `gokul_ta_narration`).
- **Live Tested (with `SARVAM_API_KEY`):**
  - `tests/sarvam_live`: `bulbul:v4-flash` TTS smoke (`PASS`) and `sarvam-105b` Chat V2 JSON smoke (`PASS`).
  - End-to-end TTS → STT → slot extraction round-trip: `kn-IN` (`KA-01-MJ-4412`, MG Road Bengaluru, `0` missing fields), `te-IN` (Madhapur Hyderabad, `0` missing fields), `hi-IN` (`MOT-2026-MH-33901`, Kothrud Pune, `0` missing fields).

## Day 3 Build Summary (Sarvam 105B V2 & 8 kHz Telephony)
- **Built:** Sarvam `sarvam-105b` / `sarvam-105b-conversations` Chat Completions V2 adapter (`backend/app/integrations/sarvam/llm.py`), allowlisted read-only tool registry (`tools.py`), `source_span`-grounded slot validation (`llm_contract.py`), and G.711 mu-law/A-law 8 kHz telephony bridge (`routes/telephony.py`, `telephony/codecs.py`).
- **Voice Quality Improvement:** Upgraded web `/api/voice/speak` TTS synthesis to `24 kHz` for clear browser playback while preserving `8 kHz` for G.711 telephony.
- **Core Platform Added:** 14-state claim state machine, PostgreSQL RLS & auth (`Ed25519` JWT), deterministic estimate engine (`v2.0.0`), zero-auto-decline triage engine, append-only hash-chained `evidence_ledger`, and observability/cost ledger.
- **Verified:** Live `sarvam-105b` Chat V2 structured JSON smoke test passed (`tests/sarvam_live`), plus `bulbul:v4-flash` 24 kHz speaker playback configured across all 5 enabled Indian languages (`en-IN`, `hi-IN`, `kn-IN`, `te-IN`, `ta-IN`).
