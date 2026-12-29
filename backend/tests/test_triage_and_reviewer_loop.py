"""Stage 4 Prompt 4.3 verification suite [S4.5][S4.6][S4.7][G-12][G-14].

Covers:
1. Story-damage consistency precision/recall across 12 English & Hinglish 2W/4W pairs;
   `inconsistent` ALWAYS routes to `human_review` (never reject/decline).
2. Exhaustive rule coverage over EVERY rule in `triage_table_v1.yaml` (100% carry
   non-empty `reason_codes` and plain-language `reasons`).
3. Hypothesis `"No Automated Decline"` property test (120 examples across extreme fraud,
   corruption, spoof=1.0, duplicate hits, >50k estimates) proving outcome is strictly
   in `{"fast_track", "desk_review", "field_survey"}`.
4. YAML tamper test confirming loader rejects `"declined"` rules.
5. E2E Reviewer Queue -> Override (PII scrubbed + ledger event) -> Metrics -> JSONL export.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict

import pytest
from httpx import ASGITransport, AsyncClient
from hypothesis import given, settings, strategies as st

from app.auth import create_access_token
from app.database import get_db_conn, insert_claim
from app.models import ClaimRecord, ClaimStatus, MotorClaimFormDetails
from app.decisions.consistency import evaluate_story_damage_consistency
from app.decisions.triage_engine import (
    ALLOWED_TRIAGE_OUTCOMES,
    evaluate_triage,
    load_triage_table,
)
from app.main import app

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.export_overrides_to_golden import export_override_records_to_jsonl  # noqa: E402

transport = ASGITransport(app=app)


def _headers(role: str, user_id: str, org_id: str = "ORG-DEFAULT") -> Dict[str, str]:
    tok = create_access_token(
        customer_id=user_id,
        email=f"{user_id.lower()}@claimsathi.in",
        name="Stage 4 Tester",
        role=role,
        org_id=org_id,
    )
    return {"Authorization": f"Bearer {tok}"}


def test_story_damage_consistency_precision_and_no_reject() -> None:
    cases = [
        # Matching (consistent)
        ("Hit from rear at a traffic signal", [{"part_name": "bumper_rear", "damage_type": "dent"}], "consistent"),
        ("Peeche se gaadi ne takkar maari", [{"part_name": "tail_lamp", "damage_type": "crack"}], "consistent"),
        ("Front head-on collision damaged bonnet", [{"part_name": "hood", "damage_type": "dent"}], "consistent"),
        ("Bike skidded on wet road", [{"part_name": "fairing", "damage_type": "scratch"}], "consistent"),
        ("Left side scraped against pillar", [{"part_name": "front_left_door", "damage_type": "scratch"}], "consistent"),
        ("Right side mirror hit in traffic", [{"part_name": "right_mirror", "damage_type": "missing_broken"}], "consistent"),
        # Conflicting (inconsistent -> ALWAYS human_review)
        ("Hit from rear while stopped", [{"part_name": "headlamp", "damage_type": "missing_broken"}], "inconsistent"),
        ("Peeche se car lag gayi", [{"part_name": "bumper_front", "damage_type": "dent"}], "inconsistent"),
        ("Left side skid on gravel", [{"part_name": "front_right_door", "damage_type": "scratch"}], "inconsistent"),
        ("Front bumper hit a pole", [{"part_name": "bumper_rear", "damage_type": "crack"}], "inconsistent"),
        # Unclear
        ("Car got damaged yesterday", [{"part_name": "door", "damage_type": "scratch"}], "unclear"),
        ("Minor accident in parking lot", [], "unclear"),
    ]
    correct = 0
    for text, damages, expected in cases:
        res = evaluate_story_damage_consistency(text, damages)
        if res["status"] == expected:
            correct += 1
        assert res["route_action"] in ("proceed", "human_review")
        if res["status"] == "inconsistent":
            assert res["route_action"] == "human_review"
        assert res["reason_codes"] and res["reasons"]

    accuracy = correct / len(cases)
    assert accuracy >= 0.90, f"Expected consistency accuracy >= 0.90, got {accuracy:.2f}"


def test_exhaustive_triage_table_rules_and_reasons() -> None:
    table = load_triage_table()
    clean_base: Dict[str, Any] = {
        "estimate_band_high_inr": 18000,
        "loss_type": "own_damage_accident",
        "injury_or_third_party": False,
        "structural_total_loss_cue": False,
        "duplicate_hit": False,
        "max_spoof_risk": 0.05,
        "story_consistency": "consistent",
        "plate_mismatch": False,
        "binding_requires_review": False,
        "open_integrity_flag": False,
        "quarantined_file_present": False,
        "gallery_upload_present": False,
        "delayed_upload_present": False,
        "missing_compulsory_items": False,
        "evidence_count": 3,
    }

    rule_fixtures = {
        "R01_ESTIMATE_AT_OR_ABOVE_STATUTORY_LIMIT": ({**clean_base, "estimate_band_high_inr": 52000}, "field_survey"),
        "R02_THIRD_PARTY_OR_INJURY_OR_THEFT_FIRE": ({**clean_base, "injury_or_third_party": True}, "field_survey"),
        "R03_HIGH_FRAUD_DUPLICATE_OR_SPOOF_RISK": ({**clean_base, "duplicate_hit": True}, "field_survey"),
        "R04_ESTIMATE_IN_SAFETY_MARGIN_BAND": ({**clean_base, "estimate_band_high_inr": 47000}, "desk_review"),
        "R05_STORY_DAMAGE_INCONSISTENT": ({**clean_base, "story_consistency": "inconsistent"}, "desk_review"),
        "R06_BINDING_OR_PLATE_MISMATCH": ({**clean_base, "plate_mismatch": True}, "desk_review"),
        "R07_OPEN_INTEGRITY_FLAG_OR_QUARANTINE": ({**clean_base, "quarantined_file_present": True}, "desk_review"),
        "R08_GALLERY_OR_DELAYED_CAPTURE": ({**clean_base, "gallery_upload_present": True}, "desk_review"),
        "R09_MISSING_COMPULSORY_ITEMS_OR_UNCLEAR_STORY": ({**clean_base, "story_consistency": "unclear"}, "desk_review"),
        "R10_CLEAN_LIVE_FAST_TRACK": (clean_base, "fast_track"),
    }

    yaml_rule_ids = {r["rule_id"] for r in table["rules"]}
    assert set(rule_fixtures.keys()) == yaml_rule_ids, "Every YAML rule must have a dedicated test fixture."

    for rule_id, (signals, expected_outcome) in rule_fixtures.items():
        res = evaluate_triage(signals)
        assert res["outcome"] == expected_outcome, f"{rule_id}: got {res['outcome']}"
        assert res["outcome"] in ALLOWED_TRIAGE_OUTCOMES
        assert rule_id in res["matched_rule_ids"]
        assert len(res["reason_codes"]) >= 1
        assert len(res["reasons"]) >= 1
        assert res["automated_decline_possible"] is False


@settings(max_examples=120, deadline=None)
@given(
    est_high=st.floats(min_value=0.0, max_value=10_000_000.0, allow_nan=False, allow_infinity=False),
    loss_type=st.sampled_from(["own_damage_accident", "theft", "fire_natural_calamity", "third_party"]),
    injury_or_tp=st.booleans(),
    structural=st.booleans(),
    dup=st.booleans(),
    spoof=st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
    story=st.sampled_from(["consistent", "unclear", "inconsistent"]),
    plate_mm=st.booleans(),
    bind_rev=st.booleans(),
    open_flag=st.booleans(),
    quarantined=st.booleans(),
    gallery=st.booleans(),
    delayed=st.booleans(),
    missing=st.booleans(),
    ev_cnt=st.integers(min_value=0, max_value=20),
)
def test_property_zero_automated_decline_invariant(
    est_high,
    loss_type,
    injury_or_tp,
    structural,
    dup,
    spoof,
    story,
    plate_mm,
    bind_rev,
    open_flag,
    quarantined,
    gallery,
    delayed,
    missing,
    ev_cnt,
) -> None:
    """No combination of extreme risk signals may EVER emit declined/rejected."""
    res = evaluate_triage(
        {
            "estimate_band_high_inr": est_high,
            "loss_type": loss_type,
            "injury_or_third_party": injury_or_tp,
            "structural_total_loss_cue": structural,
            "duplicate_hit": dup,
            "max_spoof_risk": spoof,
            "story_consistency": story,
            "plate_mismatch": plate_mm,
            "binding_requires_review": bind_rev,
            "open_integrity_flag": open_flag,
            "quarantined_file_present": quarantined,
            "gallery_upload_present": gallery,
            "delayed_upload_present": delayed,
            "missing_compulsory_items": missing,
            "evidence_count": ev_cnt,
        }
    )
    assert res["outcome"] in ALLOWED_TRIAGE_OUTCOMES
    assert res["outcome"] not in ("declined", "rejected", "closed_declined_human")
    assert res["automated_decline_possible"] is False
    assert len(res["reason_codes"]) >= 1
    assert len(res["reasons"]) >= 1


def test_triage_yaml_rejects_declined_outcome(tmp_path: Path) -> None:
    bad_yaml = tmp_path / "bad_triage.yaml"
    bad_yaml.write_text(
        """
