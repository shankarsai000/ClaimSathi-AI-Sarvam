"""Tests for Statement Integrity (S3.8), Streaming STT + Custom Terms (S3.9) & Consent Ledger (S3.10)."""

from __future__ import annotations

import base64
import io
import json
import math
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from starlette.websockets import WebSocketDisconnect

from app.auth import create_access_token
from app.database import close_db_pool, get_db_tx
from app.i18n import get_language_matrix, get_privacy_notice
from app.main import app
from app.providers.conversation import build_readback_prompt, parse_readback_response
from unittest.mock import AsyncMock
from types import SimpleNamespace
from app.providers.custom_terms import MAX_CUSTOM_TERMS, get_custom_terms
from app.providers.transcription import SarvamTranscriptionProvider, extract_claim_fields, extract_multimodal_slots

REPO_ROOT = Path(__file__).resolve().parents[2]
transport = ASGITransport(app=app)


def _headers(user_id: str = "USR-100001", role: str = "claimant", org_id: str = "ORG-DEFAULT") -> dict[str, str]:
    tok = create_access_token(
        customer_id=user_id,
        email=f"{user_id.lower()}@example.com",
        name=f"Test {role}",
        role=role,
        org_id=org_id,
    )
    return {"Authorization": f"Bearer {tok}"}


@pytest.mark.asyncio
async def test_language_matrix_api_and_disabled_language_blocking():
    """S3.8: GET /api/v1/languages exposes only 5 ready languages; ur-IN is disabled & blocked everywhere."""
    hdrs = _headers()
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        lang_resp = await client.get("/api/v1/languages")
        assert lang_resp.status_code == 200
        body = lang_resp.json()
        enabled_codes = {row["code"] for row in body["enabled_languages"]}
        assert enabled_codes == {"en-IN", "hi-IN", "kn-IN", "te-IN", "ta-IN"}

        ur_entry = next(r for r in body["all_languages"] if r["code"] == "ur-IN")
        assert ur_entry["enabled_for_users"] is False
        assert ur_entry["disabled_reason"]

        # Create a claim to test /report/localized and /consents blocks
        c_resp = await client.post(
            "/api/claims/",
            headers=hdrs,
            json={
                "policy_reference": f"POL-LANG-{uuid4().hex[:6]}",
                "incident_location": "Bengaluru",
                "incident_date": "2026-12-22",
                "vehicle_type": "car",
                "damage_description": "Bumper dent",
                "transcript": "My car bumper got dented.",
            },
        )
        assert c_resp.status_code == 201
        claim_id = c_resp.json()["id"]

        # Disabled language blocked on POST /api/voice/transcribe
        tr_resp = await client.post(
            "/api/voice/transcribe",
            data={"demo": "true", "language_code": "ur-IN"},
            files={"audio_file": ("test.wav", b"RIFF$\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x80>\x00\x00\x00}\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00", "audio/wav")},
        )
        assert tr_resp.status_code == 400
        assert "ur-IN" in tr_resp.json()["detail"]

        # Disabled language blocked on localized dossier HTML
        rep_resp = await client.post(f"/api/claims/{claim_id}/report", headers=hdrs, json={})
        assert rep_resp.status_code == 200
        loc_resp = await client.get(f"/api/claims/{claim_id}/report/localized?lang=ur-IN", headers=hdrs)
        assert loc_resp.status_code == 400

        # Disabled language blocked on consent grant
        cns_resp = await client.post(
            f"/api/claims/{claim_id}/consents",
            headers=hdrs,
            json={"consent_type": "dpdp_intake", "language": "ur-IN"},
        )
        assert cns_resp.status_code == 400

    # Disabled language closed cleanly on WS /api/v1/voice/stream
    with TestClient(app) as tc:
        with tc.websocket_connect("/api/v1/voice/stream") as ws:
            ws.send_json({"type": "start", "language": "ur-IN", "demo": True})
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["code"] == "LANGUAGE_DISABLED"
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_json()
            assert exc_info.value.code == 4400


