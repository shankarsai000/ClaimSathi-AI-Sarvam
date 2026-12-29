"""Tests for Multi-Modal Fraud Binding Signals (S3.6) & Multi-Hash + Vector Near-Duplicate Search (S3.7)."""

from __future__ import annotations

import io
import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image, ImageOps

from app.auth import create_access_token
from app.database import get_db_tx
from app.evidence.binding_signals import (
    compute_device_fingerprint,
    evaluate_binding_signals,
    evaluate_device_binding,
    evaluate_place_binding,
    evaluate_plate_binding,
    evaluate_time_binding,
    ocr_normalized_plate_distance,
)
from app.evidence.duplicate_search import (
    compute_image_fingerprints,
    is_org_cross_sharing_enabled,
    match_fingerprints_in_memory,
    set_org_cross_sharing_enabled,
)
from app.main import app

REPO_ROOT = Path(__file__).resolve().parents[2]
transport = ASGITransport(app=app)


def _headers(user_id: str, role: str, org_id: str) -> dict[str, str]:
    tok = create_access_token(
        customer_id=user_id,
        email=f"{user_id.lower()}@example.com",
        name=f"Test {role}",
        role=role,
        org_id=org_id,
    )
    return {"Authorization": f"Bearer {tok}"}


def test_plate_confusable_matching_and_unreadable_review():
    """S3.6: Indian OCR confusables pass; 1-char/2-char diffs & unreadable wide shots route to REVIEW."""
    # Exact match
    exact = evaluate_plate_binding("KA-01-MJ-4412", "KA01MJ4412", shot_role="wide_with_plate")
    assert exact["status"] == "MATCH"
    assert exact["requires_review"] is False

    # Confusable pairs O/0, I/1, L/1, B/8, S/5, Z/2
    for ocr_p, claimed_p in [
        ("KA-O1-MJ-4412", "KA-01-MJ-4412"),
        ("KA-0I-MJ-4412", "KA-01-MJ-4412"),
        ("KA-0L-MJ-4412", "KA-01-MJ-4412"),
        ("MH-12-AB-1234", "MH-12-A8-1234"),
        ("DL-01-CS-5678", "DL-01-C5-5678"),
        ("TN-09-AZ-9012", "TN-09-A2-9012"),
    ]:
        dist = ocr_normalized_plate_distance(ocr_p, claimed_p)
        assert dist["confusable_distance"] == 0, (ocr_p, claimed_p, dist)
        res = evaluate_plate_binding(ocr_p, claimed_p, shot_role="wide_with_plate")
        assert res["status"] == "FUZZY_MATCH_PASS", (ocr_p, claimed_p, res)
        assert res["requires_review"] is False

    # 1-char non-confusable mismatch -> REVIEW_1CHAR_DIFF
    one_diff = evaluate_plate_binding("KA-01-MJ-4413", "KA-01-MJ-4412", shot_role="wide_with_plate")
    assert one_diff["status"] == "REVIEW_1CHAR_DIFF"
    assert one_diff["requires_review"] is True
    assert one_diff["reason_code"] == "PLATE_1CHAR_DIFF_REVIEW"

    # >=2-char mismatch -> PLATE_MISMATCH_REVIEW
    multi_diff = evaluate_plate_binding("MH-04-XY-9999", "KA-01-MJ-4412", shot_role="wide_with_plate")
    assert multi_diff["status"] == "PLATE_MISMATCH_REVIEW"
    assert multi_diff["requires_review"] is True
    assert multi_diff["reason_code"] == "PLATE_MISMATCH_REVIEW"

    # Unreadable plate on wide shot -> REVIEW (never decline)
    unreadable = evaluate_plate_binding(None, "KA-01-MJ-4412", shot_role="wide_with_plate")
    assert unreadable["status"] == "PLATE_UNREADABLE_REVIEW"
    assert unreadable["requires_review"] is True
    assert unreadable["reason_code"] == "PLATE_UNREADABLE_REVIEW"

    # Linked close-up exempt from readable plate requirement
    closeup = evaluate_plate_binding(None, "KA-01-MJ-4412", shot_role="close_up")
    assert closeup["status"] == "PLATE_EXEMPT_CLOSEUP"
    assert closeup["requires_review"] is False


