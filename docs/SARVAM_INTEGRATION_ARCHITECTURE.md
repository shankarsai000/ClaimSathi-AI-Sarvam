# ClaimSathi AI — Sarvam AI Integration Architecture

**SDK Version Pinned:** `sarvamai==0.1.52` (`backend/requirements.txt`)
**Package Location:** `backend/app/integrations/sarvam/`
**Status:** Implemented & verified offline via mocked SDK unit tests. Live API verification is **pending** owner-supplied `SARVAM_API_KEY` (`RUN_SARVAM_LIVE=1`).

---

## 1. Verified SDK & API Contracts (`sarvamai==0.1.52`)

All method signatures and literal enums were introspected directly from the installed `sarvamai==0.1.52` package:

| Capability | SDK Method | Endpoint | Model ID | Key Parameters Verified |
|---|---|---|---|---|
| STT (Batch REST) | `client.speech_to_text.transcribe(...)` | `POST https://api.sarvam.ai/speech-to-text` | `saaras:v4` | `file`, `model`, `mode` (`codemix`/`transcribe`), `language_code` (`unknown` for auto or BCP-47), `input_audio_codec`, `keyterms` (≤100) |
| STT (Realtime WS) | `client.speech_to_text_realtime_streaming.connect(...)` | `wss://api.sarvam.ai/speech-to-text-realtime/ws` | `saaras:v4` | `language_code` (`auto` or BCP-47), `model`, `mode`, `encoding` (`mulaw`, `alaw`, `linear16`), `sample_rate` (`"8000"`), `endpointing` (`vad`/`manual`), `keyterms` |
| TTS | `client.text_to_speech.convert(...)` | `POST https://api.sarvam.ai/text-to-speech` | `bulbul:v4-flash` | `text`, `language_code`, `speaker`, `model`, `speech_sample_rate` (`8000`), `output_audio_codec` (`wav`/`mulaw`/`alaw`/`linear16`), `pace`, `enable_preprocessing` |
| LLM (Chat V2) | `client.chat.completions_v2(...)` | `POST https://api.sarvam.ai/v2/chat/completions` | `sarvam-105b` / `sarvam-105b-conversations` | `messages`, `model`, `temperature`, `max_tokens`, `response_format` (`json_object`/`json_schema`), `tools`, `tool_choice` |
| Document AI | `client.doc_ai.{parse,extract,get_status,get_results}` | `/doc-ai/v1/job/{parse,extract,{id}/status,{id}/results}` | Service-managed | `file`, `schema` (JSON string for `extract`), `language`, `output_format`, `idempotency_key`, `include="sources"` |

### Realtime Streaming Event Literals Verified
- `RealtimeSessionBegin.event == "session.begin"` (`request_id: str`)
- `RealtimeTranscriptPartial.event == "transcript.partial"` (`utterance_idx`, `text`, `language`)
- `RealtimeTranscriptFinal.event == "transcript.final"` (`utterance_idx`, `text`, `language`, `language_confidence`, `start_s`, `end_s`)
- `RealtimeSessionEnd.event == "session.end"` (`request_id: str`)
- `RealtimeError.event == "error"` (`code`, `is_fatal`, `message`)

---

## 2. Verified `bulbul:v4-flash` Speaker Registry (5-Language Gate)

All defaults below exist in the official `sarvamai==0.1.52` `speaker` Literal and are overridable via environment variables:

| Language | Env Variable | Default Speaker Persona | Status |
|---|---|---|---|
| `en-IN` | `SARVAM_TTS_SPEAKER_EN_IN` | `sanchita_en_insurance` | Verified in SDK Literal; live audio QA pending |
| `hi-IN` | `SARVAM_TTS_SPEAKER_HI_IN` | `aparna_hi_customer` | Verified in SDK Literal; live audio QA pending |
| `kn-IN` | `SARVAM_TTS_SPEAKER_KN_IN` | `chaitra_kn_conversation` | Verified in SDK Literal; live audio QA pending |
| `te-IN` | `SARVAM_TTS_SPEAKER_TE_IN` | `kavitha_te_conversation` | Verified in SDK Literal; live audio QA pending |
| `ta-IN` | `SARVAM_TTS_SPEAKER_TA_IN` | `gokul_ta_narration` | Verified in SDK Literal; live audio QA pending |

Languages outside `{en-IN, hi-IN, kn-IN, te-IN, ta-IN}` remain disabled by `backend/app/i18n/language_matrix.py`.

---

