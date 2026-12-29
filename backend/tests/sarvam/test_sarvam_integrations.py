"""Comprehensive offline unit tests for Sarvam AI integration package.

Covers:
- Client initialization & missing/placeholder API key handling
- Saaras v4 STT REST transcription & Realtime Streaming WS events (mulaw & alaw 8 kHz)
- Bulbul v4 Flash TTS synthesis, base64 decoding, sentence chunking, invalid audio/speaker
- Sarvam 105B Chat Completions V2 structured JSON & schema validation
- Allowlisted tool calling & forbidden-tool rejection
- Sarvam Document AI submit, poll all terminal states, results validation, idempotency,
  original evidence preservation (`verified=False`)
- Bounded retry, timeout, 429 rate-limit, and sanitized error mapping (no secret leak in logs)
- Fail-closed `india_only` egress guard & zero alternative external provider fallback
"""

from __future__ import annotations

import base64
import io
import json
import logging
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import BaseModel, SecretStr
from sarvamai.types.realtime_error import RealtimeError
from sarvamai.types.realtime_session_begin import RealtimeSessionBegin
from sarvamai.types.realtime_session_end import RealtimeSessionEnd
from sarvamai.types.realtime_transcript_final import RealtimeTranscriptFinal
from sarvamai.types.realtime_transcript_partial import RealtimeTranscriptPartial

from app.config import get_settings
from app.documents.sarvam_extraction import (
    build_idempotency_key,
    build_sarvam_json_schema,
    validate_extracted_document,
)
from app.integrations.sarvam import (
    DOC_AI_TERMINAL_STATES,
    SarvamBulbulTTS,
    SarvamChat,
    SarvamConfig,
    SarvamDocumentAI,
    SarvamInvalidRequestError,
    SarvamInvalidResponseError,
    SarvamNotConfiguredError,
    SarvamRateLimitError,
    SarvamSaarasSTT,
    SarvamToolCall,
    SarvamUnavailableError,
    ToolRejectedError,
    execute_allowlisted_tool,
    get_allowlisted_tool_definitions,
    get_sarvam_client,
    is_valid_api_key,
    map_exception,
    sarvam_health,
    split_text_for_tts,
    strip_speech_tags,
    to_http_exception,
    validate_tool_call,
)
from app.privacy.egress_guard import IndiaResidencyViolationError, assert_egress_allowed


def _make_config(**overrides) -> SarvamConfig:
    defaults = dict(
        api_key="sk_test_sarvam_valid_key_123456",
        enabled=True,
        api_base_url="https://api.sarvam.ai",
        stt_ws_url="wss://api.sarvam.ai/speech-to-text-realtime/ws",
        stt_model="saaras:v4",
        tts_model="bulbul:v4-flash",
        llm_model="sarvam-105b",
        conversation_model="sarvam-105b-conversations",
        speech_sample_rate=8000,
        timeout_seconds=10.0,
        max_retries=1,
        document_ai_enabled=True,
        tts_speakers={
            "en-IN": "sanchita_en_insurance",
            "hi-IN": "aparna_hi_customer",
            "kn-IN": "chaitra_kn_conversation",
            "te-IN": "kavitha_te_conversation",
            "ta-IN": "gokul_ta_narration",
        },
    )
    defaults.update(overrides)
    return SarvamConfig(**defaults)


def _make_wav_bytes(samples: int = 800, sample_rate: int = 8000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * samples)
    return buf.getvalue()


# ── Config & Client Initialization ──────────────────────────────────────────

def test_api_key_validation():
    assert not is_valid_api_key(None)
    assert not is_valid_api_key("")
    assert not is_valid_api_key("short")
    assert not is_valid_api_key("your_sarvam_api_key_here")
    assert not is_valid_api_key("placeholder_value_12345")
    assert is_valid_api_key("sk_sarvam_live_abcdefgh1234")


def test_client_raises_when_missing_key():
    cfg = _make_config(api_key=None)
    with pytest.raises(SarvamNotConfiguredError):
        get_sarvam_client(config=cfg)


def test_client_raises_when_disabled():
    cfg = _make_config(enabled=False)
    with pytest.raises(SarvamNotConfiguredError):
        get_sarvam_client(config=cfg)


def test_health_reports_unconfigured_without_network(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "sarvam_api_key", None)
    monkeypatch.setattr(s, "sarvam_enabled", True)
    h = sarvam_health()
    assert h["provider"] == "sarvam"
    assert h["configured"] is False
    assert h["stt"]["model"] == "saaras:v4"
    assert h["tts"]["model"] == "bulbul:v4-flash"
    assert h["llm"]["model"] == "sarvam-105b"
    assert set(h["languages"]) == {"en-IN", "hi-IN", "kn-IN", "te-IN", "ta-IN"}


