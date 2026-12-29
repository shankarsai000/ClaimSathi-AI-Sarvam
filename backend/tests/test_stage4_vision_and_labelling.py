"""Stage 4 Prompt 4.1 verification suite [S4.1][S4.2][S4.3][G-03][G-11].

Covers:
1. Strict commercial licence scan exit 0 + startup SHA-256 weight tampering rejection.
2. Label Studio JSON & CVAT XML converter + Cohen's kappa & bbox IoU IAA checker (>=10% sample).
3. Multi-angle vehicle-level part damage deduplication (3 angles -> damage_count == 1, max severity).
4. Undamaged-vehicle & clean background false-damage rate check (<= 0.05).
5. Exact `{model_version, weights_sha256}` provenance in verdict and PDF/A-3B dossier.
"""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from app.dossier_pdfa import (
    build_signed_dossier_pdfa3,
    get_dossier_model_versions,
    serialize_canonical_dossier_bytes,
    verify_signed_dossier_pdf,
)
from app.evidence.damage_detection.backends import (
    DEFAULT_PART_DAMAGE_WEIGHTS,
    get_active_vision_model_provenance,
    verify_weights_sha256_against_registry,
)
from app.evidence.damage_detection.vehicle_aggregator import aggregate_vehicle_level_damages
from app.models import (
    DossierSection01Customer,
    DossierSection02Policy,
    DossierSection03Incident,
    DossierSection04Statement,
    DossierSection05EvidenceInventory,
    DossierSection06ValidationReview,
    DossierSection07SupportingDocuments,
    DossierSection08PreparationSummary,
    DossierSection09Declaration,
    ProfessionalClaimDossier,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ml.labelling.converter import convert_cvat_xml, convert_label_studio_json  # noqa: E402
from ml.labelling.iaa_checker import cohens_kappa, compute_iou, evaluate_iaa  # noqa: E402


def _make_sample_dossier() -> ProfessionalClaimDossier:
    return ProfessionalClaimDossier(
        claim_id="CS-STAGE4-TEST",
        report_id="RPT-STAGE4-V1",
        report_version="1.0",
        insurance_category="Motor Insurance",
        status_badge="Customer confirmed",
        section_01_customer=DossierSection01Customer(
            customer_id="USR-100001",
            name="Arjun Sharma",
            email="arjun@example.com",
            phone="+91-9876543210",
            declared_insurer="Sample Insurer",
        ),
        section_02_policy=DossierSection02Policy(
            policy_number="POL-TEST-001",
            insurer_name="Sample Insurer",
            policy_type="Comprehensive",
            insurance_category="Motor Insurance",
            verification_status="Unverified",
        ),
        section_03_incident=DossierSection03Incident(
            incident_date_time="2026-12-20",
            incident_location="Bengaluru",
            incident_description="Minor front bumper contact",
            vehicle_details="four_wheeler",
            people_involved="1",
            injuries_or_damage="Bumper dent",
        ),
        section_04_statement=DossierSection04Statement(
            chronological_account="Minor front bumper contact at low speed.",
            source_language="en-IN",
            customer_confirmed=True,
        ),
        section_05_evidence_inventory=DossierSection05EvidenceInventory(
            items=[],
            disclaimer="Illustrative screening results.",
        ),
        section_06_validation_review=DossierSection06ValidationReview(
            missing_information=[],
            inconsistent_answers=[],
            evidence_warnings=[],
            unresolved_fields=[],
            human_review_recommended=False,
        ),
        section_07_supporting_documents=DossierSection07SupportingDocuments(documents=[]),
        section_08_preparation_summary=DossierSection08PreparationSummary(
            incident_summary="Stage 4 provenance test dossier.",
            available_evidence_summary="0 photos.",
            outstanding_requirements=[],
            recommended_next_steps=["Review dossier."],
        ),
        section_09_declaration=DossierSection09Declaration(
            customer_confirmed=True,
            confirmed_by_name="Arjun Sharma",
            confirmed_by_id="USR-100001",
            report_generation_timestamp="2026-12-23T08:00:00+00:00",
            report_id="RPT-STAGE4-V1",
            report_version="1.0",
        ),
    )


def test_strict_commercial_licence_scan_passes_exit_zero() -> None:
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "scan_licences.py"), "--strict-commercial"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


