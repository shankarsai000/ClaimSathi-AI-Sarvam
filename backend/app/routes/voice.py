"""
Voice API routes for ClaimSathi AI.
Backed exclusively by Sarvam AI (Saaras v4 STT + Bulbul v4 Flash TTS + Sarvam 105B).
"""

import base64
import hashlib
import io
import json
import time
import wave
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile, WebSocket, WebSocketDisconnect
from ..audio_utils import compute_wav_rms_energy, validate_audio_file
from ..auth import DEFAULT_ORG_ID, get_optional_user, get_user_org_id
from ..config import get_settings
from ..database import get_organisation_processing_mode
from ..i18n import assert_language_enabled, is_language_enabled, normalize_language_code
from ..observability import (
    observe_stage_latency,
    record_cost_entry,
    record_provider_failure,
)
from ..privacy import IndiaResidencyViolationError
from ..models import (
    ConverseTurnRequest,
    ConverseTurnResponse,
    EvidenceNarrationRequest,
    EvidenceNarrationResponse,
    ExtractSlotsRequest,
    ExtractSlotsResponse,
    SpeechSynthesizeRequest,
    VoiceReadbackConfirmRequest,
    VoiceTranscribeResponse,
)
from ..providers.conversation import (
    FIELD_ORDER,
    build_claim_fields_state,
    build_readback_prompt,
    has_meaningful_words,
    parse_readback_response,
    process_conversational_turn,
)
from ..providers.custom_terms import get_custom_terms
from ..providers.speech import (
    MockSpeechProvider,
    SarvamSpeechProvider,
)
from ..providers.transcription import (
    MockTranscriptionProvider,
    SarvamTranscriptionProvider,
    detect_conversation_language,
    extract_claim_fields,
    extract_multimodal_slots,
    generate_assistant_dialogue,
    generate_code_mixed_slot_reply,
    generate_evidence_narration,
)

router = APIRouter(prefix="/voice", tags=["Voice"])
v1_voice_router = APIRouter(prefix="/v1/voice", tags=["Voice v1"])

live_stt = SarvamTranscriptionProvider()
mock_stt = MockTranscriptionProvider()

live_tts = SarvamSpeechProvider()
mock_tts = MockSpeechProvider()