def test_secret_key_not_leaked_in_error_or_logs(caplog):
    secret = "sk_super_secret_sarvam_99887766"
    with caplog.at_level(logging.WARNING):
        err = map_exception(RuntimeError(f"boom {secret}"), operation="tts")
        http_exc = to_http_exception(RuntimeError(f"boom {secret}"), operation="tts")
    assert secret not in str(err)
    assert secret not in str(http_exc.detail)
    assert secret not in caplog.text


# ── Saaras v4 STT ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_stt_transcribe_maps_response():
    fake_client = SimpleNamespace(
        speech_to_text=SimpleNamespace(
            transcribe=AsyncMock(
                return_value=SimpleNamespace(
                    transcript="Mera car bumper damaged near Indiranagar KA-01-MJ-4412",
                    language_code="hi-IN",
                    language_probability=0.94,
                    request_id="req_stt_1",
                )
            )
        )
    )
    stt = SarvamSaarasSTT(client=fake_client, config=_make_config())
    res = await stt.transcribe(
        _make_wav_bytes(),
        language_code="hi-IN",
        keyterms=["Indiranagar", "bumper"],
    )
    assert res.model == "saaras:v4"
    assert res.provider == "sarvam"
    assert res.detected_language == "hi-IN"
    assert "KA-01-MJ-4412" in res.transcript
    kwargs = fake_client.speech_to_text.transcribe.await_args.kwargs
    assert kwargs["model"] == "saaras:v4"
    assert kwargs["language_code"] == "hi-IN"
    assert kwargs["keyterms"] == ["Indiranagar", "bumper"]


@pytest.mark.asyncio
async def test_stt_rejects_empty_audio():
    stt = SarvamSaarasSTT(client=SimpleNamespace(), config=_make_config())
    with pytest.raises(SarvamInvalidRequestError):
        await stt.transcribe(b"")


@pytest.mark.asyncio
@pytest.mark.parametrize("codec", ["mulaw", "alaw"])
async def test_stt_realtime_stream_events_and_g711_codecs(codec: str):
    events_seq = [
        RealtimeSessionBegin(event="session.begin", request_id="req_ws_1"),
        RealtimeTranscriptPartial(event="transcript.partial", utterance_idx=0, text="mera car", language="hi-IN"),
        RealtimeTranscriptFinal(
            event="transcript.final",
            utterance_idx=0,
            text="mera car bumper damaged",
            language="hi-IN",
            language_confidence=0.96,
            start_s=0.1,
            end_s=2.4,
        ),
        RealtimeSessionEnd(event="session.end", request_id="req_ws_1"),
    ]
    captured_connect_kwargs = {}

    class _FakeSocket:
        def __init__(self):
            self.sent_audio = []
            self.ended = False
            self._idx = 0

        async def send_realtime_audio_input(self, msg):
            self.sent_audio.append(msg)

        async def send_realtime_flush(self, msg):
            pass

        async def send_realtime_end(self, msg):
            self.ended = True

        async def recv(self):
            ev = events_seq[self._idx]
            self._idx += 1
            return ev

    class _FakeCM:
        def __init__(self, **kwargs):
            captured_connect_kwargs.update(kwargs)
            self.sock = _FakeSocket()

        async def __aenter__(self):
            return self.sock

        async def __aexit__(self, exc_type, exc, tb):
            return False

    fake_client = SimpleNamespace(
        speech_to_text_realtime_streaming=SimpleNamespace(connect=lambda **kw: _FakeCM(**kw))
    )
    stt = SarvamSaarasSTT(client=fake_client, config=_make_config())
    async with stt.stream_session(language_code="hi-IN", codec=codec, sample_rate_hz=8000) as session:
        await session.send_audio(b"\xff\x7f" * 80)
        await session.end()
        received = [ev async for ev in session.iter_events()]

    assert captured_connect_kwargs["encoding"] == codec
    assert captured_connect_kwargs["sample_rate"] == "8000"
    assert captured_connect_kwargs["model"] == "saaras:v4"
    assert [e.event_type for e in received] == ["session_begin", "partial", "final", "session_end"]
    assert received[2].text == "mera car bumper damaged"
    assert received[2].language == "hi-IN"


@pytest.mark.asyncio
async def test_stt_realtime_stream_maps_error_event():
    err_ev = RealtimeError(event="error", code="rate_limit", is_fatal=True, message="Too many requests")

    class _FakeCM:
        async def __aenter__(self):
            return SimpleNamespace(recv=AsyncMock(return_value=err_ev))

        async def __aexit__(self, *args):
            return False

    fake_client = SimpleNamespace(
        speech_to_text_realtime_streaming=SimpleNamespace(connect=lambda **kw: _FakeCM())
    )
    stt = SarvamSaarasSTT(client=fake_client, config=_make_config())
    async with stt.stream_session(language_code="en-IN", codec="mulaw") as session:
        ev = await session.recv_event()
    assert ev is not None
    assert ev.event_type == "error"
    assert ev.is_fatal is True