def test_weights_sha256_verification_blocks_tampered_file(tmp_path: Path) -> None:
    good_weights = tmp_path / "dummy_model.pth"
    good_weights.write_bytes(b"claimsathi-clean-weights-v1")
    good_sha = hashlib.sha256(b"claimsathi-clean-weights-v1").hexdigest()

    reg = tmp_path / "MODEL_AND_DATASET_REGISTRY.yaml"
    reg.write_text(
        f"""
models:
  - id: dummy_detector
    path: models/dummy_model.pth
    sha256: {good_sha}
    model_version: "1.0.0"
    runtime: torchvision
    runtime_licence: BSD-3-Clause
""",
        encoding="utf-8",
    )

    prov = verify_weights_sha256_against_registry("dummy_detector", good_weights, registry_path=reg)
    assert prov.verified_at_startup is True
    assert prov.weights_sha256 == good_sha
    assert prov.licence == "BSD-3-Clause"

    # Tamper a single byte -> MUST raise RuntimeError
    good_weights.write_bytes(b"claimsathi-clean-weights-v2")
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        verify_weights_sha256_against_registry("dummy_detector", good_weights, registry_path=reg)


def test_no_ultralytics_imports_in_backend_app() -> None:
    app_dir = REPO_ROOT / "backend" / "app"
    hits = []
    for py_file in app_dir.rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        if "from ultralytics" in text or "import ultralytics" in text:
            hits.append(str(py_file))
    assert hits == [], f"Unexpected ultralytics imports remaining: {hits}"


def test_label_studio_and_cvat_converters_and_iaa_checker() -> None:
    # 1. Label Studio JSON round-trip
    ls_tasks = [
        {
            "id": 101,
            "data": {
                "image_id": "IMG-LS-001",
                "image": "/data/ls_001.jpg",
                "vehicle_category": "four_wheeler",
                "view_angle": "front_left_45",
                "consent_id": "MOU-TEST-01",
                "pii_redacted": True,
                "width": 1000,
                "height": 800,
            },
            "annotations": [
                {
                    "completed_by": "ann_1",
                    "result": [
                        {
                            "id": "r1",
                            "type": "rectanglelabels",
                            "original_width": 1000,
                            "original_height": 800,
                            "value": {
                                "x": 10,
                                "y": 20,
                                "width": 30,
                                "height": 25,
                                "rectanglelabels": ["bumper_front:dent:severe"],
                            },
                        }
                    ],
                },
                {
                    "completed_by": "ann_2",
                    "result": [
                        {
                            "id": "r2",
                            "type": "rectanglelabels",
                            "original_width": 1000,
                            "original_height": 800,
                            "value": {
                                "x": 10.5,
                                "y": 20.5,
                                "width": 29.5,
                                "height": 24.5,
                                "rectanglelabels": ["bumper_front:dent:severe"],
                            },
                        }
                    ],
                },
            ],
        }
    ]
    ls_manifest = convert_label_studio_json(ls_tasks)
    assert ls_manifest["total_images"] == 1
    assert ls_manifest["double_labelled_count"] == 1
    box = ls_manifest["images"][0]["annotations"][0]
    assert box["part_name"] == "bumper_front"
    assert box["damage_type"] == "dent"
    assert box["severity"] == "severe"

    # Missing consent_id must raise ValueError
    bad_ls = [{"id": 102, "data": {"image_id": "BAD", "pii_redacted": True}, "annotations": []}]
    with pytest.raises(ValueError, match="consent_id"):
        convert_label_studio_json(bad_ls)

    # 2. CVAT XML round-trip (with unsafe DOCTYPE guard)
    cvat_xml = """<annotations>
      <image id="CVAT-1" name="bike_01.jpg" vehicle_category="two_wheeler" consent_id="MOU-TEST-02" pii_redacted="true">
        <box label="fuel_tank" xtl="100" ytl="120" xbr="300" ybr="240">
          <attribute name="damage_type">scratch</attribute>
          <attribute name="severity">minor</attribute>
          <attribute name="annotator_id">ann_1</attribute>
        </box>
        <box label="fuel_tank" xtl="104" ytl="122" xbr="298" ybr="238">
          <attribute name="damage_type">scratch</attribute>
          <attribute name="severity">minor</attribute>
          <attribute name="annotator_id">ann_2</attribute>
        </box>
      </image>
    </annotations>"""
    cvat_manifest = convert_cvat_xml(cvat_xml)
    assert cvat_manifest["total_images"] == 1
    assert cvat_manifest["double_labelled_count"] == 1
    assert cvat_manifest["images"][0]["annotations"][0]["part_name"] == "fuel_tank"

    with pytest.raises(ValueError, match="DOCTYPE"):
        convert_cvat_xml("<!DOCTYPE foo><annotations></annotations>")

    # 3. IAA checker passes on committed >=10% synthetic QA fixture
    qa_path = REPO_ROOT / "ml" / "labelling" / "sample_double_labelled_qa.json"
    qa_data = json.loads(qa_path.read_text(encoding="utf-8"))
    iaa_report = evaluate_iaa(qa_data)
    assert iaa_report["passed"] is True
    assert iaa_report["double_labelled_ratio"] >= 0.10
    assert iaa_report["mean_iou"] >= 0.70
    assert iaa_report["part_kappa"] >= 0.75
    assert iaa_report["damage_type_kappa"] >= 0.75
    assert iaa_report["severity_kappa"] >= 0.70

    # IAA checker fails when double-labelled ratio < 10%
    low_ratio_manifest = {"images": [{"image_id": f"X-{i}", "annotator_submissions": [{"annotator_id": "a", "boxes": []}]} for i in range(10)]}
    low_report = evaluate_iaa(low_ratio_manifest)
    assert low_report["passed"] is False
    assert low_report["checks"]["double_labelled_ratio"] is False

    assert compute_iou([0, 0, 10, 10], [0, 0, 10, 10]) == pytest.approx(1.0)
    assert cohens_kappa(["dent", "scratch"], ["dent", "scratch"]) == pytest.approx(1.0)


