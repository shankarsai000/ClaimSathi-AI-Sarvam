"""
Tests for ClaimSathi AI Voice Endpoints.
Uses mocked Sarvam AI SDK clients to ensure no live credits are consumed.
"""

import base64
import io
import json
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sarvamai.core.api_error import ApiError as SarvamApiError

from app.audio_utils import generate_demo_wav
from app.config import get_settings
from app.database import init_db
from app.main import app
from app.routes import voice as voice_routes

transport = ASGITransport(app=app)
_original_post = httpx.AsyncClient.post


def _mock_sarvam_stt(monkeypatch, *, transcribe_fn):
    fake_client = SimpleNamespace(speech_to_text=SimpleNamespace(transcribe=transcribe_fn))
    monkeypatch.setattr(voice_routes.live_stt._adapter, "_injected_client", fake_client)


def _mock_sarvam_tts(monkeypatch, *, convert_fn):
    fake_client = SimpleNamespace(text_to_speech=SimpleNamespace(convert=convert_fn))
    monkeypatch.setattr(voice_routes.live_tts._adapter, "_injected_client", fake_client)


@pytest.fixture(autouse=True)
async def setup_db():
    await init_db()
    yield


def create_test_wav(duration_seconds: float = 1.0, sample_rate: int = 16000) -> bytes:
    """Generate in-memory WAV bytes with accurate RIFF header."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        num_frames = int(duration_seconds * sample_rate)
        wf.writeframes(b"\x00\x00" * num_frames)
    return buf.getvalue()


@pytest.mark.anyio
async def test_transcribe_sarvam_saaras_v4_mocked(monkeypatch):
    """Verify Sarvam Saaras v4 STT request parameters and response parsing."""
    mock_fn = AsyncMock(
        return_value=SimpleNamespace(
            request_id="req-mock-sarvam-789",
            transcript="Mera accident Andheri East Mumbai mein hua car ka policy MOT-2024-MH-11223",
            language_code="hi-IN",
            language_probability=0.96,
        )
    )
    _mock_sarvam_stt(monkeypatch, transcribe_fn=mock_fn)

    wav_bytes = create_test_wav(duration_seconds=2.0)
    files = {"audio_file": ("test.wav", wav_bytes, "audio/wav")}
    data = {"demo": "false", "language_code": "hi-IN"}

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/voice/transcribe", files=files, data=data)

    assert resp.status_code == 200
    res_data = resp.json()
    assert res_data["is_mock"] is False
    assert res_data["model"] == "saaras:v4"
    assert "MOT-2024-MH-11223" in res_data["transcript"]
    assert res_data["request_metadata"]["request_id"] == "req-mock-sarvam-789"

    sent_kw = mock_fn.await_args.kwargs
    assert sent_kw["model"] == "saaras:v4"
    assert sent_kw["language_code"] == "hi-IN"
    assert "keyterms" in sent_kw


@pytest.mark.anyio
async def test_transcribe_sarvam_auto_detect_language_mocked(monkeypatch):
    """Verify Sarvam Saaras v4 handles auto-detect (unknown) and returns detected language."""
    mock_fn = AsyncMock(
        return_value=SimpleNamespace(
            request_id="req-mock-sarvam-999",
            transcript="Meri gaadi ka accident ho gaya Pune mein",
            language_code="hi-IN",
            language_probability=0.92,
        )
    )
    _mock_sarvam_stt(monkeypatch, transcribe_fn=mock_fn)

    wav_bytes = create_test_wav(duration_seconds=1.5)
    files = {"audio_file": ("test.wav", wav_bytes, "audio/wav")}
    data = {"demo": "false"}

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/voice/transcribe", files=files, data=data)

    assert resp.status_code == 200
    res_data = resp.json()
    assert res_data["model"] == "saaras:v4"
    assert res_data["detected_language"] == "hi-IN"
    assert mock_fn.await_args.kwargs["language_code"] == "unknown"


@pytest.mark.anyio
async def test_transcribe_enforces_30s_duration_limit():
    """Verify that audio exceeding 30 seconds is rejected with 400."""
    long_wav = create_test_wav(duration_seconds=35.0)
    files = {"audio_file": ("long_audio.wav", long_wav, "audio/wav")}

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/voice/transcribe", files=files)

    assert resp.status_code == 400
    assert "30-second" in resp.json()["detail"] or "30" in resp.json()["detail"]


@pytest.mark.anyio
async def test_transcribe_rejects_unsupported_format():
    """Verify unsupported audio formats like .webm return guided 400 error."""
    files = {"audio_file": ("recording.webm", b"G__NOT_REAL_WEBM_DATA", "audio/webm")}

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/voice/transcribe", files=files)

    assert resp.status_code == 400
    assert "WebM" in resp.json()["detail"]


@pytest.mark.anyio
async def test_transcribe_handles_401_unauthorized(monkeypatch):
    """Verify 401 from Sarvam produces controlled auth error without leaking secrets."""
    mock_fn = AsyncMock(side_effect=SarvamApiError(status_code=401, body="Invalid API Key"))
    _mock_sarvam_stt(monkeypatch, transcribe_fn=mock_fn)

    wav_bytes = create_test_wav(duration_seconds=1.0)
    files = {"audio_file": ("test.wav", wav_bytes, "audio/wav")}

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/voice/transcribe", files=files, data={"demo": "false"})

    assert resp.status_code == 503
    assert "SARVAM_API_KEY" in str(resp.json()["detail"])


@pytest.mark.anyio
async def test_transcribe_handles_402_insufficient_credits_no_fallback(monkeypatch):
    """Verify 402 from Sarvam fails cleanly with NO alternative external provider fallback."""
    mock_fn = AsyncMock(side_effect=SarvamApiError(status_code=402, body="Out of credits"))
    _mock_sarvam_stt(monkeypatch, transcribe_fn=mock_fn)

    wav_bytes = create_test_wav(duration_seconds=1.0)
    files = {"audio_file": ("test.wav", wav_bytes, "audio/wav")}

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/voice/transcribe", files=files, data={"demo": "false"})

    assert resp.status_code == 402
    assert "credits" in str(resp.json()["detail"]).lower()


@pytest.mark.anyio
async def test_transcribe_demo_mode_returns_mock_without_external_call():
    """Verify explicit demo=True returns mock transcript."""
    wav_bytes = create_test_wav(duration_seconds=1.0)
    files = {"audio_file": ("test.wav", wav_bytes, "audio/wav")}
    data = {"demo": "true"}

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/voice/transcribe", files=files, data=data)

    assert resp.status_code == 200
    res_data = resp.json()
    assert res_data["is_mock"] is True
    assert len(res_data["fields"]) == 5


@pytest.mark.anyio
async def test_speak_sarvam_bulbul_tts_mocked(monkeypatch):
    """Verify Sarvam Bulbul v4 Flash TTS returns decoded audio/wav with verified persona."""
    synthetic_wav = generate_demo_wav(duration_seconds=0.5)
    b64_wav = base64.b64encode(synthetic_wav).decode("ascii")
    mock_fn = AsyncMock(return_value=SimpleNamespace(request_id="req_tts_mock", audios=[b64_wav]))
    _mock_sarvam_tts(monkeypatch, convert_fn=mock_fn)

    payload = {
        "text": "Aapka claim darj ho gaya hai",
        "language": "hi-IN",
        "speed": 1.0,
        "demo": False,
    }

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/voice/speak", json=payload)

    assert resp.status_code == 200
    assert resp.headers["content-type"] == "audio/wav"
    assert resp.content == synthetic_wav

    sent_kw = mock_fn.await_args.kwargs
    assert sent_kw["model"] == "bulbul:v4-flash"
    assert sent_kw["speaker"] == "aparna_hi_customer"
    assert sent_kw["language_code"] == "hi-IN"
    assert sent_kw["output_audio_codec"] == "wav"


@pytest.mark.anyio
async def test_speak_failure_does_not_return_mock(monkeypatch):
    """Verify that when live Sarvam TTS fails, it raises an error and NEVER returns mock audio."""
    settings = get_settings()
    monkeypatch.setattr(settings, "sarvam_max_retries", 0)
    mock_fn = AsyncMock(side_effect=SarvamApiError(status_code=500, body="Internal Sarvam TTS failure"))
    _mock_sarvam_tts(monkeypatch, convert_fn=mock_fn)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/voice/speak", json={"text": "Failed test text", "demo": False})

    assert resp.status_code == 503
    assert resp.json()["detail"]["provider"] == "sarvam"


@pytest.mark.anyio
async def test_speak_demo_mode_returns_wav():
    """Verify demo mode returns playable WAV without external call."""
    payload = {
        "text": "Demo mode speech",
        "demo": True,
    }

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/voice/speak", json=payload)

    assert resp.status_code == 200
    assert resp.headers["content-type"] == "audio/wav"
    assert resp.headers.get("x-claimsathi-demo") == "true"
    assert len(resp.content) > 100


@pytest.mark.anyio
async def test_api_key_not_leaked_in_responses(monkeypatch):
    """Verify secret Sarvam API key is never exposed in any response body or header."""
    secret_key = "super_secret_sarvam_key_9999"
    settings = get_settings()
    monkeypatch.setattr(settings, "sarvam_api_key", SecretStr(secret_key))
    mock_fn = AsyncMock(side_effect=SarvamApiError(status_code=401, body=f"Bad auth {secret_key}"))
    _mock_sarvam_stt(monkeypatch, transcribe_fn=mock_fn)

    wav_bytes = create_test_wav(duration_seconds=1.0)
    files = {"audio_file": ("test.wav", wav_bytes, "audio/wav")}

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/voice/transcribe", files=files, data={"demo": "false"})

    assert secret_key not in resp.text
    for _h_name, h_val in resp.headers.items():
        assert secret_key not in h_val


@pytest.mark.anyio
async def test_conversational_turn_remembers_bike_number_and_avoids_reasking():
    """
    Verify stateful multi-turn conversation remembers already-provided slots
    (such as bike registration & date) and never re-asks or emits hardcoded demo plates.
    """
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Turn 1: User gives date, vehicle type, and space-separated KL plate
        t1_resp = await client.post(
            "/api/v1/voice/converse",
            json={
                "message": "An accident happened on 18th November, my bike number is KL 07 AB 1234",
                "language": "en-IN",
                "known_fields": {},
                "history": [],
            },
        )
        assert t1_resp.status_code == 200
        t1 = t1_resp.json()

        t1_fields = {f["name"]: f["value"] for f in t1["fields"]}
        assert t1_fields["policy_reference"] == "KL-07-AB-1234"
        assert t1_fields["vehicle_type"] and "bike" in t1_fields["vehicle_type"].lower()
        assert t1["claimed_vehicle_type"] == "two_wheeler"
        assert "18" in (t1_fields["incident_date"] or "") and "November" in (t1_fields["incident_date"] or "")
        assert "policy_reference" not in t1["missing_fields"]
        assert "vehicle_type" not in t1["missing_fields"]
        assert "incident_date" not in t1["missing_fields"]
        assert t1["incident_description"] == t1_fields["damage_description"]
        assert t1["is_complete"] is False

        # Must not re-ask for bike/registration number or emit hardcoded demo plates
        reply1_lower = t1["reply_text"].lower()
        assert "registration number" not in reply1_lower or "kl-07-ab-1234" in reply1_lower
        for banned in ("ka-17-ea-4590", "ts-09-ea-4590", "mot-2024-ts-98765", "ka-01-mj-2026"):
            assert banned not in reply1_lower

        # Turn 2: User provides remaining location and damage
        t2_resp = await client.post(
            "/api/v1/voice/converse",
            json={
                "message": "near Indiranagar, headlamp broke",
                "language": "en-IN",
                "known_fields": t1_fields,
                "history": [
                    {"sender": "user", "text": "An accident happened on 18th November, my bike number is KL 07 AB 1234"},
                    {"sender": "assistant", "text": t1["reply_text"]},
                ],
                "expected_field": t1["missing_fields"][0] if t1["missing_fields"] else None,
            },
        )
        assert t2_resp.status_code == 200
        t2 = t2_resp.json()

        t2_fields = {f["name"]: f["value"] for f in t2["fields"]}
        assert t2_fields["policy_reference"] == "KL-07-AB-1234"
        assert t2_fields["vehicle_type"] and "bike" in t2_fields["vehicle_type"].lower()
        assert "18" in (t2_fields["incident_date"] or "")
        assert t2_fields["incident_location"] and "indiranagar" in t2_fields["incident_location"].lower()
        assert t2_fields["damage_description"] and (
            "headlight" in t2_fields["damage_description"].lower()
            or "headlamp" in t2_fields["damage_description"].lower()
        )
        assert t2["missing_fields"] == []
        assert t2["is_complete"] is True
        assert t2["vehicle_registration"] == "KL-07-AB-1234"
        assert t2["claimed_vehicle_type"] == "two_wheeler"


@pytest.mark.anyio
async def test_extract_text_respects_known_fields_state():
    """Verify /api/claims/extract-text preserves known_fields across turns."""
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/claims/extract-text",
            json={
                "text": "Today morning near Kochi metro pillar, front fender cracked",
                "language": "en-IN",
                "known_fields": {
                    "policy_reference": "KL-01-CD-9876",
                    "vehicle_type": "Two-Wheeler (Bike)",
                },
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        fields_map = {f["name"]: f["value"] for f in data["fields"]}
        assert fields_map["policy_reference"] == "KL-01-CD-9876"
        assert fields_map["vehicle_type"] == "Two-Wheeler (Bike)"
        assert fields_map["incident_date"] is not None
        assert fields_map["incident_location"] and "kochi" in fields_map["incident_location"].lower()
        assert fields_map["damage_description"] is not None
        assert data["missing_fields"] == []


@pytest.mark.anyio
async def test_cognitive_emotional_and_causal_plausibility_reasoning():
    """
    Verify 4-stage human cognitive & emotional reasoning:
    1. High-impact collision triggers safety inquiry, empathetic tone, and slower speech_rate.
    2. User confirming safety + rear-end hit with front-only critical damage triggers
       relief reaction, non-drivable/towing assessment, and physical plausibility inquiry.
    """
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Turn 1: High-impact highway collision from behind
        t1_resp = await client.post(
            "/api/v1/voice/converse",
            json={
                "message": "A truck hit my bike on the highway from behind on 18th November, my bike number is KL 07 AB 1234",
                "language": "en-IN",
                "known_fields": {},
                "history": [],
            },
        )
        assert t1_resp.status_code == 200
        t1 = t1_resp.json()
        trace1 = t1["reasoning_trace"]
        assert trace1 is not None
        assert trace1["detected_emotion"] == "distressed_high_impact"
        assert trace1["safety_check_status"] == "urgent_safety_inquiry"
        assert trace1["inferred_cause"] == "Rear-end impact"
        assert trace1["speech_rate"] < 1.0
        assert any(w in t1["reply_text"].lower() for w in ("safe", "okay", "hurt", "medical"))

        # Turn 2: User confirms they are safe, gives location & front-only critical damage
        t1_fields = {f["name"]: f["value"] for f in t1["fields"]}
        t2_resp = await client.post(
            "/api/v1/voice/converse",
            json={
                "message": "I am safe, happened near Indiranagar, front headlamp and front fork broke",
                "language": "en-IN",
                "known_fields": t1_fields,
                "history": [
                    {
                        "sender": "user",
                        "text": "A truck hit my bike on the highway from behind on 18th November, my bike number is KL 07 AB 1234",
                    },
                    {"sender": "assistant", "text": t1["reply_text"]},
                ],
            },
        )
        assert t2_resp.status_code == 200
        t2 = t2_resp.json()
        trace2 = t2["reasoning_trace"]
        assert trace2 is not None
        assert trace2["detected_emotion"] == "relieved_safe"
        assert trace2["safety_check_status"] == "confirmed_safe"
        assert trace2["drivability_assessment"] == "non_drivable_towing_recommended"
        assert "Rear impact reported with front-end damage" in trace2["plausibility_note"]
        assert "push" in t2["reply_text"].lower() or "forward" in t2["reply_text"].lower()
        assert "<" not in t2["reply_text"]
        assert "<" not in t2["assistant_speech_text"]
        assert trace2["applied_audio_tags"] == []
        assert trace2["applied_gnani_tags"] == []
        assert t2["is_complete"] is True


@pytest.mark.anyio
async def test_transcribe_empty_silence_does_not_trigger_accident_script(monkeypatch):
    """Layer 0 silence gate: empty Sarvam STT transcript must not fabricate an accident script."""
    mock_fn = AsyncMock(
        return_value=SimpleNamespace(request_id="req-silence-001", transcript="", language_code="en-IN", language_probability=0.0)
    )
    _mock_sarvam_stt(monkeypatch, transcribe_fn=mock_fn)

    wav_bytes = create_test_wav(duration_seconds=1.5)
    files = {"audio_file": ("silence.wav", wav_bytes, "audio/wav")}
    data = {"demo": "false", "language_code": "indic-auto"}

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/voice/transcribe", files=files, data=data)

    assert resp.status_code == 200
    body = resp.json()
    assert body["no_speech_detected"] is True
    assert body["transcript"] == ""
    assert body["assistant_dialogue"] is None
    assert body["assistant_speech_text"] is None
    assert body["reasoning_trace"] is None
    assert body["request_metadata"]["audio_rms"] == 0.0


@pytest.mark.anyio
async def test_converse_greeting_does_not_assume_accident():
    """Greeting or mic check must get a warm human greeting without assuming an accident."""
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/voice/converse",
            json={
                "message": "Hello, can you hear me?",
                "language": "en-IN",
                "known_fields": {},
                "history": [],
            },
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["no_speech_detected"] is False
    assert body["reasoning_trace"]["detected_intent"] == "greeting"
    reply_low = body["reply_text"].lower()
    assert "sorry" not in reply_low
    assert "accident" not in reply_low
    assert "<" not in body["reply_text"]


@pytest.mark.anyio
async def test_hindi_greeting_does_not_fill_damage_description():
    """Hindi greeting 'हलो।' must stay a greeting and NEVER leak into damage_description or incident_description."""
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/voice/converse",
            json={
                "message": "हलो।",
                "language": "indic-auto",
                "known_fields": {},
                "history": [],
            },
        )
    assert resp.status_code == 200
    body = resp.json()
    fields_map = {f["name"]: f["value"] for f in body["fields"]}
    assert body["reasoning_trace"]["detected_intent"] == "greeting"
    assert fields_map["damage_description"] is None
    assert body["incident_description"] is None
    assert len(body["missing_fields"]) == 5


@pytest.mark.anyio
async def test_converse_sarvam_105b_strips_legacy_tags(monkeypatch):
    """Sarvam 105B conversational reasoning returns clean reply & strips any legacy <...> markup tags."""
    settings = get_settings()
    secret_sarvam_key = "sk_mock_sarvam_secret_key_for_test_1234"
    monkeypatch.setattr(settings, "sarvam_api_key", SecretStr(secret_sarvam_key))

    llm_json = {
        "intent": "claim_intake",
        "detected_emotion": "distressed_high_impact",
        "empathy_cue": "Checking personal wellbeing after highway skid",
        "safety_check_status": "urgent_safety_inquiry",
        "inferred_cause": "Wet road skid",
        "drivability_assessment": "caution_check_before_riding",
        "plausibility_note": "Consistent wet-road bike skid impact",
        "thought_process": "User sounded shaken about skidding on wet tarmac, so I should ask if they are unhurt first.",
        "extracted_fields": {
            "policy_reference": "KL 07 AB 1234",
            "vehicle_type": "bike",
            "incident_location": "MG Road, Kochi",
            "incident_date": "18th November",
            "damage_description": "Front mudguard cracked",
        },
        "reply_text": "Oh no, skidding on a wet road is scary — are you completely unhurt right now?",
        "speech_text": "<sigh> Oh no, <invalid_emotion> skidding on a wet road is scary <pauses> <slow> are you completely unhurt right now?",
        "speech_rate": 0.94,
        "speech_pitch": 0.97,
    }
    captured = []

    async def _fake_complete(self, **kwargs):
        captured.append(kwargs)
        from app.integrations.sarvam.schemas import SarvamChatResult
        return SarvamChatResult(
            content=json.dumps(llm_json),
            model="sarvam-105b-conversations",
            parsed_json=llm_json,
        )

    monkeypatch.setattr("app.providers.conversation.SarvamChat.complete", _fake_complete)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/voice/converse",
            json={
                "message": "My bike KL 07 AB 1234 skidded near MG Road Kochi on 18th November, front mudguard cracked",
                "language": "en-IN",
                "known_fields": {},
                "history": [],
            },
        )

    assert resp.status_code == 200
    assert len(captured) == 1
    assert captured[0]["model"] == "sarvam-105b-conversations"

    body = resp.json()
    assert secret_sarvam_key not in resp.text
    assert body["reasoning_trace"]["llm_provider"] == "sarvam:sarvam-105b-conversations"
    assert "<" not in body["reply_text"]
    assert "<" not in body["assistant_speech_text"]
    assert body["reasoning_trace"]["applied_audio_tags"] == []
    assert body["reasoning_trace"]["applied_gnani_tags"] == []
    assert body["vehicle_registration"] == "KL-07-AB-1234"
    assert body["claimed_vehicle_type"] == "two_wheeler"
    assert body["is_complete"] is True


@pytest.mark.anyio
async def test_converse_deterministic_when_sarvam_unconfigured(monkeypatch):
    """When SARVAM_API_KEY is missing, conversation uses deterministic local logic (no other LLM fallback)."""
    settings = get_settings()
    monkeypatch.setattr(settings, "sarvam_api_key", None)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/voice/converse",
            json={
                "message": "How long does it usually take to process this?",
                "language": "en-IN",
                "known_fields": {},
                "history": [],
            },
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["reasoning_trace"]["llm_provider"] == "local-cognitive"
    assert body["reply_text"]
    assert "<" not in body["assistant_speech_text"]


@pytest.mark.anyio
async def test_speak_bulbul_v4_strips_markup_tags_and_uses_persona(monkeypatch):
    """Bulbul v4 Flash strips any legacy angle-bracket tags, resolves verified persona, and rejects tag-only strings."""
    synthetic_wav = generate_demo_wav(duration_seconds=0.5)
    b64_wav = base64.b64encode(synthetic_wav).decode("ascii")
    mock_fn = AsyncMock(return_value=SimpleNamespace(request_id="req_tts_clean", audios=[b64_wav]))
    _mock_sarvam_tts(monkeypatch, convert_fn=mock_fn)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        ok_resp = await client.post(
            "/api/voice/speak",
            json={
                "text": "<sigh> Are you okay? <pauses> <bogus_tag> Take your time.",
                "language": "en-IN",
                "speed": 0.94,
                "demo": False,
            },
        )
        tag_only_resp = await client.post(
            "/api/voice/speak",
            json={
                "text": "<sigh> <pauses>",
                "language": "en-IN",
                "demo": False,
            },
        )

    assert ok_resp.status_code == 200
    assert ok_resp.headers["x-claimsathi-voice"] == "sanchita_en_insurance"
    assert ok_resp.headers["x-claimsathi-emotion-tags"] == "none"
    sent_kw = mock_fn.await_args.kwargs
    assert sent_kw["model"] == "bulbul:v4-flash"
    assert sent_kw["speaker"] == "sanchita_en_insurance"
    assert "<sigh>" not in sent_kw["text"]
    assert "<pauses>" not in sent_kw["text"]
    assert "<bogus_tag>" not in sent_kw["text"]
    assert "Are you okay?" in sent_kw["text"]

    assert tag_only_resp.status_code == 400


@pytest.mark.anyio
async def test_converse_sarvam_outage_falls_through_to_deterministic_no_external_fallback(monkeypatch):
    """When Sarvam 105B returns 429/503, NO other external LLM is called; deterministic rules proceed."""
    settings = get_settings()
    monkeypatch.setattr(settings, "sarvam_api_key", SecretStr("sk_mock_sarvam_key_123456"))

    async def _fail_sarvam(self, **kwargs):
        raise SarvamApiError(status_code=429, body="rate limited")

    monkeypatch.setattr("app.providers.conversation.SarvamChat.complete", _fail_sarvam)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.post(
            "/api/v1/voice/converse",
            json={"message": "My Activa KA 01 MJ 4412 skidded near Indiranagar yesterday evening", "language": "en-IN"},
        )
    assert r.status_code == 200
    body = r.json()
    assert body["reasoning_trace"]["llm_provider"] == "local-cognitive"
    assert body["vehicle_registration"] == "KA-01-MJ-4412"


@pytest.mark.anyio
async def test_transcribe_sarvam_402_has_no_alternative_stt_failover(monkeypatch):
    """When Sarvam Saaras v4 returns 402, /api/voice/transcribe returns 402 with NO Groq/Whisper failover."""
    mock_fn = AsyncMock(side_effect=SarvamApiError(status_code=402, body="Out of credits"))
    _mock_sarvam_stt(monkeypatch, transcribe_fn=mock_fn)

    wav_bytes = create_test_wav(duration_seconds=1.2)
    files = {"audio_file": ("test.wav", wav_bytes, "audio/wav")}

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        stt_resp = await client.post("/api/voice/transcribe", files=files, data={"demo": "false", "language_code": "en-IN"})
    assert stt_resp.status_code == 402
    assert stt_resp.json()["detail"]["provider"] == "sarvam"


@pytest.mark.anyio
async def test_telugu_bike_with_bandi_and_bumper_extracts_bike_and_never_leaks_json(monkeypatch):
    """
    1. User says both 'నా బండి' (my vehicle) and 'నా బైక్' (my bike) in Telugu:
       deterministic + conversational turn MUST extract 'bike' (never 'car'), extract
       phonetic plate KA-34-E-19, and set claimed_vehicle_type == 'two_wheeler'.
    2. Generic ambiguous 'నా బండి' with no car/bike word stays None (asks car vs bike).
    3. Truncated / raw JSON returned by an LLM MUST NEVER leak into reply_text or speech_text.
    """
    from app.providers.transcription import extract_claim_fields

    telugu_utterance = (
        "హాయ్, నమస్తే నిన్న ధవళగిరిలో నేను పోతున్నప్పుడు నా బండి యాక్సిడెంట్ అయ్యింది. "
        "నా బైక్ నెంబర్. కేఏ త్రీ ఫోర్ ఈ వన్ నేన్ మరియు నా బండి హెడ్ లైట్ మరియు ఫ్రంట్ బంపర్ రెండు డ్యామేజ్ అయ్యాయి."
    )
    fields, _ = extract_claim_fields(telugu_utterance)
    fmap = {f.name: f.value for f in fields}
    assert fmap["vehicle_type"] == "bike"
    assert fmap["policy_reference"] == "KA-34-E-19"

    ambig_fields, _ = extract_claim_fields("నిన్న నా బండి యాక్సిడెంట్ అయ్యింది")
    ambig_map = {f.name: f.value for f in ambig_fields}
    assert ambig_map["vehicle_type"] is None

    # Simulate truncated raw JSON from Sarvam 105B -> must fall back cleanly to deterministic, NEVER leak JSON!
    settings = get_settings()
    monkeypatch.setattr(settings, "sarvam_api_key", SecretStr("sk_mock_sarvam_key_12345"))

    async def _truncated_sarvam(self, **kwargs):
        from app.integrations.sarvam.schemas import SarvamChatResult
        return SarvamChatResult(
            content='{"intent": "claim_intake", "thought_process": "Internal secret brain note that got cut off',
            model="sarvam-105b-conversations",
            parsed_json=None,
        )

    monkeypatch.setattr("app.providers.conversation.SarvamChat.complete", _truncated_sarvam)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/voice/converse",
            json={"message": telugu_utterance, "language": "te-IN", "known_fields": {}, "history": []},
        )
    assert resp.status_code == 200
    body = resp.json()
    res_map = {f["name"]: f["value"] for f in body["fields"]}
    assert res_map["vehicle_type"] == "bike"
    assert res_map["policy_reference"] == "KA-34-E-19"
    assert body["claimed_vehicle_type"] == "two_wheeler"
    assert "{" not in body["reply_text"]
    assert "thought_process" not in body["reply_text"]
    assert "{" not in body["assistant_speech_text"]


@pytest.mark.anyio
async def test_multilingual_and_mixed_language_accuracy_across_indian_languages():
    """
    Verify accurate phonetic policy/plate extraction, un-guessed vehicle_type,
    attached Indic locatives, and zero substring false positives across
    Hindi, Hinglish, Kannada, Tamil, Marathi, Malayalam, and English.
    """
    from app.providers.transcription import extract_claim_fields
    from app.providers.conversation import _is_pure_greeting_or_mic_check, _sanitize_llm_extracted_fields

    # 1. Hindi (Devanagari phonetic plate + location + yesterday evening + headlight)
    hi_fields, _ = extract_claim_fields(
        "मेरी बाइक नंबर डी एल जीरो वन ए बी चार पांच छह सात का कल शाम नोएडा में एक्सीडेंट हुआ, हेडलाइट टूट गई"
    )
    hi_map = {f.name: f.value for f in hi_fields}
    assert hi_map["vehicle_type"] == "bike"
    assert hi_map["policy_reference"] == "DL-01-AB-4567"
    assert hi_map["incident_location"] == "Noida"
    assert hi_map["incident_date"] == "Yesterday Evening"
    assert hi_map["damage_description"] and "headlight" in hi_map["damage_description"].lower()

    # 2. Hinglish ('double four' digit expansion + mixed terms)
    hg_fields, _ = extract_claim_fields(
        "Meri bike number KA 01 MJ double four one two ka kal shaam Indiranagar mein accident hua, front bumper dent ho gaya"
    )
    hg_map = {f.name: f.value for f in hg_fields}
    assert hg_map["vehicle_type"] == "bike"
    assert hg_map["policy_reference"] == "KA-01-MJ-4412"
    assert hg_map["incident_location"] and "indiranagar" in hg_map["incident_location"].lower()
    assert hg_map["incident_date"] == "Yesterday Evening"
    assert hg_map["damage_description"] and "bumper" in hg_map["damage_description"].lower()

    # 3. Kannada (phonetic plate + attached location + yesterday evening + headlight)
    kn_fields, _ = extract_claim_fields(
        "ನನ್ನ ಬೈಕ್ ನಂಬರ್ ಕೆ ಎ ಥರ್ಟೀ ಫೋರ್ ಟು ಟ್ವೆಂಟಿ ತ್ರೀ ನಿನ್ನೆ ಸಂಜೆ ದಾವಣಗೆರೆಯಲ್ಲಿ ಅಪಘಾತ ಆಯಿತು, ಹೆಡ್‌ಲೈಟ್ ಒಡೆದಿದೆ"
    )
    kn_map = {f.name: f.value for f in kn_fields}
    assert kn_map["vehicle_type"] == "bike"
    assert kn_map["policy_reference"] == "KA-34-223"
    assert kn_map["incident_location"] and "davanagere" in kn_map["incident_location"].lower()
    assert kn_map["incident_date"] == "Yesterday Evening"
    assert kn_map["damage_description"] and "headlight" in kn_map["damage_description"].lower()

    # 4. Tamil (phonetic plate + attached locative + yesterday evening + headlight)
    ta_fields, _ = extract_claim_fields(
        "என் பைக் நம்பர் டி என் ஜீரோ ஒன் ஏ பி நைன் எய்ட் செவன் சிக்ஸ் நேற்று மாலை சென்னையில் விபத்து, ஹெட்லைட் உடைந்தது"
    )
    ta_map = {f.name: f.value for f in ta_fields}
    assert ta_map["vehicle_type"] == "bike"
    assert ta_map["policy_reference"] == "TN-01-AB-9876"
    assert ta_map["incident_location"] and "chennai" in ta_map["incident_location"].lower()
    assert ta_map["incident_date"] == "Yesterday Evening"
    assert ta_map["damage_description"] and "headlight" in ta_map["damage_description"].lower()

    # 5. Marathi (Devanagari phonetic state + digits + attached locative + bumper)
    mr_fields, _ = extract_claim_fields(
        "माझी बाईक नंबर एम एच 12 ए बी 3456 काल संध्याकाळी पुण्यात अपघात झाला, बंपर तुटले"
    )
    mr_map = {f.name: f.value for f in mr_fields}
    assert mr_map["vehicle_type"] == "bike"
    assert mr_map["policy_reference"] == "MH-12-AB-3456"
    assert mr_map["incident_location"] and "pune" in mr_map["incident_location"].lower()
    assert mr_map["incident_date"] == "Yesterday Evening"
    assert mr_map["damage_description"] and "bumper" in mr_map["damage_description"].lower()

    # 6. Malayalam (bike + yesterday + headlight)
    ml_fields, _ = extract_claim_fields(
        "എന്റെ ബൈക്ക് ഇന്നലെ കൊച്ചിയിൽ അപകടം ഉണ്ടായി, ഹെഡ്ലൈറ്റ് പൊട്ടി"
    )
    ml_map = {f.name: f.value for f in ml_fields}
    assert ml_map["vehicle_type"] == "bike"
    assert ml_map["incident_location"] and "kochi" in ml_map["incident_location"].lower()
    assert ml_map["incident_date"] == "Yesterday"
    assert ml_map["damage_description"] and "headlight" in ml_map["damage_description"].lower()

    # 7. Zero substring false positives ('scared' != 'car', 'audio' != 'dio', 'automatically' != 'auto', 'busy' != 'bus', 'Kalyan' != 'kal')
    fp_fields, _ = extract_claim_fields(
        "I am scared near Kalyan Nagar, audio stopped and road was busy automatically"
    )
    fp_map = {f.name: f.value for f in fp_fields}
    assert fp_map["vehicle_type"] is None
    assert fp_map["incident_date"] is None

    # 8. Zero hardcoded defaults for generic gaadi/bandi/vandi or unmentioned damage
    for utt in ("Meri gaadi ka accident hua", "నా బండి యాక్సిడెంట్ అయింది", "என் வண்டி விபத்து", "I am confused whether it is a bike or car"):
        g_fields, _ = extract_claim_fields(utt)
        g_map = {f.name: f.value for f in g_fields}
        assert g_map["vehicle_type"] is None, f"Unexpected vehicle_type for {utt}: {g_map['vehicle_type']}"
        assert g_map["damage_description"] is None, f"Unexpected damage_description for {utt}: {g_map['damage_description']}"

    # 9. Multilingual greetings & LLM sanitizer guards
    for greet in ("வணக்கம்", "नमस्कार", "നമസ്കാരം", "হ্যালো", "ਸਤਿ ਸ੍ਰੀ ਅਕਾਲ", "hello vinipistunda"):
        assert _is_pure_greeting_or_mic_check(greet) is True

    sanitized = _sanitize_llm_extracted_fields({
        "vehicle_type": "bandi",
        "damage_description": "Vehicle accident damage reported",
        "incident_location": "Chennai",
    })
    assert "vehicle_type" not in sanitized
    assert "damage_description" not in sanitized
    assert sanitized["incident_location"] == "Chennai"
    assert _sanitize_llm_extracted_fields({"vehicle_type": "బైక్"})["vehicle_type"] == "bike"
    assert _sanitize_llm_extracted_fields({"vehicle_type": "கார்"})["vehicle_type"] == "car"


@pytest.mark.anyio
async def test_auto_extracts_vehicle_make_model_in_step1_conversation():
    """
    Verify vehicle Make/Model is automatically extracted from Step 1 utterances
    (e.g. 'Pulsar 220' -> 'Bajaj Pulsar 220F', 'Swift' -> 'Maruti Suzuki Swift')
    without substring false positives on 'audio', and kept out of user chat text.
    """
    from app.evidence.cost_estimator import extract_vehicle_make_model

    assert extract_vehicle_make_model("My Pulsar 220 bike met with an accident") == "Bajaj Pulsar 220F"
    assert extract_vehicle_make_model("My Swift car bumper got dented") == "Maruti Suzuki Swift"
    assert extract_vehicle_make_model("The audio stopped automatically") is None

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/voice/converse",
            json={
                "message": "Yesterday my Pulsar 220 bike KA 01 MJ 4412 met with an accident near Indiranagar, headlight broke",
                "language": "en-IN",
                "known_fields": {},
                "history": [],
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["vehicle_make_model"] == "Bajaj Pulsar 220F"
        assert body["claimed_vehicle_type"] == "two_wheeler"


@pytest.mark.anyio
async def test_first_accident_turn_expresses_empathy_safety_reassurance_and_prosody(monkeypatch):
    """
    When a user first reports an accident (even right after a greeting turn):
    1. Safety concern & warm reassurance lead before missing-field collection.
    2. Captures mentioned slots (bike, damage) without fabricating unmentioned slots.
    3. Applies expressive Gnani Timbre v3.0 prosody tags and softened speech_rate (< 1.0)
       strictly in assistant_speech_text while keeping reply_text free of raw tags or JSON.
    """
    settings = get_settings()
    monkeypatch.setattr(settings, "sarvam_api_key", None)

    history_after_greeting = [
        {"sender": "user", "text": "Hello"},
        {"sender": "assistant", "text": "Hey there! Yes, I can hear you loud and clear. How can I help you today?"},
    ]

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/voice/converse",
            json={
                "message": "My bike was suddenly in an accident and got some damage",
                "language": "en-IN",
                "known_fields": {},
                "history": history_after_greeting,
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        fmap = {f["name"]: f["value"] for f in data["fields"]}
        assert fmap["vehicle_type"] == "bike"
        assert "policy_reference" in data["missing_fields"]
        assert "incident_location" in data["missing_fields"]
        assert "incident_date" in data["missing_fields"]

        rt_low = data["reply_text"].lower()
        assert any(w in rt_low for w in ("sorry", "safe", "okay", "worry", "stress"))
        assert "<" not in data["reply_text"] and "{" not in data["reply_text"]
        assert "<" not in data["assistant_speech_text"]
        assert data["reasoning_trace"]["speech_rate"] < 1.0

        # Now verify plain-text speech handling and softened speech_rate when Sarvam 105B returns emotion cue
        monkeypatch.setattr(settings, "sarvam_api_key", SecretStr("sk_mock_empathy_key_1234"))

        async def _mock_sarvam_empathy(self, **kwargs):
            from app.integrations.sarvam.schemas import SarvamChatResult
            payload = {
                "extracted_fields": {"vehicle_type": "bike", "damage_description": "Minor accident damage"},
                "reply_text": "I am so sorry to hear that. Are you safe right now? Don't worry, could you share your bike number when ready?",
                "speech_text": "I am so sorry to hear that. Are you safe right now? Don't worry, could you share your bike number when ready?",
                "intent": "claim_intake",
                "insurance_sector": "motor",
                "detected_emotion": "anxious_roadside",
                "empathy_cue": "Checking user safety first",
                "safety_check_status": "urgent_safety_inquiry",
                "speech_rate": 1.0,
                "speech_pitch": 1.0,
            }
            return SarvamChatResult(
                content=json.dumps(payload),
                model="sarvam-105b-conversations",
                parsed_json=payload,
            )

        monkeypatch.setattr("app.providers.conversation.SarvamChat.complete", _mock_sarvam_empathy)
        r_llm = await client.post(
            "/api/v1/voice/converse",
            json={
                "message": "My bike was suddenly in an accident and got some damage",
                "language": "en-IN",
                "known_fields": {},
                "history": history_after_greeting,
            },
        )
        assert r_llm.status_code == 200
        d_llm = r_llm.json()
        assert "<" not in d_llm["reply_text"]
        assert "<" not in d_llm["assistant_speech_text"]
        assert d_llm["reasoning_trace"]["speech_rate"] < 1.0

    # Vehicle make/model voice capture follows right below without legacy env flags


@pytest.mark.anyio
async def test_vehicle_make_model_voice_capture_without_field_conflicts(monkeypatch):
    """
    Saying 'My bike is Pulsar 220' or 'My bike model is Pulsar 220' (even during follow-up turns
    for policy_reference, incident_date, or incident_location) must:
    1. Capture vehicle_make_model='Bajaj Pulsar 220F' and vehicle_type='bike'.
    2. NEVER pollute policy_reference ('PULSAR220' / 'MT-15'), incident_date ('Pulsar 220'), or incident_location.
    3. Acknowledge the bike model naturally and ask only for the missing field.
    """
    from app.evidence.cost_estimator import extract_vehicle_make_model
    from app.providers.transcription import extract_claim_fields, validate_and_normalize_field_answer

    settings = get_settings()
    monkeypatch.setattr(settings, "sarvam_api_key", None)

    # Multilingual, phonetic STT & hyphenated model checks
    assert extract_vehicle_make_model("My bike model is Pulsar 220") == "Bajaj Pulsar 220F"
    assert extract_vehicle_make_model("My bike is Pulsar 220") == "Bajaj Pulsar 220F"
    assert extract_vehicle_make_model("my bike is impulser two twenty") == "Bajaj Pulsar 220F"
    assert extract_vehicle_make_model("నా బైక్ మోడల్ పల్సర్ 220") == "Bajaj Pulsar 220F"
    assert extract_vehicle_make_model("मेरी बाइक पल्सर २२० है") == "Bajaj Pulsar 220F"
    assert extract_vehicle_make_model("ನನ್ನ ಬೈಕ್ ಪಲ್ಸರ್ 220") == "Bajaj Pulsar 220F"
    assert extract_vehicle_make_model("என் பைக் பல்சர் 220") == "Bajaj Pulsar 220F"
    assert extract_vehicle_make_model("My bike is Yamaha MT-15") == "Yamaha MT-15"

    # MT-15 and Pulsar 220 must NEVER be misread as policy_reference
    f_mt, _ = extract_claim_fields("My bike is Yamaha MT-15")
    f_mt_map = {f.name: f.value for f in f_mt}
    assert f_mt_map["vehicle_type"] == "bike"
    assert f_mt_map["policy_reference"] is None

    f_p220, _ = extract_claim_fields("My bike is Pulsar 220")
    f_p220_map = {f.name: f.value for f in f_p220}
    assert f_p220_map["vehicle_type"] == "bike"
    assert f_p220_map["policy_reference"] is None
    assert f_p220_map["incident_date"] is None
    assert f_p220_map["incident_location"] is None

    # Validate follow-up guards directly for policy_reference, incident_date, incident_location
    for target in ("policy_reference", "incident_date", "incident_location"):
        vr = validate_and_normalize_field_answer(target, "My bike model is Pulsar 220", language="en-IN")
        assert vr["is_valid_for_target"] is False
        assert vr["vehicle_make_model"] == "Bajaj Pulsar 220F"
        assert target not in vr["routed_fields"]

    # End-to-end conversational follow-up when vehicle_type is already known and system expects policy_reference
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.post(
            "/api/v1/voice/converse",
            json={
                "message": "My bike model is Pulsar 220",
                "language": "en-IN",
                "known_fields": {"vehicle_type": "bike", "damage_description": "Headlight broken"},
                "expected_field": "policy_reference",
                "history": [
                    {"sender": "user", "text": "My bike headlight broke"},
                    {"sender": "assistant", "text": "Sorry to hear that, are you safe? Could you share your vehicle registration or policy number?"},
                ],
            },
        )
        assert res.status_code == 200
        body = res.json()
        fmap = {f["name"]: f["value"] for f in body["fields"]}
        assert body["vehicle_make_model"] == "Bajaj Pulsar 220F"
        assert body["motor_slots"]["vehicle_make_model"] == "Bajaj Pulsar 220F"
        assert fmap["vehicle_type"] == "bike"
        assert fmap["policy_reference"] is None
        assert fmap["incident_date"] is None
        assert fmap["incident_location"] is None
        assert "Bajaj Pulsar 220F" in body["reply_text"]






