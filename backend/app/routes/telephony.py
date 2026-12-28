"""8 kHz Inbound Phone Channel & Streaming Media Bridge [S5.2][G-16].

Endpoints:
- POST /api/v1/telephony/inbound             — Inbound call webhook (Exotel/Ozonetel/Twilio India compatible)
- WS   /api/v1/telephony/media/{call_id}     — 8 kHz mu-law/A-law/PCM16 WebSocket media stream
- GET  /api/v1/telephony/calls/{call_id}     — PII-masked call session status & handoff state

Routes telephone audio into the identical shared `process_conversational_turn`,
read-back confirmation (`build_readback_prompt` / `parse_readback_response`),
WORM audio vault, and `evidence_ledger` used by web voice intake.
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
from datetime import datetime, timezone
from typing import Any, Dict, Literal, Optional
from uuid import uuid4

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from ..auth import DEFAULT_ORG_ID
from ..config import get_settings
from ..database import get_claim, get_db_conn, insert_claim, log_audit_event, update_claim_record
from ..evidence.vehicle_identity import mask_pii_value
from ..i18n import (
    assert_language_enabled,
    get_privacy_notice,
    is_language_enabled,
    normalize_language_code,
)
from ..ledger import append_ledger_event
from ..models import ClaimRecord, ClaimStatus
from ..observability import observe_stage_latency
from ..providers.conversation import (
    build_readback_prompt,
    parse_readback_response,
    process_conversational_turn,
)
from ..providers.custom_terms import get_custom_terms
from ..providers.speech import MockSpeechProvider, SarvamSpeechProvider
from ..providers.transcription import SarvamTranscriptionProvider
from ..telephony.codecs import (
    TELEPHONY_SAMPLE_RATE_HZ,
    decode_telephony_frame,
    encode_telephony_frame,
    pcm16_8khz_to_wav_bytes,
    wav_bytes_to_pcm16_8khz,
)
from ..telephony.notifications import TelephonyNotificationAdapter

v1_telephony_router = APIRouter(prefix="/v1/telephony", tags=["Inbound 8kHz Telephony (S5.2)"])

_telephony_stt = SarvamTranscriptionProvider()
_telephony_tts = SarvamSpeechProvider()
_telephony_mock_tts = MockSpeechProvider()
_notification_adapter = TelephonyNotificationAdapter()

# Active call sessions indexed by call_id (strictly PII-masked metadata only in API outputs)
_CALL_SESSIONS: Dict[str, Dict[str, Any]] = {}

_GREETINGS: Dict[str, str] = {
    "en-IN": "Welcome to ClaimSathi AI. Please describe your vehicle accident, registration number, policy number, and date.",
    "hi-IN": "क्लेमसाथी एआई में आपका स्वागत है। कृपया अपनी गाड़ी के हादसे, नंबर, पॉलिसी नंबर और तारीख की जानकारी दें।",
    "kn-IN": "ಕ್ಲೇಮ್‌ಸಾಥಿ ಎಐಗೆ ಸ್ವಾಗತ. ದಯವಿಟ್ಟು ನಿಮ್ಮ ವಾಹನ ಅಪಘಾತ, ನಂಬರ್, ಪಾಲಿಸಿ ಸಂಖ್ಯೆ ಮತ್ತು ದಿನಾಂಕ ತಿಳಿಸಿ.",
    "te-IN": "క్లెయిమ్‌సాథీ ఏఐకి స్వాగతం. దయచేసి మీ వాహన ప్రమాదం, నంబర్, పాలసీ నంబర్ మరియు తేదీ చెప్పండి.",
    "ta-IN": "கிளைம்சாத்தி ஏஐக்கு வரவேற்கிறோம். தயவுசெய்து உங்கள் வாகன விபத்து, எண், பாலிசி எண் மற்றும் தேதியைச் சொல்லுங்கள்.",
}


class TelephonyInboundRequest(BaseModel):
    call_sid: Optional[str] = Field(default=None, max_length=128)
    from_number: str = Field(..., min_length=6, max_length=24)
    to_did: str = Field(default="+918000000100", max_length=24)
    organisation_id: str = Field(default=DEFAULT_ORG_ID, max_length=64)
    language: str = Field(default="en-IN", max_length=16)
    codec: Literal["mulaw", "alaw", "pcm16"] = Field(default="mulaw")
    handoff_channel: Literal["whatsapp", "sms"] = Field(default="whatsapp")
    demo: bool = Field(default=False)


def _get_public_call_view(session: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "call_id": session["call_id"],
        "claim_id": session["claim_id"],
        "organisation_id": session["organisation_id"],
        "caller_phone_masked": session["caller_phone_masked"],
        "to_did": session["to_did"],
        "language": session["language"],
        "sample_rate_hz": TELEPHONY_SAMPLE_RATE_HZ,
        "codec": session["codec"],
        "handoff_channel": session["handoff_channel"],
        "readback_state": session["readback_state"],
        "readback_confirmed": session["readback_confirmed"],
        "known_fields": dict(session["known_fields"]),
        "turns": int(session["turns"]),
        "ledger_seqs": list(session["ledger_seqs"]),
        "handoff": session["handoff"],
        "created_at": session["created_at"],
    }


@v1_telephony_router.post("/inbound", status_code=201)
async def handle_inbound_call(payload: TelephonyInboundRequest):
    """Initialize an 8 kHz inbound telephone intake session and emit ledger consent start."""
    norm_lang = assert_language_enabled(payload.language, allow_auto=True)
    if norm_lang.lower() == "indic-auto":
        norm_lang = "en-IN"
    else:
        norm_lang = normalize_language_code(norm_lang)

    org_id = payload.organisation_id.strip() or DEFAULT_ORG_ID
    async with get_db_conn() as conn:
        org_exists = await conn.fetchval("SELECT 1 FROM organisations WHERE id = $1", org_id)
    if not org_exists:
        raise HTTPException(status_code=404, detail=f"Organisation '{org_id}' not found.")

    call_id = f"CALL-{uuid4().hex[:10].upper()}"
    claim_id = f"CS-TEL-{uuid4().hex[:8].upper()}"
    now_iso = datetime.now(timezone.utc).isoformat()
    masked_phone = mask_pii_value(payload.from_number.strip(), 4)
    actor_id = f"telephony:{masked_phone}"

    # Create draft claim awaiting telephone narration
    claim = await insert_claim(
        ClaimRecord(
            id=claim_id,
            customer_id="USR-100001",
            organisation_id=org_id,
            policy_reference=f"PENDING-TEL-{call_id[-6:]}",
            insurer_name="Pending Intake",
            policy_type="Comprehensive Motor Policy",
            incident_date=now_iso[:10],
            incident_location="Pending Phone Narration",
            vehicle_type="car",
            damage_description="Inbound 8 kHz phone intake in progress.",
            transcript="Inbound 8 kHz phone intake initialized.",
            people_involved="1",
            injuries_reported="none",
            status=ClaimStatus.INTAKE_IN_PROGRESS,
        )
    )

    notice = get_privacy_notice(norm_lang)
    consent_entry = await append_ledger_event(
        organisation_id=org_id,
        claim_id=claim.id,
        event_type="consent_recorded",
        actor_id=actor_id,
        payload={
            "consent_id": f"CNS-TEL-{uuid4().hex[:8].upper()}",
            "consent_type": "dpdp_intake",
            "capture_channel": "telephony_8khz",
            "call_id": call_id,
            "caller_phone_masked": masked_phone,
            "sample_rate_hz": TELEPHONY_SAMPLE_RATE_HZ,
            "codec": payload.codec,
            "language": notice["language"],
            "privacy_notice_version": notice["privacy_notice_version"],
            "shown_or_played_hash": notice["sha256"],
            "withdrawn": False,
            "timestamp": now_iso,
        },
    )

    session: Dict[str, Any] = {
        "call_id": call_id,
        "call_sid": payload.call_sid,
        "claim_id": claim.id,
        "organisation_id": org_id,
        "user_id": "USR-100001",
        "actor_id": actor_id,
        "caller_phone_raw": payload.from_number.strip(),
        "caller_phone_masked": masked_phone,
        "to_did": payload.to_did,
        "language": norm_lang,
        "codec": payload.codec,
        "handoff_channel": payload.handoff_channel,
        "demo": bool(payload.demo),
        "known_fields": {},
        "history": [],
        "readback_state": None,
        "readback_confirmed": False,
        "turns": 0,
        "ledger_seqs": [int(consent_entry["seq"])],
        "handoff": None,
        "created_at": now_iso,
    }
    _CALL_SESSIONS[call_id] = session

    await log_audit_event(
        user_id=actor_id,
        organisation_id=org_id,
        claim_id=claim.id,
        action="TELEPHONY_INBOUND_CALL_STARTED",
        details=(
            f"Inbound 8 kHz call '{call_id}' started for claim '{claim.id}' "
            f"(caller={masked_phone}, lang={norm_lang}, codec={payload.codec})."
        ),
        resource_type="claim",
        resource_id=claim.id,
        outcome="SUCCESS",
    )

    return {
        "call_id": call_id,
        "claim_id": claim.id,
        "organisation_id": org_id,
        "caller_phone_masked": masked_phone,
        "language": norm_lang,
        "sample_rate_hz": TELEPHONY_SAMPLE_RATE_HZ,
        "codec": payload.codec,
        "handoff_channel": payload.handoff_channel,
        "websocket_url": f"/api/v1/telephony/media/{call_id}",
        "greeting_prompt": _GREETINGS.get(norm_lang, _GREETINGS["en-IN"]),
        "consent_ledger_seq": int(consent_entry["seq"]),
    }


@v1_telephony_router.get("/calls/{call_id}")
async def get_telephony_call_status(call_id: str):
    """Return PII-masked status, extracted fields, ledger sequences & handoff link."""
    session = _CALL_SESSIONS.get(call_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"Telephony call '{call_id}' not found.")
    return _get_public_call_view(session)


@v1_telephony_router.websocket("/media/{call_id}")
async def telephony_media_websocket(websocket: WebSocket, call_id: str):
    """Bidirectional 8 kHz telephone media WebSocket routed into shared intake logic."""
    await websocket.accept()
    settings = get_settings()
    session = _CALL_SESSIONS.get(call_id)
    if session is None:
        # Allow inline start initialization if call_id wasn't pre-created via webhook
        session = {
            "call_id": call_id,
            "call_sid": None,
            "claim_id": None,
            "organisation_id": DEFAULT_ORG_ID,
            "user_id": "USR-100001",
            "actor_id": f"telephony:{call_id}",
            "caller_phone_raw": "+919000000000",
            "caller_phone_masked": "******0000",
            "to_did": "+918000000100",
            "language": "en-IN",
            "codec": "mulaw",
            "handoff_channel": "whatsapp",
            "demo": False,
            "known_fields": {},
            "history": [],
            "readback_state": None,
            "readback_confirmed": False,
            "turns": 0,
            "ledger_seqs": [],
            "handoff": None,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        _CALL_SESSIONS[call_id] = session

    pcm_8khz_buf = bytearray()
    custom_terms = get_custom_terms(session["language"])

    try:
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                break

            if msg.get("bytes") is not None:
                pcm_chunk = decode_telephony_frame(msg["bytes"], session["codec"])
                pcm_8khz_buf.extend(pcm_chunk)
                await websocket.send_json(
                    {
                        "type": "partial_transcript",
                        "call_id": call_id,
                        "sample_rate_hz": TELEPHONY_SAMPLE_RATE_HZ,
                        "samples_8khz": len(pcm_8khz_buf) // 2,
                    }
                )
                continue

            raw_text = msg.get("text")
            if not raw_text:
                continue
            try:
                frame = json.loads(raw_text)
            except Exception:
                await websocket.send_json({"type": "error", "detail": "Invalid JSON frame."})
                continue

            ftype = str(frame.get("type") or "").strip().lower()
            if ftype == "start":
                req_lang = str(frame.get("language") or session["language"])
                if not is_language_enabled(req_lang, allow_auto=True):
                    await websocket.send_json(
                        {
                            "type": "error",
                            "code": "LANGUAGE_DISABLED",
                            "detail": f"Language '{req_lang}' is currently disabled by the language capability gate.",
                        }
                    )
                    await websocket.close(code=4400)
                    return
                session["language"] = "en-IN" if req_lang.lower() == "indic-auto" else normalize_language_code(req_lang)
                if frame.get("codec") in ("mulaw", "alaw", "pcm16"):
                    session["codec"] = frame["codec"]
                if "demo" in frame:
                    session["demo"] = bool(frame["demo"])
                if frame.get("handoff_channel") in ("whatsapp", "sms"):
                    session["handoff_channel"] = frame["handoff_channel"]
                custom_terms = get_custom_terms(session["language"])
                await websocket.send_json(
                    {
                        "type": "ready",
                        "call_id": call_id,
                        "claim_id": session["claim_id"],
                        "language": session["language"],
                        "sample_rate_hz": TELEPHONY_SAMPLE_RATE_HZ,
                        "codec": session["codec"],
                        "streaming_stt_model": settings.sarvam_stt_model,
                        "custom_terms_count": len(custom_terms),
                    }
                )
                continue

            if ftype in ("media", "audio_chunk"):
                codec = str(frame.get("codec") or session["codec"])
                b64 = str(frame.get("payload_b64") or frame.get("data_b64") or "")
                if b64:
                    raw_media = base64.b64decode(b64)
                    pcm_8khz_buf.extend(decode_telephony_frame(raw_media, codec))
                await websocket.send_json(
                    {
                        "type": "partial_transcript",
                        "call_id": call_id,
                        "sample_rate_hz": TELEPHONY_SAMPLE_RATE_HZ,
                        "samples_8khz": len(pcm_8khz_buf) // 2,
                    }
                )
                continue

            if ftype == "end_of_speech":
                eos_started = time.perf_counter()
                lang = session["language"]
                codec = session["codec"]
                claim_id = session["claim_id"]
                org_id = session["organisation_id"]
                actor_id = session["actor_id"]

                wav_8k = pcm16_8khz_to_wav_bytes(bytes(pcm_8khz_buf), sample_rate=TELEPHONY_SAMPLE_RATE_HZ)
                audio_sha256 = hashlib.sha256(wav_8k).hexdigest()
                audio_s3_key: Optional[str] = None
                if claim_id and len(pcm_8khz_buf) > 0:
                    try:
                        from ..storage import get_storage_service

                        obj_ref = await get_storage_service().put_original_evidence(
                            org_id=org_id,
                            claim_id=claim_id,
                            evidence_id=f"TEL-{audio_sha256[:8].upper()}",
                            filename="telephony_8khz_turn.wav",
                            data_bytes=wav_8k,
                            content_type="audio/wav",
                        )
                        audio_s3_key = obj_ref.key
                        audio_sha256 = obj_ref.sha256
                    except Exception:
                        audio_s3_key = None

                transcript_override = str(frame.get("transcript_override") or "").strip()
                if session["demo"] or transcript_override:
                    final_transcript = transcript_override or (
                        "My Maruti Suzuki Swift car bumper got dented yesterday in Bengaluru. "
                        "Registration KA-05-ZZ-4421, policy TEST-POL-2026-8001."
                    )
                    stt_model = "mock-telephony-8khz-demo"
                else:
                    prior_ctx = " ".join(str(h.get("text") or "") for h in session["history"][-4:])[:500]
                    stt_res = await _telephony_stt.transcribe(
                        audio_bytes=wav_8k,
                        filename="telephony_8khz_turn.wav",
                        content_type="audio/wav",
                        language_code=lang,
                        prior_context=prior_ctx,
                    )
                    final_transcript = str(stt_res.get("transcript") or "").strip()
                    stt_model = str(stt_res.get("model") or settings.sarvam_stt_model)

                session["turns"] += 1
                session["history"].append({"sender": "user", "text": final_transcript})

                readback_confirmed_now = False
                reply_text = ""
                readback_prompt: Optional[str] = None

                if session["readback_state"] == "awaiting_confirmation" or bool(frame.get("confirm_readback")):
                    rb = parse_readback_response(final_transcript, session["known_fields"], lang=lang)
                    if rb["action"] == "confirmed":
                        session["readback_state"] = "confirmed"
                        session["readback_confirmed"] = True
                        readback_confirmed_now = True
                        reply_text = (
                            "Thank you for confirming. I am sending a single-use live capture link "
                            f"to {session['caller_phone_masked']} via {session['handoff_channel']}."
                        )
                    elif rb["action"] == "corrected":
                        session["known_fields"].update(rb["corrected_fields"])
                        session["readback_state"] = "awaiting_confirmation"
                        readback_prompt = build_readback_prompt(session["known_fields"], lang)
                        reply_text = readback_prompt
                    else:
                        session["readback_state"] = "awaiting_confirmation"
                        readback_prompt = build_readback_prompt(session["known_fields"], lang)
                        reply_text = readback_prompt
                else:
                    conv = await process_conversational_turn(
                        message=final_transcript,
                        language=lang,
                        known_fields=session["known_fields"],
                        history=session["history"][:-1],
                        organisation_id=org_id if claim_id else None,
                        readback_state=session["readback_state"],
                        claim_id=claim_id,
                        actor_id=actor_id,
                    )
                    merged = dict(session["known_fields"])
                    for k, v in (conv.get("known_fields") or {}).items():
                        if v is not None and str(v).strip():
                            merged[k] = str(v).strip()
                    session["known_fields"] = merged
                    raw_rb_state = conv.get("readback_state")
                    if raw_rb_state == "awaiting_confirmation" or (
                        merged.get("policy_reference") or merged.get("claimed_registration")
                    ):
                        session["readback_state"] = "awaiting_confirmation"
                    else:
                        session["readback_state"] = raw_rb_state
                    readback_prompt = conv.get("readback_prompt") or (
                        build_readback_prompt(merged, lang) if session["readback_state"] == "awaiting_confirmation" else None
                    )
                    reply_text = str(readback_prompt or conv.get("reply_text") or "Thank you.")

                session["history"].append({"sender": "assistant", "text": reply_text})

                stmt_seq: Optional[int] = None
                confirm_seq: Optional[int] = None
                if claim_id:
                    try:
                        from ..prompts import DEFAULT_INTAKE_PROMPT_VERSION

                        entry = await append_ledger_event(
                            organisation_id=org_id,
                            claim_id=claim_id,
                            event_type="statement_recorded",
                            actor_id=actor_id,
                            payload={
                                "channel": "telephony_8khz",
                                "call_id": call_id,
                                "sample_rate_hz": TELEPHONY_SAMPLE_RATE_HZ,
                                "codec": codec,
                                "native_transcript": final_transcript,
                                "native_language": lang,
                                "original_audio_s3_key": audio_s3_key,
                                "original_audio_sha256": audio_sha256,
                                "mt_provider": stt_model,
                                "mt_model": settings.sarvam_stt_model,
                                "mt_prompt_version": DEFAULT_INTAKE_PROMPT_VERSION,
                                "recorded_at": datetime.now(timezone.utc).isoformat(),
                            },
                        )
                        stmt_seq = int(entry["seq"])
                        session["ledger_seqs"].append(stmt_seq)

                        if readback_confirmed_now:
                            c_entry = await append_ledger_event(
                                organisation_id=org_id,
                                claim_id=claim_id,
                                event_type="statement_confirmed",
                                actor_id=actor_id,
                                payload={
                                    "channel": "telephony_8khz",
                                    "call_id": call_id,
                                    "confirmed_fields": dict(session["known_fields"]),
                                    "language": lang,
                                    "confirmed_at": datetime.now(timezone.utc).isoformat(),
                                },
                            )
                            confirm_seq = int(c_entry["seq"])
                            session["ledger_seqs"].append(confirm_seq)
                    except Exception:
                        pass

                handoff_payload: Optional[Dict[str, Any]] = session.get("handoff")
                if readback_confirmed_now and claim_id:
                    # Persist extracted intake fields back to draft claim
                    try:
                        existing_claim = await get_claim(claim_id)
                        if existing_claim:
                            kf = session["known_fields"]
                            updates: Dict[str, Any] = {
                                "transcript": " ".join(
                                    h["text"] for h in session["history"] if h["sender"] == "user"
                                ),
                            }
                            if kf.get("policy_reference"):
                                updates["policy_reference"] = kf["policy_reference"]
                            if kf.get("claimed_registration"):
                                updates["claimed_registration"] = kf["claimed_registration"]
                            if kf.get("incident_location"):
                                updates["incident_location"] = kf["incident_location"]
                            if kf.get("incident_date"):
                                updates["incident_date"] = kf["incident_date"]
                            if kf.get("vehicle_type"):
                                updates["vehicle_type"] = kf["vehicle_type"]
                            if kf.get("vehicle_make_model"):
                                updates["vehicle_make_model"] = kf["vehicle_make_model"]
                            await update_claim_record(claim_id, updates)
                    except Exception:
                        pass

                    handoff_payload = await _notification_adapter.dispatch_live_capture_handoff(
                        call_id=call_id,
                        claim_id=claim_id,
                        organisation_id=org_id,
                        user_id=session["user_id"],
                        recipient_phone=session["caller_phone_raw"],
                        channel=session["handoff_channel"],
                        language=lang,
                    )
                    session["handoff"] = handoff_payload

                await websocket.send_json(
                    {
                        "type": "final_turn",
                        "call_id": call_id,
                        "claim_id": claim_id,
                        "transcript": final_transcript,
                        "language": lang,
                        "sample_rate_hz": TELEPHONY_SAMPLE_RATE_HZ,
                        "reply_text": reply_text,
                        "known_fields": dict(session["known_fields"]),
                        "readback_state": session["readback_state"],
                        "readback_prompt": readback_prompt,
                        "readback_confirmed": session["readback_confirmed"],
                        "original_audio_s3_key": audio_s3_key,
                        "original_audio_sha256": audio_sha256,
                        "statement_ledger_seq": stmt_seq,
                        "confirmed_ledger_seq": confirm_seq,
                        "handoff": handoff_payload,
                    }
                )

                if handoff_payload and readback_confirmed_now:
                    await websocket.send_json(
                        {
                            "type": "capture_handoff",
                            **handoff_payload,
                        }
                    )

                # Synthesize native TTS and transcode cleanly to 8 kHz telephony codec
                if session["demo"]:
                    tts_wav = await _telephony_mock_tts.synthesize(text=reply_text, language=lang)
                else:
                    tts_wav = await _telephony_tts.synthesize(text=reply_text, language=lang)
                pcm_8k_tts, _ = wav_bytes_to_pcm16_8khz(tts_wav)
                encoded_tts = encode_telephony_frame(pcm_8k_tts, codec)
                eos_ms = round((time.perf_counter() - eos_started) * 1000.0, 2)
                observe_stage_latency("telephony_8khz_turn", eos_ms / 1000.0, status="ok")

                await websocket.send_json(
                    {
                        "type": "tts_media",
                        "call_id": call_id,
                        "sample_rate_hz": TELEPHONY_SAMPLE_RATE_HZ,
                        "codec": codec,
                        "audio_bytes_len": len(encoded_tts),
                        "audio_b64": base64.b64encode(encoded_tts[:4096]).decode("ascii"),
                        "eos_to_first_audio_ms": eos_ms,
                    }
                )

                pcm_8khz_buf.clear()
                if frame.get("close_after", False):
                    await websocket.close(code=1000)
                    return
    except WebSocketDisconnect:
        return