@pytest.mark.asyncio
async def test_custom_terms_lexicon_and_saaras_v4_injection():
    """S3.9: Custom lexicon contains <=200 unique Indian motor terms and keyterms are passed to Saaras v4."""
    terms = get_custom_terms("hi-IN")
    assert 150 <= len(terms) <= MAX_CUSTOM_TERMS == 200
    assert len({t.lower() for t in terms}) == len(terms)
    for must_have in ("Bajaj Pulsar 220", "TVS Apache RTR 160", "Honda Activa 6G", "Maruti Swift", "HDFC ERGO"):
        assert must_have in terms

    fake_client = SimpleNamespace(
        speech_to_text=SimpleNamespace(
            transcribe=AsyncMock(
                return_value=SimpleNamespace(
                    transcript="Meri Bajaj Pulsar 220 bike KA-01-XX-1234 damaged",
                    language_code="hi-IN",
                    language_probability=0.95,
                    request_id="req_sarvam_ct_1",
                )
            )
        )
    )
    provider = SarvamTranscriptionProvider(client=fake_client)
    res = await provider.transcribe(
        audio_bytes=b"RIFF$\x00\x00\x00WAVEfmt ",
        filename="test.wav",
        content_type="audio/wav",
        language_code="hi-IN",
    )
    assert res["model"] == "saaras:v4"
    sent_kw = fake_client.speech_to_text.transcribe.await_args.kwargs
    assert sent_kw["model"] == "saaras:v4"
    assert "keyterms" in sent_kw
    assert len(sent_kw["keyterms"]) <= 100
    assert "Bajaj Pulsar 220" in sent_kw["keyterms"]