def test_place_time_and_device_binding_signals_and_genuine_tolerance():
    """S3.6: Place >50km, time drift, and multi-device swaps emit REVIEW; missing metadata passes."""
    # Place binding: match in Bengaluru vs mismatch in Mumbai for Bengaluru claim
    p_ok = evaluate_place_binding("MG Road, Bengaluru", 12.9716, 77.5946, max_radius_km=50.0)
    assert p_ok["status"] == "PLACE_MATCH"
    assert p_ok["requires_review"] is False

    p_far = evaluate_place_binding("MG Road, Bengaluru", 19.0760, 72.8777, max_radius_km=50.0)
    assert p_far["status"] == "PLACE_MISMATCH_REVIEW"
    assert p_far["requires_review"] is True
    assert p_far["distance_km"] > 800.0

    # No GPS -> unavailable (no false flag on genuine wet/night/no-GPS captures)
    p_missing = evaluate_place_binding("MG Road, Bengaluru", None, None)
    assert p_missing["status"] == "PLACE_UNAVAILABLE"
    assert p_missing["requires_review"] is False

    # Time binding: before incident & stale after incident
    t_ok = evaluate_time_binding("2026-12-20", "2026-12-20T14:30:00+00:00")
    assert t_ok["status"] == "TIME_MATCH"
    assert t_ok["requires_review"] is False

    t_before = evaluate_time_binding("2026-12-20", "2026-12-18T10:00:00+00:00", max_before_hours=12)
    assert t_before["status"] == "TIME_BEFORE_INCIDENT_REVIEW"
    assert t_before["requires_review"] is True
    assert t_before["reason_code"] == "TIME_MISMATCH_REVIEW"

    t_stale = evaluate_time_binding("2026-10-01", "2026-12-20T10:00:00+00:00", max_after_days=30)
    assert t_stale["status"] == "TIME_STALE_AFTER_INCIDENT_REVIEW"
    assert t_stale["requires_review"] is True

    t_delayed = evaluate_time_binding(
        "2026-12-20", "2026-12-20T14:30:00+00:00", delayed_upload=True, upload_delay_seconds=900
    )
    assert t_delayed["status"] == "TIME_DELAYED_UPLOAD_REVIEW"
    assert t_delayed["requires_review"] is True

    # Device consistency across frames
    dev_a = compute_device_fingerprint({"Make": "Samsung", "Model": "SM-S921B"}, user_agent="Chrome/130")
    dev_a2 = compute_device_fingerprint({"Make": "Samsung", "Model": "SM-S921B"}, user_agent="Chrome/130")
    dev_b = compute_device_fingerprint({"Make": "Apple", "Model": "iPhone 15"}, user_agent="Safari/18")
    dev_none = compute_device_fingerprint({}, user_agent="Chrome/130")

    assert evaluate_device_binding(dev_a2, session_devices=[{"evidence_id": "E1", **dev_a}])["requires_review"] is False
    swap = evaluate_device_binding(dev_b, session_devices=[{"evidence_id": "E1", **dev_a}])
    assert swap["status"] == "DEVICE_MISMATCH_REVIEW"
    assert swap["requires_review"] is True
    assert swap["reason_code"] == "DEVICE_MISMATCH_REVIEW"

    # Stripped EXIF (e.g., PWA canvas) must NOT falsely flag
    assert evaluate_device_binding(dev_none, session_devices=[{"evidence_id": "E1", **dev_a}])["requires_review"] is False

    # Combined evaluator aggregates all active REVIEW reasons cleanly
    combined = evaluate_binding_signals(
        ocr_plate="MH-99-ZZ-0001",
        claimed_plate="KA-01-MJ-4412",
        shot_role="wide_with_plate",
        incident_location="Bengaluru",
        capture_lat=19.0760,
        capture_lon=72.8777,
        incident_date="2026-12-20",
        capture_timestamp="2026-12-10T00:00:00+00:00",
        exif_metadata={"Make": "Apple", "Model": "iPhone 15"},
        session_devices=[{"evidence_id": "E1", **dev_a}],
    )
    assert combined["binding_passed"] is False
    assert combined["requires_human_review"] is True
    assert set(combined["review_reasons"]) >= {
        "PLATE_MISMATCH_REVIEW",
        "PLACE_MISMATCH_REVIEW",
        "TIME_MISMATCH_REVIEW",
        "DEVICE_MISMATCH_REVIEW",
    }


