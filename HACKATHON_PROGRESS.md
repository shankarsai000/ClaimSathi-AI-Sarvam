# ClaimSathi AI (Sarvam Edition) — 5-Day Hackathon Build Tracker

> **Active Status:** Day 4 of 5 complete — async Sarvam Document AI, WORM evidence pipeline & signed PDF/A-3B dossier added; Day 5 remains in progress.

## Milestone Tracker

| Day | Milestone | Status | Key Deliverables |
|---|---|---|---|
| **Day 1** | Core FastAPI & Sarvam SDK Foundation | `[x]` Completed | FastAPI skeleton, `SecretStr` Sarvam configuration, lazy `AsyncSarvamAI` client factory, `ResidencyTransport` egress guard, typed schemas/errors/retry utilities, `/api/health`, offline unit tests |
| **Day 2** | Multilingual Voice Layer (STT + TTS) | `[x]` Completed | `saaras:v4` STT (REST + realtime streaming WS wrapper), `bulbul:v4-flash` TTS with 5-language persona registry, 5-language capability gate (`en-IN`, `hi-IN`, `kn-IN`, `te-IN`, `ta-IN`), local PII redactor |
| **Day 3** | Sarvam 105B Reasoning & 8 kHz Telephony | `[x]` Completed | Chat Completions V2 (`sarvam-105b` / `sarvam-105b-conversations`), `source_span`-grounded slot extraction, allowlisted tool calling, G.711 mu-law/A-law telephony bridge, PostgreSQL RLS & auth |
| **Day 4** | Async Document AI, Evidence Integrity & Dossier | `[x]` Completed | `/doc-ai/v1` async job extraction via `evidence_jobs`, WORM S3 object lock pipeline, BSD-3-Clause CV damage/spoof verification, append-only ledger, signed PDF/A-3B dossier & BSA Sec 63(4) draft pack |
| **Day 5** | React PWA, Evaluation Harness & CI Gates | `[ ]` In Progress | React 18 TypeScript multilingual PWA & reviewer/workspace UI, golden dataset evaluation suite, CI/nightly workflows, full Sarvam integration & migration documentation |

## Day 1 Verification
- Offline unit tests (`pytest -q`): verifies API key validation, missing/disabled key handling, secret redaction in errors/logs, `/api/health` capability reporting, `ResidencyTransport` fail-closed egress checks, and bounded retry logic.
- Live Sarvam API verification is gated behind `SARVAM_API_KEY` + `RUN_SARVAM_LIVE=1`.