def test_multi_angle_vehicle_deduplication() -> None:
    # 3 angles of the same front bumper dent -> MUST count as 1, keeping highest severity ("severe")
    shots = [
        {
            "evidence_id": "EV-ANGLE-1",
            "view_angle": "front_wide",
            "detections": [
                {"part_name": "front bumper", "damage_type": "dent", "severity": "minor", "confidence": 0.71, "bbox": [10, 10, 50, 50], "area_ratio": 0.06}
            ],
        },
        {
            "evidence_id": "EV-ANGLE-2",
            "view_angle": "front_left_45",
            "detections": [
                {"part_name": "bumper_front", "damage_type": "dent", "severity": "severe", "confidence": 0.91, "bbox": [20, 20, 180, 140], "area_ratio": 0.28}
            ],
        },
        {
            "evidence_id": "EV-ANGLE-3",
            "view_angle": "front_right_45",
            "detections": [
                {"part_name": "bumper-front", "damage_type": "dent", "severity": "moderate", "confidence": 0.82, "bbox": [15, 15, 110, 95], "area_ratio": 0.14}
            ],
        },
    ]
    agg = aggregate_vehicle_level_damages(shots, claim_id="CS-DEDUP-1")
    assert agg["damage_count"] == 1
    assert agg["raw_detection_count"] == 3
    assert agg["deduplicated_removed"] == 2
    assert agg["highest_severity"] == "severe"
    only_dmg = agg["damages"][0]
    assert only_dmg["part_name"] == "bumper_front"
    assert only_dmg["damage_type"] == "dent"
    assert only_dmg["severity"] == "severe"
    assert only_dmg["observation_count"] == 3
    assert only_dmg["evidence_ids"] == ["EV-ANGLE-1", "EV-ANGLE-2", "EV-ANGLE-3"]

    # Distinct directional parts MUST remain separate
    doors = [
        {"evidence_id": "EV-L", "view_angle": "left_side", "detections": [{"part_name": "front_left_door", "damage_type": "scratch", "severity": "minor", "confidence": 0.8}]},
        {"evidence_id": "EV-R", "view_angle": "right_side", "detections": [{"part_name": "front_right_door", "damage_type": "scratch", "severity": "moderate", "confidence": 0.85}]},
    ]
    door_agg = aggregate_vehicle_level_damages(doors, claim_id="CS-DOORS")
    assert door_agg["damage_count"] == 2

    # 2W multi-angle dedup (fuel_tank / petrol tank alias)
    bike_shots = [
        {"evidence_id": "EV-B1", "view_angle": "left_side", "detections": [{"part_name": "petrol_tank", "damage_type": "bike_scratch", "severity": "minor", "confidence": 0.77}]},
        {"evidence_id": "EV-B2", "view_angle": "closeup", "detections": [{"part_name": "fuel_tank", "damage_type": "scratch", "severity": "moderate", "confidence": 0.89}]},
    ]
    bike_agg = aggregate_vehicle_level_damages(bike_shots, claim_id="CS-BIKE")
    assert bike_agg["damage_count"] == 1
    assert bike_agg["highest_severity"] == "moderate"