def test_attack_set_and_60_stress_reuse_recall_ge_98pct_zero_false_matches():
    """S3.7: 0 false matches on 45 Golden Genuine pairs; >=98% recall on compressed/resized/cropped/mirrored."""
    ev_items = [
        json.loads(line)
        for line in (REPO_ROOT / "eval/datasets/evidence/manifest.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    atk_items = [
        json.loads(line)
        for line in (REPO_ROOT / "eval/datasets/attack/manifest.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip() and "reuse" in json.loads(line).get("attack_type", "")
    ]
    assert len(ev_items) == 10
    assert len(atk_items) >= 3

    bank = []
    for e in ev_items:
        raw = (REPO_ROOT / e["image_path"]).read_bytes()
        fp = compute_image_fingerprints(raw)
        fp["evidence_id"] = e["id"]
        fp["claim_id"] = e["id"]
        fp["organisation_id"] = "EVAL-ORG"
        bank.append(fp)

    # 1. Zero false matches across all distinct genuine images
    false_matches = 0
    for i in range(len(bank)):
        others = [b for j, b in enumerate(bank) if j != i]
        res = match_fingerprints_in_memory(bank[i], others)
        if res["matched"]:
            false_matches += 1
    assert false_matches == 0, f"Unexpected false matches on Golden Genuine Set: {false_matches}"

    # 2. All Stage 1 attack reuse fixtures caught
    for a in atk_items:
        raw = (REPO_ROOT / a["asset_path"]).read_bytes()
        fp = compute_image_fingerprints(raw)
        res = match_fingerprints_in_memory(fp, bank)
        assert res["matched"] is True, f"Missed attack reuse item {a['id']}: {res}"

    # 3. 60-variant stress suite across all 10 genuine images
    transforms = ("q20", "crop75_center", "crop70_corner", "resize240", "mirror", "mirror_crop75_q30")
    total = 0
    caught = 0
    for t_name in transforms:
        for e in ev_items:
            im = ImageOps.exif_transpose(Image.open(REPO_ROOT / e["image_path"])).convert("RGB")
            W, H = im.size
            buf = io.BytesIO()
            if t_name == "q20":
                im.save(buf, format="JPEG", quality=20)
            elif t_name == "crop75_center":
                im.crop((int(W * 0.125), int(H * 0.125), int(W * 0.875), int(H * 0.875))).resize((320, 240)).save(
                    buf, format="JPEG", quality=85
                )
            elif t_name == "crop70_corner":
                im.crop((0, 0, int(W * 0.70), int(H * 0.70))).resize((320, 240)).save(buf, format="JPEG", quality=85)
            elif t_name == "resize240":
                im.resize((240, 180)).save(buf, format="JPEG", quality=85)
            elif t_name == "mirror":
                ImageOps.mirror(im).save(buf, format="JPEG", quality=85)
            else:
                ImageOps.mirror(
                    im.crop((int(W * 0.125), int(H * 0.125), int(W * 0.875), int(H * 0.875)))
                ).save(buf, format="JPEG", quality=30)
            fp = compute_image_fingerprints(buf.getvalue())
            res = match_fingerprints_in_memory(fp, bank)
            total += 1
            if res["matched"] and res["matched_evidence_id"] == e["id"]:
                caught += 1

    recall = caught / float(total)
    assert recall >= 0.98, f"Stress reuse recall {caught}/{total} ({recall:.4f}) below 0.98 target"


@pytest.mark.asyncio
async def test_multiorg_duplicate_isolation_cross_org_opt_in_and_rls():
    """S3.7: Org A duplicates must NEVER leak to Org B unless both orgs enable sharing flag; RLS enforced."""
    org_a = "ORG-DEFAULT"
    org_b = f"ORG-DUPB-{uuid4().hex[:6].upper()}"
    user_b = f"USR-B-{uuid4().hex[:6].upper()}"
    async with get_db_tx() as conn:
        await conn.execute(
            """
            INSERT INTO organisations (id, name, org_type, status, created_at, cross_org_duplicate_sharing_enabled)
            VALUES ($1, 'Duplicate Isolation Org B', 'insurer', 'active', NOW(), FALSE)
            ON CONFLICT (id) DO NOTHING
            """,
            org_b,
        )
        await conn.execute(
            """
            INSERT INTO users (customer_id, name, email, phone, password_hash, declared_insurer, created_at)
            VALUES ($1, 'Org B Claimant', $2, '+919999900002', 'hashed-pw-placeholder', 'Org B Insurer', '2026-12-21T00:00:00+00:00')
            ON CONFLICT (customer_id) DO NOTHING
            """,
            user_b,
            f"{user_b.lower()}@example.com",
        )
        await conn.execute(
            """
            INSERT INTO memberships (user_id, organisation_id, role, status, created_at)
            VALUES ($1, $2, 'claimant', 'active', '2026-12-21T00:00:00+00:00')
            ON CONFLICT (user_id, organisation_id) DO NOTHING
            """,
            user_b,
            org_b,
        )

    img_path = REPO_ROOT / "ml/datasets/claimsathi_local_test_samples/01_genuine_pass/genuine_car_01.jpg"
    orig_bytes = img_path.read_bytes()
    with Image.open(io.BytesIO(orig_bytes)) as im:
        rgb = ImageOps.exif_transpose(im).convert("RGB")
        W, H = rgb.size
        crop_buf = io.BytesIO()
        rgb.crop((int(W * 0.125), int(H * 0.125), int(W * 0.875), int(H * 0.875))).resize((320, 240)).save(
            crop_buf, format="JPEG", quality=85
        )
        cropped_bytes = crop_buf.getvalue()
        mir_buf = io.BytesIO()
        ImageOps.mirror(rgb).save(mir_buf, format="JPEG", quality=85)
        mirrored_bytes = mir_buf.getvalue()

    hdrs_a = _headers("USR-100001", "claimant", org_a)
    hdrs_b = _headers(user_b, "claimant", org_b)
    prev_a_sharing = await is_org_cross_sharing_enabled(org_a)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            async def _new_claim(hdrs, loc="Bengaluru", date="2026-12-20"):
                r = await client.post(
                    "/api/claims/",
                    headers=hdrs,
                    json={
                        "policy_reference": f"POL-DUP-{uuid4().hex[:6]}",
                        "incident_location": loc,
                        "incident_date": date,
                        "vehicle_type": "car",
                        "damage_description": "Front bumper scratch",
                        "transcript": "My car bumper got scratched.",
                    },
                )
                assert r.status_code == 201, r.text
                return r.json()["id"]

            claim_a1 = await _new_claim(hdrs_a)
            claim_a2 = await _new_claim(hdrs_a)
            claim_b1 = await _new_claim(hdrs_b)
            claim_b2 = await _new_claim(hdrs_b)

            # 1. Org A uploads original genuine car photo
            up_a1 = await client.post(
                f"/api/evidence/{claim_a1}/upload",
                headers=hdrs_a,
                files={"file": ("car_orig.jpg", orig_bytes, "image/jpeg")},
                data={"capture_source": "live_camera", "shot_role": "wide_with_plate"},
            )
            assert up_a1.status_code == 201, up_a1.text
            eid_a1 = up_a1.json()["evidence_id"]

            # 2. Org B uploads exact copy while sharing is FALSE -> MUST be unique (no cross-org leak!)
            up_b1 = await client.post(
                f"/api/evidence/{claim_b1}/upload",
                headers=hdrs_b,
                files={"file": ("car_b_copy.jpg", orig_bytes, "image/jpeg")},
                data={"capture_source": "gallery_upload"},
            )
            assert up_b1.status_code == 201, up_b1.text
            assert up_b1.json()["screening"]["duplicate_status"] == "unique"

            # 3. Direct claimsathi_app SQL RLS confirms Org B cannot read Org A's fingerprint row
            async with get_db_tx(org_id=org_b, role="reviewer", enforce_app_role=True) as conn:
                visible_a = await conn.fetchval(
                    "SELECT COUNT(*) FROM evidence_fingerprints WHERE evidence_id = $1",
                    eid_a1,
                )
                assert int(visible_a) == 0

            # 4. Org A uploads CROPPED & MIRRORED copies on second Org A claim -> caught inside Org A!
            up_a2_crop = await client.post(
                f"/api/evidence/{claim_a2}/upload",
                headers=hdrs_a,
                files={"file": ("car_crop.jpg", cropped_bytes, "image/jpeg")},
                data={"capture_source": "gallery_upload"},
            )
            assert up_a2_crop.status_code == 201, up_a2_crop.text
            assert up_a2_crop.json()["screening"]["duplicate_status"] == "visual_duplicate"
            assert up_a2_crop.json()["screening"]["requires_human_review"] is True

            up_a2_mir = await client.post(
                f"/api/evidence/{claim_a2}/upload",
                headers=hdrs_a,
                files={"file": ("car_mir.jpg", mirrored_bytes, "image/jpeg")},
                data={"capture_source": "gallery_upload"},
            )
            assert up_a2_mir.status_code == 201, up_a2_mir.text
            assert up_a2_mir.json()["screening"]["duplicate_status"] == "visual_duplicate"
            assert up_a2_mir.json()["screening"]["requires_human_review"] is True

            # 5. Opt BOTH orgs into contractual cross-org sharing -> cross-org visual duplicate IS detected
            await set_org_cross_sharing_enabled(org_a, True)
            await set_org_cross_sharing_enabled(org_b, True)
            reenc_buf = io.BytesIO()
            ImageOps.mirror(rgb).crop((int(W * 0.10), int(H * 0.10), int(W * 0.90), int(H * 0.90))).save(
                reenc_buf, format="JPEG", quality=55
            )
            up_b2_shared = await client.post(
                f"/api/evidence/{claim_b2}/upload",
                headers=hdrs_b,
                files={"file": ("car_b_shared_mir_crop.jpg", reenc_buf.getvalue(), "image/jpeg")},
                data={"capture_source": "gallery_upload"},
            )
            assert up_b2_shared.status_code == 201, up_b2_shared.text
            assert up_b2_shared.json()["screening"]["duplicate_status"] == "visual_duplicate"
            assert up_b2_shared.json()["screening"]["requires_human_review"] is True
    finally:
        await set_org_cross_sharing_enabled(org_a, prev_a_sharing)
        await set_org_cross_sharing_enabled(org_b, False)


@pytest.mark.asyncio
async def test_upload_binding_mismatch_escalates_to_review_never_reject():
    """S3.6: Place mismatch on upload sets requires_human_review=True and preserves evidence."""
    hdrs = _headers("USR-100001", "claimant", "ORG-DEFAULT")
    # Build a unique colored JPEG so it doesn't collide with prior genuine car uploads
    buf = io.BytesIO()
    Image.new("RGB", (320, 240), color=(35, 110, 175)).save(buf, format="JPEG", quality=92)
    unique_jpg = buf.getvalue()

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        c_resp = await client.post(
            "/api/claims/",
            headers=hdrs,
            json={
                "policy_reference": f"POL-BND-{uuid4().hex[:6]}",
                "incident_location": "Bengaluru",
                "incident_date": "2026-12-20",
                "vehicle_type": "car",
                "damage_description": "Side door dent",
                "transcript": "My car side door got dented in Bengaluru.",
            },
        )
        assert c_resp.status_code == 201
        claim_id = c_resp.json()["id"]

        # Submit Mumbai GPS coords for a Bengaluru claim + past timestamp
        now_iso = datetime.now(timezone.utc).isoformat()
        up = await client.post(
            f"/api/evidence/{claim_id}/upload",
            headers=hdrs,
            files={"file": ("unique_bind.jpg", unique_jpg, "image/jpeg")},
            data={
                "capture_source": "live_camera",
                "shot_role": "damaged_side",
                "client_geo_lat": "19.0760",
                "client_geo_lon": "72.8777",
                "captured_at_client": now_iso,
            },
        )
        assert up.status_code == 201, up.text
        body = up.json()
        assert body["screening"]["requires_human_review"] is True
        bs = body["screening"]["provenance_details"]["binding_signals"]
        assert bs["place"]["status"] == "PLACE_MISMATCH_REVIEW"
        assert "PLACE_MISMATCH_REVIEW" in bs["review_reasons"]