## 3. Architectural & Security Design Decisions

1. **Single Reusable Async Client + Egress Guard:** `get_sarvam_client()` injects `create_residency_async_client()` (`ResidencyTransport`) into `AsyncSarvamAI(httpx_client=...)`, so **every** outbound HTTP request checks `assert_egress_allowed()` before opening a socket. WebSocket streaming explicitly calls `assert_egress_allowed(cfg.stt_ws_url)` prior to `.connect()`.
2. **Secret Handling:** `Settings.sarvam_api_key` uses Pydantic `SecretStr`. Errors and retry logs go through `map_exception()` / `to_http_exception()`, which strip API keys, authorization headers, and raw payloads. No Sarvam API key exists anywhere in frontend code.
3. **No Alternative External Provider Fallback:** Production code never falls back to Gnani, Gemini, Groq, OpenAI, Anthropic, or Ollama. On Sarvam outage/missing key:
   - STT/TTS endpoints return sanitized `402`/`429`/`503`/`504` JSON responses (`{"code": ..., "provider": "sarvam", ...}`) and never substitute mock audio.
   - Conversational intake falls through to the existing deterministic rule-based engine (`llm_provider="local-cognitive"`), preserving claim state and uploaded evidence.
4. **TTS PII Redaction Default (`redact_pii=False`):** Outbound **LLM** prompts are strictly redacted with `RedactionSession` before leaving the process. TTS defaults to `redact_pii=False` because read-back confirmation must speak the claimant's actual captured registration/policy details back to them (masking would speak `[POLICY_1]`). Callers synthesizing untrusted third-party text may opt in with `redact_pii=True`.
5. **Plain-Text Speech & Backward-Compatible Schema:** Bulbul v4 Flash receives clean plain text (`strip_speech_tags()` strips any `<...>` markup). `ConversationalReasoningTrace` exposes `applied_audio_tags` (`[]`) alongside a deprecated alias `applied_gnani_tags` (`[]`) to preserve backward compatibility with existing consumers.
6. **Telephony 8 kHz Compatibility:** The existing G.711 μ-law/A-law codecs and buffered `end_of_speech` turn pipeline in `routes/telephony.py` are preserved unchanged and routed to `SarvamTranscriptionProvider` + `SarvamSpeechProvider` (`sample_rate_hz=8000`). `SarvamSaarasSTT.stream_session()` is implemented and unit-tested with native `mulaw`/`alaw` support for follow-up cutover after live audio testing.
7. **Tool Calling Safety (`integrations/sarvam/tools.py`):** Only `request_missing_field` and `propose_readback` are allowlisted. Database access, claim approval/rejection, state transitions, financial estimates, and ledger signing are explicitly forbidden and rejected by `validate_tool_call()`.
8. **Async Document AI via Existing `evidence_jobs` Queue:** No Alembic schema migration was needed. `POST /api/claims/{claim_id}/documents/{evidence_id}/extract` verifies auth, ownership, explicit `consent_confirmed=true`, and egress policy, computes deterministic idempotency key `sha256("sarvam_doc_ai:<op>:<doc_type>:<sha256>")`, and enqueues `job_kind="sarvam_doc_ai"` in `evidence_jobs`. The worker polls until terminal state (`completed`, `partially_completed`, `failed`, `rejected`), validates against per-type Pydantic schemas (`backend/app/documents/sarvam_extraction.py`), writes ONLY a derived JSON artifact (`verified=False`) to the derived S3 bucket (never altering WORM originals or hashes), appends an audit event and `document_extracted_derived` ledger event, and sets `requires_reviewer_review=True` on partial, failed, rejected, or low-confidence (< 0.70) outputs.

---

## 4. Vendor / Contractual Items Pending Verification

- **UNVERIFIED — Data residency & retention:** Although `api.sarvam.ai` is allowlisted for Sarvam integration, actual Indian data-centre residency guarantees, zero-retention options, and training-opt-out terms must be confirmed in writing under Sarvam AI's enterprise DPA/MSA before processing real customer evidence.
- **UNVERIFIED — Pricing:** All Sarvam unit rates in `eval/harness/provider_pricing.yaml` and `backend/app/observability/cost_ledger.py` are marked `TBD`.
- **UNVERIFIED — Live API behaviour:** End-to-end live latency, speaker pronunciation quality across all 5 languages, and Document AI accuracy on scanned Indian RC/DL/invoice PDFs are pending owner-supplied `SARVAM_API_KEY`.
