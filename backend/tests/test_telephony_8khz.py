"""Tests for Stage 5 S5.2: 8 kHz Inbound Phone Channel, Codecs & Eval Gate [S5.2][G-16]."""

from __future__ import annotations

import base64
import io
import math
import struct
import subprocess
import sys
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from starlette.websockets import WebSocketDisconnect

from app.ledger import get_claim_ledger_events
from app.main import app
from app.telephony.codecs import (
    TELEPHONY_SAMPLE_RATE_HZ,
    alaw_to_pcm16,
    mulaw_to_pcm16,
    pcm16_8khz_to_wav_bytes,
    pcm16_to_alaw,
    pcm16_to_mulaw,
    resample_pcm16,
    simulate_8khz_telephone_wav,
    wav_bytes_to_pcm16_8khz,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
transport = ASGITransport(app=app)


def _make_sine_pcm16(freq_hz: float = 440.0, sample_rate: int = 8000, duration_s: float = 0.1) -> bytes:
    n = int(sample_rate * duration_s)
    vals = [int(round(12000.0 * math.sin(2.0 * math.pi * freq_hz * (i / sample_rate)))) for i in range(n)]
    return struct.pack(f"<{n}h", *vals)


def test_g711_mulaw_alaw_codec_and_wav_roundtrip():
    """Pure-Python ITU-T G.711 mu-law/A-law codecs and 8 kHz resampler round-trip accurately."""
    pcm_8k = _make_sine_pcm16(520.0, sample_rate=8000, duration_s=0.1)

    ulaw = pcm16_to_mulaw(pcm_8k)
    assert len(ulaw) == len(pcm_8k) // 2
    pcm_ulaw_back = mulaw_to_pcm16(ulaw)
    assert len(pcm_ulaw_back) == len(pcm_8k)

    alaw = pcm16_to_alaw(pcm_8k)
    assert len(alaw) == len(pcm_8k) // 2
    pcm_alaw_back = alaw_to_pcm16(alaw)
    assert len(pcm_alaw_back) == len(pcm_8k)

    # Check bounded quantization SNR (mean abs error << signal amplitude)
    orig = struct.unpack(f"<{len(pcm_8k) // 2}h", pcm_8k)
    ulaw_s = struct.unpack(f"<{len(pcm_ulaw_back) // 2}h", pcm_ulaw_back)
    alaw_s = struct.unpack(f"<{len(pcm_alaw_back) // 2}h", pcm_alaw_back)
    assert sum(abs(a - b) for a, b in zip(orig, ulaw_s)) / len(orig) < 250
    assert sum(abs(a - b) for a, b in zip(orig, alaw_s)) / len(orig) < 250

    # WAV container & 16 kHz -> 8 kHz resample check
    pcm_16k = _make_sine_pcm16(440.0, sample_rate=16000, duration_s=0.1)
    down = resample_pcm16(pcm_16k, 16000, 8000)
    assert len(down) == len(pcm_8k)

    wav = pcm16_8khz_to_wav_bytes(pcm_8k, sample_rate=TELEPHONY_SAMPLE_RATE_HZ)
    with wave.open(io.BytesIO(wav), "rb") as wf:
        assert wf.getframerate() == 8000
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2

    decoded, rate = wav_bytes_to_pcm16_8khz(wav)
    assert rate == 8000
    assert len(decoded) == len(pcm_8k)

    sim_wav = simulate_8khz_telephone_wav(0.25, seed=7)
    assert sim_wav.startswith(b"RIFF")


@pytest.mark.asyncio
async def test_telephony_disabled_language_blocked():
    """Disabled language (ur-IN) is blocked on both webhook (400) and WS media stream (4400)."""
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/telephony/inbound",
            json={
                "from_number": "+919876543210",
                "language": "ur-IN",
                "codec": "mulaw",
                "demo": True,
            },
        )
        assert resp.status_code == 400
        assert "ur-IN" in resp.json()["detail"]

    with TestClient(app) as tc:
        with tc.websocket_connect("/api/v1/telephony/media/CALL-LANG-CHECK") as ws:
            ws.send_json({"type": "start", "language": "ur-IN", "demo": True})
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["code"] == "LANGUAGE_DISABLED"
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_json()
            assert exc_info.value.code == 4400