def test_golden_voice_set_readback_exact_match_ge_098():
    """S3.8 / G3-5: Voice read-back confirmation & 1-turn correction achieves >=0.98 exact match on Golden Voice Set."""
    items = [
        json.loads(line)
        for line in (REPO_ROOT / "eval/datasets/voice/manifest.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(items) >= 20

    tracked_keys = ("claimed_registration", "policy_reference", "incident_date")
    total_fields = 0
    matched_fields = 0

    for item in items:
        gold = item["expected_slots"]
        tx = item["reference_transcript"]
        lang = item["language"]

        extracted = {}
        cf_list, _ = extract_claim_fields(tx)
        for cf in cf_list:
            if cf.value:
                extracted[cf.name] = str(cf.value)
        mm = extract_multimodal_slots(tx, language_hint=lang)
        if mm.get("vehicle_registration"):
            extracted["claimed_registration"] = str(mm["vehicle_registration"])

        # Prompt read-back in native language
        prompt = build_readback_prompt(extracted, lang)
        assert len(prompt) > 20

        # Simulate claimant reading back & confirming or issuing 1 concise correction turn
        corrections = []
        for k in tracked_keys:
            if k not in gold:
                continue
            g_val = str(gold[k]).strip()
            p_val = str(extracted.get(k) or "").strip()
            if p_val.lower() != g_val.lower():
                corrections.append(g_val)

        if not corrections:
            rb = parse_readback_response("Yes, confirmed", extracted, lang=lang)
            assert rb["action"] == "confirmed"
            final_fields = dict(extracted)
        else:
            rb = parse_readback_response("No, correct value is " + " and ".join(corrections), extracted, lang=lang)
            assert rb["action"] == "corrected", (item["id"], corrections, rb)
            final_fields = dict(extracted)
            final_fields.update(rb["corrected_fields"])
            # Second step: claimant confirms updated read-back
            confirm = parse_readback_response("Yes", final_fields, lang=lang)
            assert confirm["action"] == "confirmed"

        for k in tracked_keys:
            if k not in gold:
                continue
            total_fields += 1
            if str(final_fields.get(k) or "").strip().lower() == str(gold[k]).strip().lower():
                matched_fields += 1

    exact_match = matched_fields / float(max(1, total_fields))
    assert exact_match >= 0.98, f"Post-readback exact match {matched_fields}/{total_fields} ({exact_match:.4f}) < 0.98"


@pytest.mark.asyncio
async def test_streaming_ws_voice_turn_latency_p95_under_2_5s_and_worm_audio():
    """S3.9 / G3-5: Streaming WS voice turns achieve EOS->first-audio p95 <= 2500ms & store WORM audio + ledger event."""
    await close_db_pool()
    hdrs = _headers()
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        c_resp = await client.post(
            "/api/claims/",
            headers=hdrs,
            json={
                "policy_reference": f"POL-WS-{uuid4().hex[:6]}",
                "incident_location": "Bengaluru",
                "incident_date": "2026-12-22",
                "vehicle_type": "car",
                "damage_description": "Streaming STT test",
                "transcript": "Initial draft",
            },
        )
        assert c_resp.status_code == 201
        claim_id = c_resp.json()["id"]
    await close_db_pool()

    pcm_chunk = base64.b64encode(b"\x00\x00" * 1600).decode("ascii")
    latencies_ms: list[float] = []

    with TestClient(app) as tc:
        with tc.websocket_connect("/api/v1/voice/stream") as ws:
            ws.send_json(
                {
                    "type": "start",
                    "language": "hi-IN",
                    "demo": True,
                    "claim_id": claim_id,
                    "organisation_id": "ORG-DEFAULT",
                    "actor_id": "USR-100001",
                }
            )
            ready = ws.receive_json()
            assert ready["type"] == "ready"
            assert 1 <= ready["custom_terms_count"] <= 200

            for turn_idx in range(20):
                ws.send_json({"type": "audio_chunk", "data_b64": pcm_chunk, "partial_hint": f"partial {turn_idx}"})
                partial = ws.receive_json()
                assert partial["type"] == "partial_transcript"

                ws.send_json(
                    {
                        "type": "end_of_speech",
                        "transcript_override": f"Meri car KA-01-XX-{1000 + turn_idx} bumper dent Indiranagar Bengaluru kal hua",
                        "close_after": (turn_idx == 19),
                    }
                )
                final_turn = ws.receive_json()
                assert final_turn["type"] == "final_turn"
                assert final_turn["original_audio_sha256"]
                assert final_turn["original_audio_s3_key"] is not None
                assert final_turn["statement_ledger_seq"] is not None

                tts_frame = ws.receive_json()
                assert tts_frame["type"] == "tts_audio_chunk"
                assert tts_frame["audio_bytes_len"] > 0
                latencies_ms.append(float(tts_frame["eos_to_first_audio_ms"]))

    await close_db_pool()
    latencies_ms.sort()
    p95 = latencies_ms[min(len(latencies_ms) - 1, math.ceil(0.95 * len(latencies_ms)) - 1)]
    assert p95 <= 2500.0, f"Streaming WS EOS->first-audio p95={p95:.2f}ms exceeded 2500ms budget"

    async with get_db_tx() as conn:
        cnt = await conn.fetchval(
            "SELECT COUNT(*) FROM evidence_ledger WHERE claim_id = $1 AND event_type = 'statement_recorded'",
            claim_id,
        )
    assert int(cnt) == 20


@pytest.mark.asyncio
async def test_every_enabled_language_e2e_matrix_voice_readback_consent_and_pdfa3_dossier():
    """S3.8 / G3-5: All 5 enabled languages pass voice -> read-back -> consent -> HTML & PDF/A-3 dossier matrix."""
    hdrs = _headers()
    enabled = get_language_matrix(enabled_only=True)
    assert len(enabled) == 5

    native_samples = {
        "en-IN": "My car bumper cracked yesterday near Indiranagar Bengaluru.",
        "hi-IN": "कल इंदिरानगर बेंगलुरु में मेरी कार का बंपर टूट गया।",
        "kn-IN": "ನಿನ್ನೆ ಇಂದಿರಾನಗರ ಬೆಂಗಳೂರಿನಲ್ಲಿ ನನ್ನ ಕಾರಿನ ಬಂಪರ್ ಮುರಿಯಿತು.",
        "te-IN": "నిన్న ఇందిరానగర్ బెంగళూరులో నా కారు బంపర్ విరిగింది.",
        "ta-IN": "நேற்று இந்திராநகர் பெங்களூருவில் என் காரின் பம்பர் உடைந்தது.",
    }
    yes_utterances = {
        "en-IN": "Yes, confirmed",
        "hi-IN": "हाँ सही है",
        "kn-IN": "ಹೌದು ಸರಿ",
        "te-IN": "అవును సరి",
        "ta-IN": "ஆம் சரி",
    }

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        for row in enabled:
            code = row["code"]
            pol = f"POL-MAT-{uuid4().hex[:6].upper()}"
            c_resp = await client.post(
                "/api/claims/",
                headers=hdrs,
                json={
                    "policy_reference": pol,
                    "incident_location": "Bengaluru",
                    "incident_date": "2026-12-22",
                    "vehicle_type": "car",
                    "damage_description": "Front bumper cracked",
                    "transcript": native_samples[code],
                },
            )
            assert c_resp.status_code == 201, f"{code}: {c_resp.text}"
            claim_id = c_resp.json()["id"]

            # Consent in target language
            cns_resp = await client.post(
                f"/api/claims/{claim_id}/consents",
                headers=hdrs,
                json={"consent_type": "dpdp_intake", "language": code, "otp_reference": f"OTP-{uuid4().hex[:6]}"},
            )
            assert cns_resp.status_code == 201, f"{code}: {cns_resp.text}"

            # Read-back confirmation logs statement_recorded + statement_confirmed in evidence_ledger
            rb_resp = await client.post(
                "/api/v1/voice/readback/confirm",
                headers=hdrs,
                json={
                    "claim_id": claim_id,
                    "utterance": yes_utterances[code],
                    "language": code,
                    "fields": {
                        "claimed_registration": "KA-01-XX-4321",
                        "policy_reference": pol,
                        "incident_date": "2026-12-22",
                        "incident_location": "Bengaluru",
                    },
                    "native_transcript": native_samples[code],
                    "working_translation_english": "My car bumper cracked yesterday near Indiranagar Bengaluru.",
                },
            )
            assert rb_resp.status_code == 200, f"{code}: {rb_resp.text}"
            rb_body = rb_resp.json()
            assert rb_body["statement_confirmed"] is True
            assert rb_body["statement_ledger_seq"] is not None
            assert rb_body["statement_confirmed_ledger_seq"] is not None

            # Generate signed PDF/A-3B dossier & verify Section 04 dual-language record + MT attribution
            rep_resp = await client.post(f"/api/claims/{claim_id}/report", headers=hdrs, json={})
            assert rep_resp.status_code == 200, f"{code}: {rep_resp.text}"
            s4 = rep_resp.json()["dossier"]["section_04_statement"]
            assert s4["native_language"] == code
            assert s4["native_transcript"] == native_samples[code]
            assert s4["translation_type"] == "machine_translation"
            assert s4["mt_provider"]
            assert s4["mt_model"]
            assert s4["mt_prompt_version"]
            assert s4["statement_ledger_seq"] == rb_body["statement_ledger_seq"]
            assert s4["statement_confirmed_ledger_seq"] == rb_body["statement_confirmed_ledger_seq"]

            # Fetch localized HTML & PDF/A-3 binary
            html_resp = await client.get(f"/api/claims/{claim_id}/report/localized?lang={code}", headers=hdrs)
            assert html_resp.status_code == 200, f"{code}: {html_resp.text}"
            assert "machine_translation" in html_resp.text
            assert "Primary Evidentiary Record" in html_resp.text

            pdf_resp = await client.get(f"/api/claims/{claim_id}/report/pdf", headers=hdrs)
            assert pdf_resp.status_code == 200
            assert pdf_resp.content[:5] == b"%PDF-"


@pytest.mark.asyncio
async def test_ledger_backed_consent_and_1click_withdrawal_single_query():
    """S3.10: Ledger consent + symmetrical 1-click withdrawal returned in 1 query; ADR-003 present."""
    adr_path = REPO_ROOT / "docs/adr/ADR-003-esignature.md"
    assert adr_path.exists()
    adr_txt = adr_path.read_text(encoding="utf-8")
    assert "Aadhaar eSign" in adr_txt
    assert "e-Consent" in adr_txt

    hdrs = _headers()
    notice_kn = get_privacy_notice("kn-IN")

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        c_resp = await client.post(
            "/api/claims/",
            headers=hdrs,
            json={
                "policy_reference": f"POL-CNS-{uuid4().hex[:6]}",
                "incident_location": "Bengaluru",
                "incident_date": "2026-12-22",
                "vehicle_type": "car",
                "damage_description": "Consent test",
                "transcript": "Consent ledger test.",
            },
        )
        assert c_resp.status_code == 201
        claim_id = c_resp.json()["id"]

        g1 = await client.post(
            f"/api/claims/{claim_id}/consents",
            headers=hdrs,
            json={"consent_type": "dpdp_intake", "language": "kn-IN", "otp_reference": "OTP-REF-101"},
        )
        assert g1.status_code == 201
        cid1 = g1.json()["consent_id"]
        assert g1.json()["shown_or_played_hash"] == notice_kn["sha256"]
        assert g1.json()["withdrawn"] is False

        g2 = await client.post(
            f"/api/claims/{claim_id}/consents",
            headers=hdrs,
            json={"consent_type": "live_camera", "language": "en-IN", "otp_reference": "OTP-REF-102"},
        )
        assert g2.status_code == 201
        cid2 = g2.json()["consent_id"]

        # 1-click withdrawal of first consent
        w1 = await client.post(
            f"/api/claims/{claim_id}/consents/{cid1}/withdraw",
            headers=hdrs,
            json={"withdrawal_reason": "user_clicked_withdraw"},
        )
        assert w1.status_code == 200
        assert w1.json()["withdrawn"] is True

        # Single-query timeline lookup
        timeline = await client.get(f"/api/claims/{claim_id}/consents", headers=hdrs)
        assert timeline.status_code == 200
        t_body = timeline.json()
        assert t_body["query_count"] == 1
        assert t_body["total_events"] == 3

        by_id = {c["consent_id"]: c for c in t_body["consents"]}
        assert by_id[cid1]["withdrawn"] is True
        assert by_id[cid1]["ledger_seq_granted"] is not None
        assert by_id[cid1]["ledger_seq_withdrawn"] is not None
        assert by_id[cid1]["otp_reference"] == "OTP-REF-101"
        assert by_id[cid1]["privacy_notice_version"] == "dpdp-v1.0"
        assert by_id[cid2]["withdrawn"] is False