# ── Bulbul v4 Flash TTS ─────────────────────────────────────────────────────

def test_split_text_for_tts_respects_sentence_boundaries():
    text = "First sentence is short. Second sentence explains the accident clearly. " + ("word " * 120)
    chunks = split_text_for_tts(text, max_chars=120)
    assert len(chunks) >= 3
    assert all(len(c) <= 120 for c in chunks)
    assert chunks[0].startswith("First sentence")


def test_strip_speech_tags_removes_legacy_markup():
    assert strip_speech_tags("<sigh> Hello <pauses> world.") == "Hello world."


@pytest.mark.asyncio
async def test_tts_synthesizes_decodes_and_uses_verified_speaker():
    wav_part = _make_wav_bytes(samples=400, sample_rate=8000)
    b64_wav = base64.b64encode(wav_part).decode("ascii")
    fake_client = SimpleNamespace(
        text_to_speech=SimpleNamespace(
            convert=AsyncMock(
                return_value=SimpleNamespace(request_id="req_tts_1", audios=[b64_wav])
            )
        )
    )
    tts = SarvamBulbulTTS(client=fake_client, config=_make_config())
    res = await tts.synthesize(
        "Your policy is MOT-2026-KA-1234. Please confirm.",
        language_code="kn-IN",
        output_audio_codec="wav",
        sample_rate_hz=8000,
    )
    assert res.audio_bytes[:4] == b"RIFF"
    assert res.speaker == "chaitra_kn_conversation"
    assert res.model == "bulbul:v4-flash"
    assert res.sample_rate_hz == 8000
    assert res.chunk_count == 1
    # Confirm read-back text was NOT redacted by default
    sent_text = fake_client.text_to_speech.convert.await_args.kwargs["text"]
    assert "MOT-2026-KA-1234" in sent_text


@pytest.mark.asyncio
async def test_tts_empty_response_raises_invalid_response():
    fake_client = SimpleNamespace(
        text_to_speech=SimpleNamespace(
            convert=AsyncMock(return_value=SimpleNamespace(request_id="r", audios=[]))
        )
    )
    tts = SarvamBulbulTTS(client=fake_client, config=_make_config())
    with pytest.raises(SarvamInvalidResponseError):
        await tts.synthesize("Hello", language_code="en-IN")


@pytest.mark.asyncio
async def test_tts_rate_limit_retries_then_raises():
    req = httpx.Request("POST", "https://api.sarvam.ai/text-to-speech")
    resp = httpx.Response(429, request=req)
    fake_client = SimpleNamespace(
        text_to_speech=SimpleNamespace(
            convert=AsyncMock(side_effect=httpx.HTTPStatusError("429", request=req, response=resp))
        )
    )
    tts = SarvamBulbulTTS(client=fake_client, config=_make_config(max_retries=1))
    with pytest.raises(SarvamRateLimitError):
        await tts.synthesize("Hello", language_code="en-IN")
    assert fake_client.text_to_speech.convert.await_count == 2


# ── Sarvam 105B Chat Completions V2 & Tool Calling ──────────────────────────

class _SampleSchema(BaseModel):
    incident_location: str
    vehicle_type: str


@pytest.mark.asyncio
async def test_chat_v2_structured_json_validation():
    payload = {"incident_location": "Bengaluru", "vehicle_type": "car"}
    fake_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions_v2=AsyncMock(
                return_value=SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            finish_reason="stop",
                            message=SimpleNamespace(content=json.dumps(payload), tool_calls=[]),
                        )
                    ],
                    usage=SimpleNamespace(total_tokens=142),
                )
            )
        )
    )
    chat = SarvamChat(client=fake_client, config=_make_config())
    res = await chat.complete_json(
        system_prompt="Extract JSON.",
        user_prompt="My car bumped in Bengaluru",
        schema_name="claim_extract",
        json_schema=_SampleSchema.model_json_schema(),
        validator=_SampleSchema,
    )
    assert res.parsed_json == payload
    assert res.usage_total_tokens == 142
    assert res.model == "sarvam-105b"
    assert fake_client.chat.completions_v2.await_args.kwargs["response_format"]["type"] == "json_schema"


@pytest.mark.asyncio
async def test_chat_v2_rejects_invalid_json_schema():
    fake_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions_v2=AsyncMock(
                return_value=SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            finish_reason="stop",
                            message=SimpleNamespace(content='{"wrong_key": 1}', tool_calls=[]),
                        )
                    ],
                    usage=None,
                )
            )
        )
    )
    chat = SarvamChat(client=fake_client, config=_make_config())
    with pytest.raises(SarvamInvalidResponseError):
        await chat.complete_json(
            system_prompt="Extract JSON.",
            user_prompt="test",
            validator=_SampleSchema,
        )


