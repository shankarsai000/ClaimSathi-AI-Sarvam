# ClaimSathi AI (Sarvam Edition) — 5-Day Hackathon Build Tracker

> **Active Status:** Day 5 of 5 complete — full platform live on GitHub (`origin/main`) with Sarvam AI as the sole external AI provider.

## Milestone Tracker

| Day | Milestone | Status | Key Deliverables |
|---|---|---|---|
| **Day 1** | Core FastAPI & Sarvam SDK Foundation | `[x]` Completed | FastAPI skeleton, `SecretStr` Sarvam configuration, lazy `AsyncSarvamAI` client factory, `ResidencyTransport` egress guard, typed schemas/errors/retry utilities, `/api/health`, offline unit tests |
| **Day 2** | Multilingual Voice Layer (STT + TTS) | `[x]` Completed | `saaras:v4` STT (REST + realtime WS wrapper, 50-keyterm cap verified live), `bulbul:v4-flash` TTS (`24 kHz` web / `8 kHz` telephony, updated personas), 5-language capability gate, local PII redactor |
| **Day 3** | Sarvam 105B Reasoning & 8 kHz Telephony | `[x]` Completed | Chat Completions V2 (`sarvam-105b` / `sarvam-105b-conversations`), `source_span`-grounded slot extraction, allowlisted read-only tool calling, G.711 mu-law/A-law telephony bridge, PostgreSQL RLS & auth |
| **Day 4** | Async Document AI, Evidence Integrity & Dossier | `[x]` Completed | `/doc-ai/v1` async job extraction via `evidence_jobs`, WORM S3 object lock pipeline, BSD-3-Clause CV damage/spoof verification, append-only ledger, signed PDF/A-3B dossier & BSA Sec 63(4) draft pack |
| **Day 5** | React PWA, Evaluation Harness & CI Gates | `[x]` Completed | React 18 TypeScript multilingual PWA & reviewer/workspace UI, golden dataset evaluation suite, CI/nightly workflows, Sarvam architecture & migration docs, judge-ready README |

## Verified Results
- **Offline unit tests:** `pytest tests/sarvam` — `25 passed, 0 failed`.
- **Live Sarvam smoke tests (`RUN_SARVAM_LIVE=1`):** `tests/sarvam_live` (`bulbul:v4-flash` TTS + `sarvam-105b` Chat V2 JSON) — `2 passed`.
- **Live voice pipeline round-trip (`test_live_voice_pipeline.py`):** `kn-IN`, `te-IN`, and `hi-IN` passed TTS → STT → slot extraction with `0` missing fields.
- **Wording & build gates:** `scripts/check_wording.py` (`0 violations`), `frontend` `npm run build` (`exit 0`).
- **Pending live test:** End-to-end Sarvam Document AI `/doc-ai/v1` job test against a real sample PDF/image.