@router.post("/transcribe", response_model=VoiceTranscribeResponse)
async def transcribe_audio_file(
    audio_file: UploadFile = File(..., description="Uploaded audio file (.wav, .mp3, .ogg, .flac, .aac, .m4a)"),
    demo: bool = Form(False, description="Explicit demo mode flag"),
    language_code: Optional[str] = Form(None, description="Optional language override (e.g. hi-IN)"),
    known_fields_json: Optional[str] = Form(None, description="Optional JSON map of already-captured fields"),
    known_motor_slots_json: Optional[str] = Form(None, description="Optional JSON map of Group A motor slots"),
    history_json: Optional[str] = Form(None, description="Optional JSON array of prior turns"),
    expected_field: Optional[str] = Form(None, description="Optional field currently being answered"),
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """
    Transcribe spoken claim audio using Sarvam Saaras v4 STT.
    Enforces a 30-second duration limit and supported Indic audio formats.
    Returns transcript, model info, detected language, and stateful conversational reply.
    """
    settings = get_settings()
    if language_code and language_code.strip().lower() != "indic-auto":
        assert_language_enabled(language_code, allow_auto=True)
    org_id = get_user_org_id(current_user) if current_user else None
    org_mode = await get_organisation_processing_mode(org_id) if org_id else None

    filename = audio_file.filename or "recording.wav"
    raw_bytes = await audio_file.read()

    # Validate audio format, size, and duration (30s limit)
    normalized_mime, detected_duration = validate_audio_file(
        filename=filename,
        content_type=audio_file.content_type,
        audio_bytes=raw_bytes,
        max_duration_seconds=settings.max_audio_duration_seconds,
        max_size_bytes=settings.max_audio_upload_size_bytes,
    )

    # Route to either Demo or Live provider
    if demo:
        # Explicit demo mode requested by caller (used by automated tests only)
        result = await mock_stt.transcribe(
            audio_bytes=raw_bytes,
            filename=filename,
            content_type=normalized_mime,
            language_code=language_code,
        )
    # Live Sarvam Saaras v4 STT — no alternative external provider fallback
    else:
        stt_started = time.perf_counter()
        try:
            result = await live_stt.transcribe(
                audio_bytes=raw_bytes,
                filename=filename,
                content_type=normalized_mime,
                language_code=language_code,
                processing_mode=org_mode,
            )
            observe_stage_latency("stt", time.perf_counter() - stt_started, status="ok")
            await record_cost_entry(
                organisation_id=org_id or DEFAULT_ORG_ID,
                claim_id=None,
                stage="stt",
                provider="sarvam-saaras-v4",
                model=str(result.get("model") or settings.sarvam_stt_model),
                units=float(detected_duration or 1.0),
            )
        except IndiaResidencyViolationError as exc:
            observe_stage_latency("stt", time.perf_counter() - stt_started, status="blocked")
            record_provider_failure("stt", "sarvam-saaras-v4", "IndiaResidencyViolationError")
            raise HTTPException(status_code=403, detail=str(exc))
        except HTTPException as stt_exc:
            observe_stage_latency("stt", time.perf_counter() - stt_started, status="error")
            record_provider_failure("stt", "sarvam-saaras-v4", f"HTTP_{stt_exc.status_code}")
            raise

    # Attach detected duration and audio RMS energy to request metadata if available
    if detected_duration is not None:
        result["request_metadata"]["duration_seconds"] = round(detected_duration, 2)
    audio_rms = compute_wav_rms_energy(raw_bytes)
    if audio_rms is not None:
        result["request_metadata"]["audio_rms"] = audio_rms

    known_fields = None
    history = None
    if known_fields_json:
        try:
            parsed_kf = json.loads(known_fields_json)
            if isinstance(parsed_kf, dict):
                known_fields = parsed_kf
        except Exception:
            known_fields = None
    known_motor_slots = None
    if known_motor_slots_json:
        try:
            parsed_ms = json.loads(known_motor_slots_json)
            if isinstance(parsed_ms, dict):
                known_motor_slots = parsed_ms
        except Exception:
            known_motor_slots = None
    if history_json:
        try:
            parsed_h = json.loads(history_json)
            if isinstance(parsed_h, list):
                history = parsed_h
        except Exception:
            history = None

    raw_transcript = (result.get("transcript") or "").strip()
    if not has_meaningful_words(raw_transcript):
        prev_known = {
            k: (known_fields.get(k) or None) if isinstance(known_fields, dict) else None
            for k in FIELD_ORDER
        }
        resolved_lang = result.get("detected_language") or (
            language_code if (language_code and language_code != "indic-auto") else "en-IN"
        )
        preserved_fields, preserved_missing = build_claim_fields_state(prev_known, resolved_lang)
        return VoiceTranscribeResponse(
            transcript="",
            model=result["model"],
            detected_language=resolved_lang,
            is_mock=result["is_mock"],
            request_metadata=result["request_metadata"],
            fields=preserved_fields,
            missing_fields=preserved_missing,
            assistant_dialogue=None,
            assistant_speech_text=None,
            assistant_language=resolved_lang,
            claimed_vehicle_type=None,
            vehicle_registration=prev_known.get("policy_reference"),
            damage_keywords=[],
            incident_description=prev_known.get("damage_description"),
            reasoning_trace=None,
            no_speech_detected=True,
        )

    try:
        conv = await process_conversational_turn(
            message=raw_transcript,
            language=result.get("detected_language") or language_code or "indic-auto",
            known_fields=known_fields,
            history=history,
            expected_field=expected_field,
            known_motor_slots=known_motor_slots,
            processing_mode=org_mode,
            organisation_id=org_id,
        )
    except IndiaResidencyViolationError as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    return VoiceTranscribeResponse(
        transcript=raw_transcript,
        model=result["model"],
        detected_language=conv["assistant_language"],
        is_mock=result["is_mock"],
        request_metadata=result["request_metadata"],
        fields=conv["fields"],
        missing_fields=conv["missing_fields"],
        assistant_dialogue=conv["reply_text"],
        assistant_speech_text=conv.get("assistant_speech_text") or conv["reply_text"],
        assistant_language=conv["assistant_language"],
        claimed_vehicle_type=conv.get("claimed_vehicle_type"),
        vehicle_make_model=conv.get("vehicle_make_model"),
        vehicle_registration=conv.get("vehicle_registration"),
        claimed_registration=conv.get("claimed_registration"),
        motor_slots=conv.get("motor_slots"),
        damage_keywords=conv.get("damage_keywords", []),
        incident_description=conv.get("incident_description"),
        reasoning_trace=conv.get("reasoning_trace"),
        no_speech_detected=conv.get("no_speech_detected", False),
    )


@router.post("/converse", response_model=ConverseTurnResponse)
@v1_voice_router.post("/converse", response_model=ConverseTurnResponse)
async def converse_with_claim_assistant(
    request: ConverseTurnRequest,
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """
    Stateful multi-turn conversational intake endpoint.
    Remembers already-provided details (`known_fields`) and generates a natural,
    non-repetitive human response asking only for genuinely missing info.
    """
    org_id = get_user_org_id(current_user) if current_user else None
    try:
        res = await process_conversational_turn(
            message=request.message,
            language=request.language,
            known_fields=request.known_fields,
            history=request.history,
            expected_field=request.expected_field,
            known_motor_slots=request.known_motor_slots,
            organisation_id=org_id,
            readback_state=request.readback_state,
            claim_id=request.claim_id,
            actor_id=current_user.get("sub") if current_user else "claimant",
        )
    except IndiaResidencyViolationError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    return ConverseTurnResponse(**res)


@router.post("/extract-slots", response_model=ExtractSlotsResponse)
@v1_voice_router.post("/extract-slots", response_model=ExtractSlotsResponse)
async def extract_voice_slots(request: ExtractSlotsRequest):
    """
    Extract structured vehicle/damage/registration slots from code-mixed Indic text/speech
    and return a concise, empathetic roadside voice reply (<35 words, zero markdown).
    """
    raw_text = request.text.strip()
    if not raw_text:
        raise HTTPException(status_code=400, detail="Text input is required.")

    resolved_lang = detect_conversation_language(raw_text, request.language)
    slots = extract_multimodal_slots(raw_text, language_hint=request.language or resolved_lang)
    fields, missing = extract_claim_fields(raw_text)
    dialogue_info = generate_assistant_dialogue(
        transcript=raw_text,
        fields=fields,
        missing_fields=missing,
        detected_language=resolved_lang,
    )
    concise_reply = generate_code_mixed_slot_reply(
        slots=slots,
        language_hint=request.language if (request.language and request.language != "indic-auto") else slots.get("detected_language"),
    )
    return ExtractSlotsResponse(
        transcript=raw_text,
        claimed_vehicle_type=slots.get("claimed_vehicle_type"),
        vehicle_make_model=slots.get("vehicle_make_model"),
        vehicle_registration=slots.get("vehicle_registration"),
        claimed_registration=slots.get("claimed_registration"),
        motor_slots=slots.get("motor_slots"),
        damage_keywords=slots.get("damage_keywords", []),
        incident_description=slots.get("incident_description") or raw_text,
        detected_language=slots.get("detected_language") or resolved_lang,
        reply_text=concise_reply,
        fields=fields,
        missing_fields=missing,
        assistant_dialogue=concise_reply,
        assistant_speech_text=concise_reply,
        assistant_language=dialogue_info["language"],
    )


@router.post("/narrate-evidence", response_model=EvidenceNarrationResponse)
@v1_voice_router.post("/narrate-evidence", response_model=EvidenceNarrationResponse)
async def narrate_evidence_verdict(request: EvidenceNarrationRequest):
    """
    Generate natural spoken Indic/code-mixed narration for evidence verification outcomes.
    Concise (<40 words, no markdown/symbols) and clear for TTS audio playback.
    """
    result = generate_evidence_narration(
        decision=request.decision,
        claimed_vehicle_type=request.claimed_vehicle_type,
        detected_vehicle_category=request.detected_vehicle_category,
        vehicle_category_mismatch=request.vehicle_category_mismatch,
        total_estimated_inr=request.total_estimated_inr,
        damages=request.damages,
        language=request.language,
        reasons=request.reasons,
    )
    return EvidenceNarrationResponse(**result)


@router.post("/speak")
async def synthesize_speech(
    request: SpeechSynthesizeRequest,
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """
    Synthesize text into WAV speech using Sarvam Bulbul v4 Flash TTS.
    Returns binary WAV audio with Content-Type: audio/wav.
    Never silently substitutes mock audio when a live request fails.
    """
    if request.demo:
        # Explicit demo mode requested
        audio_bytes = await mock_tts.synthesize(
            text=request.text,
            language=request.language,
            voice=request.voice,
            speed=request.speed,
        )
        return Response(
            content=audio_bytes,
            media_type="audio/wav",
            headers={
                "X-ClaimSathi-Provider": "MockSpeech-Demo",
                "X-ClaimSathi-Demo": "true",
            },
        )

    # Live Sarvam Bulbul v4 Flash TTS (enforces India-only residency allowlist when active)
    org_id = get_user_org_id(current_user) if current_user else None
    org_mode = await get_organisation_processing_mode(org_id) if org_id else None
    tts_started = time.perf_counter()
    try:
        audio_bytes = await live_tts.synthesize(
            text=request.text,
            language=request.language,
            voice=request.voice,
            speed=request.speed,
            sample_rate_hz=24000,
            processing_mode=org_mode,
        )
        observe_stage_latency("tts", time.perf_counter() - tts_started, status="ok")
        settings = get_settings()
        await record_cost_entry(
            organisation_id=org_id or DEFAULT_ORG_ID,
            claim_id=None,
            stage="tts",
            provider="sarvam-bulbul-v4-flash",
            model=settings.sarvam_tts_model,
            units=float(len(request.text or "")),
        )
    except IndiaResidencyViolationError as exc:
        observe_stage_latency("tts", time.perf_counter() - tts_started, status="blocked")
        record_provider_failure("tts", "sarvam-bulbul-v4-flash", "IndiaResidencyViolationError")
        raise HTTPException(status_code=403, detail=str(exc))
    except Exception as exc:
        observe_stage_latency("tts", time.perf_counter() - tts_started, status="error")
        record_provider_failure("tts", "sarvam-bulbul-v4-flash", type(exc).__name__)
        raise

    settings = get_settings()
    effective_voice = live_tts.resolve_effective_voice(request.voice, language=request.language)
    return Response(
        content=audio_bytes,
        media_type="audio/wav",
        headers={
            "X-ClaimSathi-Provider": f"Sarvam-Bulbul-{settings.sarvam_tts_model}",
            "X-ClaimSathi-Voice": effective_voice,
            "X-ClaimSathi-Emotion-Tags": "none",
            "X-ClaimSathi-Demo": "false",
        },
    )


def _pcm16_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = 16000, channels: int = 1) -> bytes:
    """Wrap raw PCM16 chunks in a valid RIFF/WAV container (or return as-is if already WAV)."""
    if pcm_bytes[:4] == b"RIFF" and len(pcm_bytes) > 44:
        return pcm_bytes
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes if pcm_bytes else b"\x00\x00" * 160)
    return buf.getvalue()


@v1_voice_router.post("/readback/confirm")
async def confirm_voice_readback_endpoint(
    payload: VoiceReadbackConfirmRequest,
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """Explicit voice read-back confirmation / slot correction logging statement events [S3.8]."""
    norm_lang = assert_language_enabled(payload.language, allow_auto=False)
    org_id = get_user_org_id(current_user) if current_user else DEFAULT_ORG_ID
    actor_id = (current_user.get("sub") if current_user else None) or "claimant"
    parsed = parse_readback_response(payload.utterance, payload.fields, lang=norm_lang)

    updated_fields = dict(payload.fields or {})
    if parsed["action"] == "corrected":
        updated_fields.update(parsed["corrected_fields"])
    elif parsed["action"] == "clear_and_reprompt":
        for k in parsed["cleared_fields"]:
            updated_fields[k] = None

    statement_ledger_seq: Optional[int] = None
    confirmed_ledger_seq: Optional[int] = None
    next_prompt: Optional[str] = None
    if parsed["action"] == "confirmed":
        if payload.claim_id:
            from ..ledger import append_ledger_event
            from ..prompts import DEFAULT_INTAKE_PROMPT_VERSION

            now_iso = datetime.now(timezone.utc).isoformat()
            native_text = (payload.native_transcript or payload.working_translation_english or "").strip()
            rec_entry = await append_ledger_event(
                organisation_id=org_id,
                claim_id=payload.claim_id,
                event_type="statement_recorded",
                actor_id=actor_id,
                payload={
                    "native_transcript": native_text,
                    "native_language": norm_lang,
                    "original_audio_s3_key": payload.original_audio_s3_key,
                    "original_audio_sha256": payload.original_audio_sha256,
                    "working_translation_english": (payload.working_translation_english or native_text),
                    "translation_type": "machine_translation",
                    "mt_provider": payload.mt_provider or "claimsathi-local-nlu",
                    "mt_model": payload.mt_model or "deterministic-slot-normalizer-v1",
                    "mt_prompt_version": payload.mt_prompt_version or DEFAULT_INTAKE_PROMPT_VERSION,
                    "recorded_at": now_iso,
                },
            )
            statement_ledger_seq = int(rec_entry["seq"])
            conf_entry = await append_ledger_event(
                organisation_id=org_id,
                claim_id=payload.claim_id,
                event_type="statement_confirmed",
                actor_id=actor_id,
                payload={
                    "statement_ledger_seq": statement_ledger_seq,
                    "native_language": norm_lang,
                    "confirmed_fields": updated_fields,
                    "confirmation_utterance": payload.utterance.strip(),
                    "confirmed_at": now_iso,
                },
            )
            confirmed_ledger_seq = int(conf_entry["seq"])
    else:
        next_prompt = build_readback_prompt(updated_fields, norm_lang)

    return {
        "action": parsed["action"],
        "readback_state": parsed["next_state"],
        "statement_confirmed": parsed["action"] == "confirmed",
        "updated_fields": updated_fields,
        "corrected_fields": parsed["corrected_fields"],
        "cleared_fields": parsed["cleared_fields"],
        "readback_prompt": next_prompt,
        "language": norm_lang,
        "statement_ledger_seq": statement_ledger_seq,
        "statement_confirmed_ledger_seq": confirmed_ledger_seq,
    }


@v1_voice_router.websocket("/stream")
async def voice_streaming_websocket(websocket: WebSocket):
    """Streaming STT + Conversational Turn + First-Audio TTS WebSocket Proxy [S3.9].

    Protocol frames (JSON or binary PCM16):
      - Client -> Server JSON `{"type": "start", "language": "hi-IN", "demo": true, "claim_id": "...", "known_fields": {...}}`
      - Client -> Server binary PCM chunks OR JSON `{"type": "audio_chunk", "data_b64": "...", "partial_hint": "..."}`
      - Client -> Server JSON `{"type": "end_of_speech", "transcript_override": "..."}`
    """
    await websocket.accept()
    settings = get_settings()
    session_lang = "en-IN"
    demo_mode = False
    claim_id: Optional[str] = None
    org_id = DEFAULT_ORG_ID
    actor_id = "claimant"
    known_fields: Dict[str, Optional[str]] = {}
    history: list[Dict[str, str]] = []
    readback_state: Optional[str] = None
    pcm_buffer = bytearray()
    chunk_count = 0
    custom_terms = get_custom_terms(session_lang)

    try:
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                break

            if msg.get("bytes") is not None:
                pcm_buffer.extend(msg["bytes"])
                chunk_count += 1
                await websocket.send_json(
                    {
                        "type": "partial_transcript",
                        "chunk_index": chunk_count,
                        "bytes_received": len(pcm_buffer),
                        "text": f"[buffering chunk {chunk_count}]",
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
                req_lang = str(frame.get("language") or "indic-auto")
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
                session_lang = "en-IN" if req_lang.lower() == "indic-auto" else normalize_language_code(req_lang)
                demo_mode = bool(frame.get("demo", False))
                claim_id = frame.get("claim_id") or None
                org_id = str(frame.get("organisation_id") or DEFAULT_ORG_ID)
                actor_id = str(frame.get("actor_id") or "claimant")
                known_fields = dict(frame.get("known_fields") or {})
                history = list(frame.get("history") or [])
                readback_state = frame.get("readback_state")
                custom_terms = get_custom_terms(session_lang)
                await websocket.send_json(
                    {
                        "type": "ready",
                        "language": session_lang,
                        "streaming_stt_model": settings.sarvam_stt_model,
                        "custom_terms_count": len(custom_terms),
                        "custom_terms_sample": custom_terms[:10],
                    }
                )
                continue

            if ftype == "audio_chunk":
                b64 = frame.get("data_b64") or ""
                if b64:
                    pcm_buffer.extend(base64.b64decode(b64))
                chunk_count += 1
                await websocket.send_json(
                    {
                        "type": "partial_transcript",
                        "chunk_index": chunk_count,
                        "bytes_received": len(pcm_buffer),
                        "text": str(frame.get("partial_hint") or f"[buffering chunk {chunk_count}]"),
                    }
                )
                continue

            if ftype == "end_of_speech":
                eos_started = time.perf_counter()
                wav_bytes = _pcm16_to_wav_bytes(bytes(pcm_buffer))
                audio_sha256 = hashlib.sha256(wav_bytes).hexdigest()
                audio_s3_key: Optional[str] = None

                if claim_id:
                    try:
                        from ..storage import get_storage_service

                        storage = get_storage_service()
                        obj_ref = await storage.put_original_evidence(
                            org_id=org_id,
                            claim_id=claim_id,
                            evidence_id=f"AUD-{audio_sha256[:8].upper()}",
                            filename="statement_stream.wav",
                            data_bytes=wav_bytes,
                            content_type="audio/wav",
                        )
                        audio_s3_key = obj_ref.key
                        audio_sha256 = obj_ref.sha256
                    except Exception:
                        audio_s3_key = None

                transcript_override = (frame.get("transcript_override") or "").strip()
                if demo_mode or transcript_override:
                    final_transcript = transcript_override or (
                        "My car bumper is scratched near Indiranagar, Bengaluru."
                    )
                    stt_model = "mock-stream-demo"
                else:
                    prior_ctx = " ".join(str(h.get("text") or "") for h in history[-4:])[:500]
                    stt_res = await live_stt.transcribe(
                        audio_bytes=wav_bytes,
                        filename="statement_stream.wav",
                        content_type="audio/wav",
                        language_code=session_lang,
                        prior_context=prior_ctx,
                    )
                    final_transcript = str(stt_res.get("transcript") or "").strip()
                    stt_model = str(stt_res.get("model") or settings.sarvam_stt_model)

                conv = await process_conversational_turn(
                    message=final_transcript,
                    language=session_lang,
                    known_fields=known_fields,
                    history=history,
                    organisation_id=org_id if claim_id else None,
                    readback_state=readback_state,
                    claim_id=claim_id,
                    actor_id=actor_id,
                )

                ledger_seq: Optional[int] = None
                if claim_id:
                    try:
                        from ..ledger import append_ledger_event
                        from ..prompts import DEFAULT_INTAKE_PROMPT_VERSION

                        entry = await append_ledger_event(
                            organisation_id=org_id,
                            claim_id=claim_id,
                            event_type="statement_recorded",
                            actor_id=actor_id,
                            payload={
                                "native_transcript": final_transcript,
                                "native_language": session_lang,
                                "original_audio_s3_key": audio_s3_key,
                                "original_audio_sha256": audio_sha256,
                                "working_translation_english": str(conv.get("incident_description") or final_transcript),
                                "translation_type": "machine_translation",
                                "mt_provider": stt_model,
                                "mt_model": settings.sarvam_stt_model,
                                "mt_prompt_version": DEFAULT_INTAKE_PROMPT_VERSION,
                                "custom_terms_count": len(custom_terms),
                                "recorded_at": datetime.now(timezone.utc).isoformat(),
                            },
                        )
                        ledger_seq = int(entry["seq"])
                    except Exception:
                        ledger_seq = None

                await websocket.send_json(
                    {
                        "type": "final_turn",
                        "transcript": final_transcript,
                        "language": session_lang,
                        "reply_text": conv.get("reply_text"),
                        "known_fields": conv.get("known_fields"),
                        "missing_fields": conv.get("missing_fields"),
                        "readback_state": conv.get("readback_state"),
                        "readback_prompt": conv.get("readback_prompt"),
                        "original_audio_s3_key": audio_s3_key,
                        "original_audio_sha256": audio_sha256,
                        "statement_ledger_seq": ledger_seq,
                        "custom_terms_count": len(custom_terms),
                    }
                )

                # Synthesize first reply audio byte and report EOS -> first audio latency
                tts_text = str(conv.get("readback_prompt") or conv.get("reply_text") or "Thank you.")
                if demo_mode:
                    tts_bytes = await mock_tts.synthesize(text=tts_text, language=session_lang)
                else:
                    tts_bytes = await live_tts.synthesize(text=tts_text, language=session_lang)
                eos_to_first_audio_ms = round((time.perf_counter() - eos_started) * 1000.0, 2)
                observe_stage_latency("voice_stream_turn", eos_to_first_audio_ms / 1000.0, status="ok")

                await websocket.send_json(
                    {
                        "type": "tts_audio_chunk",
                        "media_type": "audio/wav",
                        "audio_bytes_len": len(tts_bytes),
                        "audio_b64": base64.b64encode(tts_bytes[:4096]).decode("ascii"),
                        "eos_to_first_audio_ms": eos_to_first_audio_ms,
                    }
                )
                pcm_buffer.clear()
                chunk_count = 0
                if frame.get("close_after", False):
                    await websocket.close(code=1000)
                    return
    except WebSocketDisconnect:
        return

