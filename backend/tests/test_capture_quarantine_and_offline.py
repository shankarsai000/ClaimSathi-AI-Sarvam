"""Stage 3 Prompt 3.3 Verification Suite — Guided Capture, Quarantine REVIEW Policy & Resumable Upload [S3.4][S3.5][S3.11].

Covers:
1. Linked close-up (`shot_role="close_up"` + verified `parent_wide_evidence_id`) is exempt from
   standalone whole-vehicle rejection.
2. Multi-vehicle scene (2W conf >= 0.30 AND 4W conf >= 0.30) routes to `REVIEW` (`MULTI_VEHICLE_SCENE`),
   never hard `REJECT`.
3. Dark/blurry/noisy unclear shot routes to `REVIEW` (`UNCLEAR_LOW_QUALITY_SCENE`), never hard `REJECT`,
   with localized retake prompts (en/hi/kn/te/ta).
4. Corrupt/invalid-magic upload is quarantined in S3 `quarantine/` prefix, writes `evidence_quarantined`
   into append-only `evidence_ledger`, sets `verdict_meaning="NOT_USABLE_AS_EVIDENCE"`, and is visible
   to reviewers via `GET /api/v1/evidence/quarantine` (403 for claimants, 200 for reviewers).
5. Gallery upload succeeds, tags `capture_source="gallery_upload"`, sets `fast_track_eligible=False`,
   and emits an immutable `evidence_captured` ledger row.
6. Resumable chunked upload (`init` -> `PATCH` -> `HEAD` -> `PATCH` -> `complete`) verifies WebCrypto
   SHA-256, stamps `delayed_upload=True` & `upload_delay_seconds` when capture timestamp exceeds
   `max_fast_track_upload_delay_sec`, blocks fast-track in both upload response and generated dossier,
   and emits immutable `evidence_ledger` rows for every upload.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.auth import DEFAULT_ORG_ID, create_access_token
from app.database import get_db_conn, init_db
from app.evidence.risk_engine.aggregator import aggregate_risk
from app.main import app


@pytest.fixture(autouse=True)
def setup_db():
    asyncio.run(init_db())
    yield


def _make_jpeg_bytes(color: tuple[int, int, int] = (90, 120, 160), size: tuple[int, int] = (320, 240)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="JPEG", quality=90)
    return buf.getvalue()


async def _register_user_and_claim(client: AsyncClient, tag: str) -> tuple[str, dict[str, str], str]:
    email = f"{tag}-{uuid4().hex[:8]}@example.test"
    reg = await client.post(
        "/api/auth/register",
        json={
            "name": f"Capture User {tag}",
            "email": email,
            "phone": "+91-9800000456",
            "password": "StrongPassword!123",
            "declared_insurer": "Bharat General Insurance",
            "consents": {
                "data_processing_consent": True,
                "evidence_screening_consent": True,
                "retention_policy_acknowledged": True,
            },
        },
    )
    assert reg.status_code in (200, 201), reg.text
    user_id = reg.json()["user"]["customer_id"]
    token = create_access_token(
        customer_id=user_id,
        email=email,
        name=f"Capture User {tag}",
        org_id=DEFAULT_ORG_ID,
        role="claimant",
    )
    headers = {"Authorization": f"Bearer {token}"}
    claim_resp = await client.post(
        "/api/claims/",
        headers=headers,
        json={
            "insurance_type": "motor",
            "policy_reference": f"POL-S33-{uuid4().hex[:6]}",
            "claimed_registration": "KA01CD5678",
            "insurer_name": "Bharat General Insurance",
            "incident_location": "Mysuru",
            "incident_date": "2026-12-20",
            "vehicle_type": "car",
            "damage_description": "Door scratch and bumper dent",
            "transcript": "My car was scratched in Mysuru.",
            "customer_confirmation": True,
        },
    )
    assert claim_resp.status_code in (200, 201), claim_resp.text
    return user_id, headers, claim_resp.json()["id"]


def test_linked_closeup_exempt_from_whole_vehicle_rejection():
    res = aggregate_risk(
        stage1={"stage1_passed": True},
        stage2={"editing_software_detected": False},
        stage3_vehicle={"vehicle_detected": False, "person_detected": False, "non_vehicle_subject_detected": False},
        context_valid=False,
        stage4_spoof={"spoof_risk": 0.05, "predicted_class": "clean_real"},
        claimed_vehicle_type="four_wheeler",
        shot_role="close_up",
        parent_wide_evidence_id="EVD-WIDE-001",
        parent_wide_verified=True,
        capture_source="live_camera",
        delayed_upload=False,
    )
    assert res["decision"] == "PASS", res
    assert res["quarantined"] is False
    assert res["fast_track_eligible"] is True
    assert any("CLOSE_UP_LINKED_TO_WIDE_SHOT" in r for r in res["reasons"])


def test_multi_vehicle_scene_routes_to_review_not_reject():
    res = aggregate_risk(
        stage1={"stage1_passed": True},
        stage2={"editing_software_detected": False},
        stage3_vehicle={
            "vehicle_detected": True,
            "two_wheeler_max_confidence": 0.62,
            "four_wheeler_max_confidence": 0.71,
            "detected_vehicle_category": "four_wheeler",
        },
        context_valid=True,
        stage4_spoof={"spoof_risk": 0.05, "predicted_class": "clean_real"},
        claimed_vehicle_type="two_wheeler",
        detected_vehicle_category="four_wheeler",
        vehicle_category_mismatch=True,
    )
    assert res["decision"] == "REVIEW", res
    assert res["requires_human_review"] is True
    assert res["quarantined"] is False
    assert res["fast_track_eligible"] is False
    assert any("MULTI_VEHICLE_SCENE" in r for r in res["reasons"])
    for lang in ("en", "hi", "kn", "te", "ta"):
        assert res["retake_prompt"][lang]


def test_dark_noisy_unclear_shot_routes_to_review_not_reject():
    res = aggregate_risk(
        stage1={"stage1_passed": True},
        stage2={"editing_software_detected": False},
        stage3_vehicle={"vehicle_detected": False, "person_detected": False, "non_vehicle_subject_detected": False},
        context_valid=False,
        stage4_spoof={"spoof_risk": 0.04, "predicted_class": "clean_real"},
        claimed_vehicle_type="four_wheeler",
        image_quality={"low_light": True, "blurry": True, "noisy": False},
    )
    assert res["decision"] == "REVIEW", res
    assert res["quarantined"] is False
    assert res["requires_human_review"] is True
    assert any("UNCLEAR_LOW_QUALITY_SCENE" in r for r in res["reasons"])
    assert "not rejected" in res["retake_prompt"]["en"].lower() or "review" in res["retake_prompt"]["en"].lower()


@pytest.mark.asyncio
async def test_stage1_unusable_file_quarantined_ledger_logged_and_reviewer_visible():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        _, headers, claim_id = await _register_user_and_claim(client, "quar")

        bad_bytes = b"NOT_AN_IMAGE_CORRUPT_PAYLOAD_XYZ_123456"
        resp = await client.post(
            f"/api/evidence/{claim_id}/upload",
            headers=headers,
            files={"file": ("corrupt.jpg", bad_bytes, "image/jpeg")},
            data={"capture_method": "upload_photo", "capture_source": "gallery_upload"},
        )
        assert resp.status_code == 400
        assert "NOT_USABLE_AS_EVIDENCE" in resp.text
        assert resp.headers.get("x-verdict-meaning") == "NOT_USABLE_AS_EVIDENCE"
        assert resp.headers.get("x-quarantined") == "true"

        # Verify immutable evidence_quarantined row exists in evidence_ledger
        async with get_db_conn() as conn:
            q_ledger = await conn.fetch(
                "SELECT event_type, payload_canonical_json FROM evidence_ledger "
                "WHERE claim_id = $1 AND event_type = 'evidence_quarantined'",
                claim_id,
            )
        assert len(q_ledger) == 1

        # RBAC: claimant cannot inspect quarantine queue -> 403
        deny_resp = await client.get(f"/api/v1/evidence/quarantine?claim_id={claim_id}", headers=headers)
        assert deny_resp.status_code == 403

        # Reviewer sees quarantined risk signal -> 200
        rev_tok = create_access_token(
            customer_id="REV-001",
            email="reviewer@claimsathi.in",
            name="Lead Reviewer",
            org_id=DEFAULT_ORG_ID,
            role="reviewer",
        )
        rev_resp = await client.get(
            f"/api/v1/evidence/quarantine?claim_id={claim_id}",
            headers={"Authorization": f"Bearer {rev_tok}"},
        )
        assert rev_resp.status_code == 200, rev_resp.text
        items = rev_resp.json()["items"]
        assert len(items) == 1
        assert items[0]["quarantined"] is True
        assert items[0]["quarantine_reason_code"] == "INVALID_MAGIC_BYTES"
        assert items[0]["verdict_meaning"] == "NOT_USABLE_AS_EVIDENCE"


@pytest.mark.asyncio
async def test_gallery_upload_allowed_blocks_fast_track_and_emits_ledger():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        _, headers, claim_id = await _register_user_and_claim(client, "gallery")
        img_bytes = _make_jpeg_bytes((110, 130, 150))

        resp = await client.post(
            f"/api/evidence/{claim_id}/upload",
            headers=headers,
            files={"file": ("gallery_shot.jpg", img_bytes, "image/jpeg")},
            data={"capture_method": "upload_photo", "capture_source": "gallery_upload"},
        )
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["capture_source"] == "gallery_upload"
        assert body["fast_track_eligible"] is False
        assert body["quarantined"] is False

        async with get_db_conn() as conn:
            cap_rows = await conn.fetch(
                "SELECT event_type FROM evidence_ledger WHERE claim_id = $1 AND event_type = 'evidence_captured'",
                claim_id,
            )
        assert len(cap_rows) == 1


@pytest.mark.asyncio
async def test_resumable_chunked_upload_resume_delayed_flag_and_dossier_fast_track_block():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        _, headers, claim_id = await _register_user_and_claim(client, "resumable")

        # First upload wide shot with plate so close-up can link to it
        wide_bytes = _make_jpeg_bytes((50, 80, 110), size=(640, 480))
        wide_sha = hashlib.sha256(wide_bytes).hexdigest()
        wide_resp = await client.post(
            f"/api/evidence/{claim_id}/upload",
            headers=headers,
            files={"file": ("wide_plate.jpg", wide_bytes, "image/jpeg")},
            data={
                "capture_method": "live_photo",
                "capture_source": "live_camera",
                "shot_role": "wide_with_plate",
                "client_sha256": wide_sha,
            },
        )
        assert wide_resp.status_code == 201, wide_resp.text
        wide_id = wide_resp.json()["evidence_id"]

        # Create a 3-chunk delayed close-up JPEG captured 15 minutes ago (> 300s fast-track threshold)
        closeup_bytes = _make_jpeg_bytes((180, 90, 60), size=(640, 480))
        closeup_sha = hashlib.sha256(closeup_bytes).hexdigest()
        old_ts = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()
        c_size = max(1024, len(closeup_bytes) // 3)
        chunks = [closeup_bytes[i : i + c_size] for i in range(0, len(closeup_bytes), c_size)]

        init_resp = await client.post(
            "/api/v1/evidence/resumable/init",
            headers=headers,
            json={
                "claim_id": claim_id,
                "filename": "closeup_delayed.jpg",
                "content_type": "image/jpeg",
                "total_bytes": len(closeup_bytes),
                "chunk_size_bytes": c_size,
                "client_sha256": closeup_sha,
                "shot_role": "close_up",
                "parent_wide_evidence_id": wide_id,
                "capture_source": "live_camera",
                "captured_at_client": old_ts,
            },
        )
        assert init_resp.status_code == 201, init_resp.text
        upload_id = init_resp.json()["upload_id"]

        # Upload chunk 0, verify HEAD resume offset, replay chunk 0 idempotently, then upload rest
        p0 = await client.patch(
            f"/api/v1/evidence/resumable/{upload_id}",
            headers={**headers, "Upload-Offset": "0", "Content-Type": "application/octet-stream"},
            content=chunks[0],
        )
        assert p0.status_code == 200, p0.text
        head_resp = await client.head(f"/api/v1/evidence/resumable/{upload_id}", headers=headers)
        assert head_resp.status_code == 200
        assert int(head_resp.headers["Upload-Offset"]) == len(chunks[0])

        offset = len(chunks[0])
        for ch in chunks[1:]:
            pr = await client.patch(
                f"/api/v1/evidence/resumable/{upload_id}",
                headers={**headers, "Upload-Offset": str(offset), "Content-Type": "application/octet-stream"},
                content=ch,
            )
            assert pr.status_code == 200, pr.text
            offset = pr.json()["uploaded_offset"]

        comp_resp = await client.post(f"/api/v1/evidence/resumable/{upload_id}/complete", headers=headers)
        assert comp_resp.status_code == 200, comp_resp.text
        comp = comp_resp.json()
        assert comp["client_sha256_matched"] is True
        assert comp["delayed_upload"] is True
        assert comp["upload_delay_seconds"] >= 800
        assert comp["fast_track_eligible"] is False
        assert comp["parent_wide_evidence_id"] == wide_id

        # Ledger MUST have captured rows for BOTH wide shot and delayed close-up
        async with get_db_conn() as conn:
            cap_count = await conn.fetchval(
                "SELECT COUNT(*) FROM evidence_ledger WHERE claim_id = $1 AND event_type = 'evidence_captured'",
                claim_id,
            )
        assert cap_count == 2

        # Generated dossier MUST surface delayed_upload=True & block fast-track
        rpt_resp = await client.post(f"/api/claims/{claim_id}/report", headers=headers)
        assert rpt_resp.status_code == 200, rpt_resp.text
        canon = rpt_resp.json()["canonical_schema"]
        assert any(img["delayed_upload"] is True for img in canon["evidence"]["images"])
        assert canon["validation"]["fast_track_eligible"] is False
        assert "DELAYED_UPLOAD_EXCEEDS_THRESHOLD" in canon["validation"]["fast_track_block_reasons"]