def test_tool_allowlist_permits_safe_and_blocks_dangerous_tools():
    defs = get_allowlisted_tool_definitions()
    names = {d["function"]["name"] for d in defs}
    assert names == {"request_missing_field", "propose_readback"}

    safe_call = SarvamToolCall(id="1", name="request_missing_field", arguments={"field_name": "incident_date", "language": "hi-IN"})
    out = execute_allowlisted_tool(safe_call, authorized=True)
    assert out["mutated_state"] is False
    assert out["field_name"] == "incident_date"

    for bad_name in ("sql_query", "approve_claim", "reject_claim", "update_claim_status", "sign_ledger", "unknown_tool"):
        with pytest.raises(ToolRejectedError):
            validate_tool_call(SarvamToolCall(id="x", name=bad_name, arguments={}))

    with pytest.raises(ToolRejectedError):
        execute_allowlisted_tool(safe_call, authorized=False)


# ── Sarvam Document AI ──────────────────────────────────────────────────────

def test_doc_ai_idempotency_and_schema_generation():
    k1 = build_idempotency_key("abc123", "insurance_policy", "extract")
    k2 = build_idempotency_key("ABC123", "insurance_policy", "extract")
    k3 = build_idempotency_key("abc123", "garage_invoice", "extract")
    assert k1 == k2
    assert k1 != k3
    schema = build_sarvam_json_schema("garage_invoice")
    assert "total_amount_inr" in schema["properties"]
    assert schema["additionalProperties"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_state", sorted(DOC_AI_TERMINAL_STATES))
async def test_doc_ai_handles_all_terminal_states(terminal_state: str):
    fake_client = SimpleNamespace(
        doc_ai=SimpleNamespace(
            extract=AsyncMock(return_value=SimpleNamespace(job_id="job_123", status="accepted", run_id="run_1")),
            get_status=AsyncMock(return_value=SimpleNamespace(job_id="job_123", status=terminal_state, phase="done", error=None, usage=None)),
            get_results=AsyncMock(
                return_value=SimpleNamespace(
                    job_id="job_123",
                    status=terminal_state,
                    type="extract",
                    result={"invoice_number": "INV-99", "total_amount_inr": 12500},
                    source_map={"invoice_number": {"page": 1}},
                    annotations={"invoice_number": {"confidence": 0.91}, "total_amount_inr": {"confidence": 0.52}},
                )
            ),
        )
    )
    doc_ai = SarvamDocumentAI(client=fake_client, config=_make_config())
    ref = await doc_ai.submit_extract(
        file_bytes=b"%PDF-1.4 fake",
        filename="invoice.pdf",
        extraction_schema=build_sarvam_json_schema("garage_invoice"),
        idempotency_key="idem_1",
    )
    assert ref.job_id == "job_123"
    st = await doc_ai.get_status(ref.job_id)
    assert st.status == terminal_state
    assert st.is_terminal is True

    res_obj = validate_extracted_document(
        evidence_id="EVD-1",
        claim_id="CS-1",
        original_sha256="deadbeef",
        document_type="garage_invoice",
        operation="extract",
        sarvam_job_id=ref.job_id,
        sarvam_status=terminal_state,
        extracted_payload={"invoice_number": "INV-99", "total_amount_inr": 12500} if terminal_state in ("completed", "partially_completed") else {},
        source_map={"invoice_number": {"page": 1}},
        annotations={"invoice_number": {"confidence": 0.91}, "total_amount_inr": {"confidence": 0.52}},
    )
    assert res_obj.verified is False
    # Partial, failed, rejected, or low-confidence completed MUST flag reviewer review
    assert res_obj.requires_reviewer_review is True


# ── Egress Guard & No Fallback ──────────────────────────────────────────────

def test_egress_guard_allows_sarvam_and_blocks_removed_providers(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "india_only_mode", True)
    assert_egress_allowed("https://api.sarvam.ai/v2/chat/completions", processing_mode="india_only")
    assert_egress_allowed("wss://api.sarvam.ai/speech-to-text-realtime/ws", processing_mode="india_only")
    for blocked_url in (
        "https://generativelanguage.googleapis.com/v1beta/models/gemini:generateContent",
        "https://api.groq.com/openai/v1/chat/completions",
        "https://api.vachana.ai/stt/v3",
        "https://api.openai.com/v1/chat/completions",
        "https://api.anthropic.com/v1/messages",
    ):
        with pytest.raises(IndiaResidencyViolationError):
            assert_egress_allowed(blocked_url, processing_mode="india_only")


def test_no_timeout_or_connection_error_falls_back_to_other_provider():
    err = map_exception(httpx.ReadTimeout("timeout"), operation="chat")
    assert isinstance(err, SarvamUnavailableError)
    assert err.status_code == 504