def test_dossier_embeds_exact_model_version_and_sha256_without_agpl_names() -> None:
    prov = get_active_vision_model_provenance()
    assert set(prov.keys()) == {"vehicle_detector", "part_damage_detector", "spoof_classifier"}
    for info in prov.values():
        assert len(info["weights_sha256"]) == 64
        assert info["model_version"]
        assert "AGPL" not in info["licence"].upper()

    model_versions = get_dossier_model_versions()
    joined_mv = " ".join(model_versions.values()).lower()
    assert "yolov8" not in joined_mv
    assert "cardd" not in joined_mv
    for key in ("vehicle_detector", "part_damage_detector", "spoof_classifier"):
        assert prov[key]["weights_sha256"] in model_versions[key]
        assert prov[key]["model_version"] in model_versions[key]

    canonical_payload = {
        "schema_version": "1.0.0",
        "claim_id": "CS-STAGE4-TEST",
        "evidence": {"images": [], "videos": [], "integrity_checks": [], "model_provenance": prov},
    }
    canon_bytes = serialize_canonical_dossier_bytes(canonical_payload)
    artifact = build_signed_dossier_pdfa3(
        _make_sample_dossier(),
        canon_bytes,
        report_id="RPT-STAGE4-V1",
        version="1.0",
        model_versions=model_versions,
    )
    verified = verify_signed_dossier_pdf(artifact.pdf_bytes)
    assert verified["overall_valid"] is True
    assert verified["embedded_canonical_bytes"] is not None
    extracted = json.loads(verified["embedded_canonical_bytes"].decode("utf-8"))
    emb_prov = extracted["evidence"]["model_provenance"]
    for key in ("vehicle_detector", "part_damage_detector", "spoof_classifier"):
        assert emb_prov[key]["weights_sha256"] == prov[key]["weights_sha256"]
        assert emb_prov[key]["model_version"] == prov[key]["model_version"]
        assert emb_prov[key]["weights_sha256"] in artifact.model_versions[key]


def test_undamaged_vehicles_false_damage_rate_within_limit() -> None:
    if not DEFAULT_PART_DAMAGE_WEIGHTS.exists():
        pytest.skip("Part damage weights not present in lightweight CI runner.")
    try:
        import torch  # noqa: F401
    except ImportError:
        pytest.skip("torch not installed in lightweight CI runner.")

    from app.evidence.damage_detection.detector import DamageDetector

    det = DamageDetector()
    controls = []
    # 4 clean undamaged 4W + 4 clean undamaged 2W + 2 clean walls = 10 negative controls
    for color in [(225, 228, 232), (35, 55, 95), (140, 35, 35), (50, 52, 58)]:
        car = Image.new("RGB", (640, 420), (175, 185, 195))
        d = ImageDraw.Draw(car)
        d.rectangle([0, 290, 640, 420], fill=(95, 100, 105))
        d.rounded_rectangle([90, 175, 550, 295], radius=24, fill=color)
        d.polygon([(170, 175), (245, 115), (425, 115), (490, 175)], fill=color)
        d.polygon([(195, 172), (252, 125), (320, 125), (320, 172)], fill=(140, 165, 185))
        d.polygon([(332, 172), (332, 125), (415, 125), (468, 172)], fill=(140, 165, 185))
        for wx in (190, 455):
            d.ellipse([wx - 42, 255, wx + 42, 339], fill=(30, 32, 35))
            d.ellipse([wx - 22, 275, wx + 22, 319], fill=(175, 180, 188))
        controls.append(("four_wheeler", car))

        bike = Image.new("RGB", (640, 420), (180, 186, 192))
        bd = ImageDraw.Draw(bike)
        bd.rectangle([0, 305, 640, 420], fill=(98, 102, 106))
        for wx in (185, 455):
            bd.ellipse([wx - 58, 225, wx + 58, 341], fill=(28, 30, 34))
            bd.ellipse([wx - 34, 249, wx + 34, 317], fill=(175, 180, 186))
        bd.line([(185, 283), (270, 185), (410, 185), (455, 283)], fill=color, width=16)
        bd.ellipse([265, 150, 390, 210], fill=color)
        controls.append(("two_wheeler", bike))

    for label in ("1 OF 1", "BLANK WALL"):
        wall = Image.new("RGB", (512, 384), (240, 240, 240))
        wd = ImageDraw.Draw(wall)
        wd.rectangle([24, 24, 488, 360], outline=(30, 30, 30), width=6)
        wd.text((200, 175), label, fill=(30, 30, 30))
        controls.append(("four_wheeler", wall))

    false_positives = 0
    for vtype, img in controls:
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        res = det.detect(buf.getvalue(), claimed_vehicle_type=vtype)
        if res["damage_count"] > 0:
            false_positives += 1

    fpr = false_positives / len(controls)
    assert fpr <= 0.05, f"Undamaged/background false-damage rate too high: {false_positives}/{len(controls)} ({fpr:.2%})"