@pytest.mark.asyncio
async def test_telephony_inbound_ws_readback_and_idempotent_handoff():
    """Full 8 kHz call flow: inbound webhook -> mulaw stream -> read-back -> ledger -> single WhatsApp handoff."""
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        inbound = await client.post(
            "/api/v1/telephony/inbound",
            json={
                "from_number": "+919876543210",
                "to_did": "+918000000100",
                "language": "en-IN",
                "codec": "mulaw",
                "handoff_channel": "whatsapp",
                "demo": True,
            },
        )
        assert inbound.status_code == 201, inbound.text
        init = inbound.json()
        call_id = init["call_id"]
        claim_id = init["claim_id"]
        assert init["sample_rate_hz"] == 8000
        assert init["codec"] == "mulaw"
        assert "9876543210" not in init["caller_phone_masked"]
        assert init["consent_ledger_seq"] is not None

    ulaw_chunk = pcm16_to_mulaw(_make_sine_pcm16(350.0, sample_rate=8000, duration_s=0.1))
    ulaw_b64 = base64.b64encode(ulaw_chunk).decode("ascii")

    with TestClient(app) as tc:
        with tc.websocket_connect(f"/api/v1/telephony/media/{call_id}") as ws:
            ws.send_json({"type": "start", "language": "en-IN", "codec": "mulaw", "demo": True})
            ready = ws.receive_json()
            assert ready["type"] == "ready"
            assert ready["sample_rate_hz"] == 8000
            assert ready["custom_terms_count"] >= 150

            # Turn 1: caller narrates claim over 8 kHz G.711 mu-law
            ws.send_json({"type": "media", "codec": "mulaw", "payload_b64": ulaw_b64})
            partial = ws.receive_json()
            assert partial["type"] == "partial_transcript"
            assert partial["samples_8khz"] > 0

            ws.send_json(
                {
                    "type": "end_of_speech",
                    "transcript_override": (
                        "My Maruti Suzuki Swift car met with an accident yesterday in Bengaluru. "
                        "Registration KA-05-ZZ-8899, policy TEST-POL-2026-8899."
                    ),
                }
            )
            turn1 = ws.receive_json()
            assert turn1["type"] == "final_turn"
            assert turn1["readback_state"] == "awaiting_confirmation"
            assert turn1["readback_prompt"] is not None
            assert turn1["statement_ledger_seq"] is not None

            tts1 = ws.receive_json()
            assert tts1["type"] == "tts_media"
            assert tts1["sample_rate_hz"] == 8000
            assert tts1["codec"] == "mulaw"
            assert tts1["audio_bytes_len"] > 0

            # Turn 2: caller confirms read-back -> triggers statement_confirmed + WhatsApp handoff
            ws.send_json({"type": "media", "codec": "mulaw", "payload_b64": ulaw_b64})
            _ = ws.receive_json()
            ws.send_json({"type": "end_of_speech", "transcript_override": "Yes, confirmed"})
            turn2 = ws.receive_json()
            assert turn2["type"] == "final_turn"
            assert turn2["readback_confirmed"] is True
            assert turn2["confirmed_ledger_seq"] is not None
            handoff1 = turn2["handoff"]
            assert handoff1 is not None
            assert handoff1["raw_whatsapp_media_blocked"] is True
            assert handoff1["idempotent_replay"] is False
            assert "9876543210" not in handoff1["masked_phone"]

            h_evt = ws.receive_json()
            assert h_evt["type"] == "capture_handoff"
            assert h_evt["session_id"] == handoff1["session_id"]

            tts2 = ws.receive_json()
            assert tts2["type"] == "tts_media"

            # Turn 3: duplicate confirmation MUST be idempotent (same session_id, idempotent_replay=True)
            ws.send_json({"type": "end_of_speech", "transcript_override": "Yes, confirmed", "confirm_readback": True})
            turn3 = ws.receive_json()
            assert turn3["handoff"]["session_id"] == handoff1["session_id"]
            assert turn3["handoff"]["idempotent_replay"] is True
            _ = ws.receive_json()  # capture_handoff
            _ = ws.receive_json()  # tts_media

    # Verify call status endpoint masks raw phone number
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        st = await client.get(f"/api/v1/telephony/calls/{call_id}")
        assert st.status_code == 200
        st_body = st.json()
        assert st_body["readback_confirmed"] is True
        assert "9876543210" not in st_body["caller_phone_masked"]
        assert st_body["handoff"]["session_id"] == handoff1["session_id"]

    # Verify immutable evidence_ledger rows emitted
    events = await get_claim_ledger_events(claim_id)
    ev_types = [e["event_type"] for e in events]
    assert "consent_recorded" in ev_types
    assert "statement_recorded" in ev_types
    assert "statement_confirmed" in ev_types


def test_eval_telephony_8khz_slice_gate_passes(tmp_path: Path):
    """eval/run_eval.py --mode full --slice telephony_8khz passes >=0.95 F1 & >=0.98 readback EM for all 5 languages."""
    out_dir = tmp_path / "tel_eval"
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "eval" / "run_eval.py"),
            "--mode",
            "full",
            "--slice",
            "telephony_8khz",
            "--output-dir",
            str(out_dir),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "Voice Slice Gate  : slice=telephony_8khz, status=PASS" in proc.stdout
    for lang in ("en-IN", "hi-IN", "kn-IN", "te-IN", "ta-IN"):
        assert f"[PASS] {lang}:" in proc.stdout