version: "9.9.9"
rules:
  - rule_id: "BAD_AUTO_DECLINE"
    priority: 1
    outcome: "declined"
    reason_code: "BAD"
    plain_language_reason: "Must never load"
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="ZERO_AUTO_DECLINE_VIOLATION"):
        load_triage_table(bad_yaml)


@pytest.mark.asyncio
async def test_e2e_reviewer_queue_override_metrics_and_golden_export(tmp_path: Path) -> None:
    claim_high = await insert_claim(
        ClaimRecord(
            id="CS-REV-HIGH-01",
            customer_id="USR-100001",
            organisation_id="ORG-DEFAULT",
            policy_reference="POL-REV-HIGH-01",
            insurer_name="Sample Insurer",
            policy_type="Comprehensive",
            incident_date="2026-12-20",
            incident_location="Bengaluru",
            vehicle_type="car",
            vehicle_make_model="Hyundai Creta",
            damage_description="Rear bumper hit from behind",
            transcript="Rear bumper hit from behind in Bengaluru traffic.",
            people_involved="2",
            injuries_reported="minor neck pain",
            status=ClaimStatus.DRAFT,
            motor_claim_form=MotorClaimFormDetails(
                injury_or_third_party_flag=True,
                approx_estimated_repair_cost_inr=62000,
                loss_type="own_damage_accident",
            ),
        )
    )
    claim_low = await insert_claim(
        ClaimRecord(
            id="CS-REV-LOW-01",
            customer_id="USR-100001",
            organisation_id="ORG-DEFAULT",
            policy_reference="POL-REV-LOW-01",
            insurer_name="Sample Insurer",
            policy_type="Comprehensive",
            incident_date="2026-12-21",
            incident_location="Mysuru",
            vehicle_type="bike",
            vehicle_make_model="Honda Activa 6G",
            damage_description="Minor scratch on fairing",
            transcript="Minor scratch on fairing while parking.",
            people_involved="1",
            injuries_reported="none",
            status=ClaimStatus.DRAFT,
            motor_claim_form=MotorClaimFormDetails(
                injury_or_third_party_flag=False,
                approx_estimated_repair_cost_inr=4000,
                loss_type="own_damage_accident",
            ),
        )
    )

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Claimant role MUST be forbidden from reviewer queue
        denied = await client.get("/api/v1/reviewer/queue", headers=_headers("claimant", "USR-100001"))
        assert denied.status_code == 403

        # Reviewer sees high-risk claim ordered BEFORE low-risk claim
        q_resp = await client.get("/api/v1/reviewer/queue", headers=_headers("reviewer", "REV-S47"))
        assert q_resp.status_code == 200
        q_data = q_resp.json()
        assert q_data["automated_decline_possible"] is False
        scores = {it["claim_id"]: it["composite_risk_score"] for it in q_data["queue"]}
        assert scores[claim_high.id] > scores[claim_low.id]
        ids_order = [it["claim_id"] for it in q_data["queue"]]
        assert ids_order.index(claim_high.id) < ids_order.index(claim_low.id)

        # Override with PII-bearing note -> verify PII redacted in DB feedback + ledger written
        ov_resp = await client.post(
            f"/api/v1/reviewer/claims/{claim_high.id}/override",
            headers=_headers("reviewer", "REV-S47"),
            json={
                "new_decision": "fast_track",
                "reason_code": "FALSE_POSITIVE_GENUINE_DAMAGE",
                "note": "Called claimant +919876543210 and test@example.com; confirmed minor genuine dent on KA-01-MJ-4412.",
                "ai_original_outcome": "field_survey",
            },
        )
        assert ov_resp.status_code == 200, ov_resp.text
        ov = ov_resp.json()
        assert ov["override_kind"] == "false_positive"
        assert ov["feedback_recorded"] is True
        assert "+919876543210" not in ov["reviewer_note_anonymized"]
        assert "test@example.com" not in ov["reviewer_note_anonymized"]
        assert ov["ledger_seq"] is not None

        # Verify FP/FN metrics reflect override
        m_resp = await client.get("/api/v1/reviewer/metrics", headers=_headers("reviewer", "REV-S47"))
        assert m_resp.status_code == 200
        metrics = m_resp.json()
        assert metrics["total_overrides"] >= 1
        assert metrics["false_positive_overrides"] >= 1
        assert metrics["pending_golden_export_count"] >= 1

    # Verify CLI JSONL export helper strips PII cleanly
    async with get_db_conn() as conn:
        row = await conn.fetchrow("SELECT * FROM override_dataset_feedback WHERE id = $1", ov["override_id"])
    assert row is not None
    exported_path = export_override_records_to_jsonl(
        [
            {
                "id": str(row["id"]),
                "override_kind": str(row["override_kind"]),
                "reason_code": str(row["reason_code"]),
                "reviewer_note_anonymized": str(row["reviewer_note_anonymized"]),
                "phone": "SHOULD_BE_STRIPPED",
            }
        ],
        output_dir=tmp_path,
    )
    assert exported_path is not None and exported_path.exists()
    content = exported_path.read_text(encoding="utf-8")
    parsed = json.loads(content.splitlines()[0])
    assert "phone" not in parsed
    assert "+919876543210" not in content
    assert "test@example.com" not in content
