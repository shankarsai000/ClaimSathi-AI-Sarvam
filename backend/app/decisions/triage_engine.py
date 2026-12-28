"""Versioned Triage Decision Engine with Zero-Auto-Decline Invariant [S4.6][G-14].

HARD INVARIANT:
- Output `outcome` is strictly `Literal["fast_track", "desk_review", "field_survey"]`.
- NO code path exists from automation to `declined` or `rejected`.
- Only an authorized human adjuster/org_admin can decline a claim with a recorded reason.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Literal, Optional

import yaml

AutomatedTriageOutcome = Literal["fast_track", "desk_review", "field_survey"]
ALLOWED_TRIAGE_OUTCOMES: FrozenSet[str] = frozenset({"fast_track", "desk_review", "field_survey"})
OUTCOME_SEVERITY_RANK: Dict[str, int] = {
    "fast_track": 1,
    "desk_review": 2,
    "field_survey": 3,
}

DEFAULT_TRIAGE_TABLE_PATH = Path(__file__).resolve().parent / "triage_table_v1.yaml"


def load_triage_table(table_path: Optional[Path] = None) -> Dict[str, Any]:
    """Load and strictly validate triage_table_v1.yaml against the zero-auto-decline invariant."""
    path = Path(table_path) if table_path else DEFAULT_TRIAGE_TABLE_PATH
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data.get("rules"):
        raise ValueError(f"Invalid triage table YAML at {path}")

    rules = sorted(data["rules"], key=lambda r: int(r.get("priority", 999)))
    for rule in rules:
        outcome = str(rule.get("outcome") or "").strip()
        if outcome not in ALLOWED_TRIAGE_OUTCOMES:
            raise ValueError(
                f"ZERO_AUTO_DECLINE_VIOLATION: Rule '{rule.get('rule_id')}' specifies forbidden outcome '{outcome}'. "
                f"Allowed outcomes are strictly {sorted(ALLOWED_TRIAGE_OUTCOMES)}."
            )
        if not rule.get("reason_code") or not rule.get("plain_language_reason"):
            raise ValueError(f"Rule '{rule.get('rule_id')}' must define reason_code and plain_language_reason.")

    return {
        "version": str(data.get("version", "1.0.0")),
        "claims_expert_signoff": str(data.get("claims_expert_signoff", "PENDING_EXTERNAL_CLAIMS_ADVISOR")),
        "thresholds": dict(data.get("thresholds") or {}),
        "rules": rules,
    }


@lru_cache(maxsize=1)
def get_default_triage_table() -> Dict[str, Any]:
    return load_triage_table(DEFAULT_TRIAGE_TABLE_PATH)


def _compute_composite_risk_score(signals: Dict[str, Any], outcome: AutomatedTriageOutcome) -> float:
    """Compute bounded 0..100 risk score for ordering the reviewer work queue."""
    score = 5.0
    if signals.get("duplicate_hit"):
        score += 35.0
    spoof = max(0.0, min(1.0, float(signals.get("max_spoof_risk", 0.0))))
    score += spoof * 30.0
    if signals.get("story_consistency") == "inconsistent":
        score += 18.0
    elif signals.get("story_consistency") == "unclear":
        score += 6.0
    if signals.get("plate_mismatch"):
        score += 15.0
    if signals.get("binding_requires_review"):
        score += 10.0
    if signals.get("open_integrity_flag") or signals.get("quarantined_file_present"):
        score += 12.0
    if signals.get("injury_or_third_party"):
        score += 20.0
    if str(signals.get("loss_type") or "").lower() in ("theft", "fire_natural_calamity"):
        score += 18.0
    est_high = float(signals.get("estimate_band_high_inr", 0.0))
    if est_high >= 50000:
        score += 15.0
    elif est_high >= 45000:
        score += 8.0
    if signals.get("gallery_upload_present") or signals.get("delayed_upload_present"):
        score += 5.0
    if outcome == "fast_track":
        score = min(score, 20.0)
    return round(max(0.0, min(100.0, score)), 2)


def evaluate_triage(
    signals: Dict[str, Any],
    *,
    table_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Evaluate versioned triage rules and return `{outcome, reason_codes, reasons, ...}`.

    Guaranteed never to emit `'declined'` or `'rejected'`, and always returns non-empty
    `reason_codes` and plain-language `reasons`.
    """
    table = load_triage_table(table_path) if table_path else get_default_triage_table()
    thresholds = table["thresholds"]
    stat_limit = int(thresholds.get("statutory_surveyor_threshold_inr", 50000))
    ft_ceiling = int(thresholds.get("fast_track_safety_ceiling_inr", 45000))
    spoof_thresh = float(thresholds.get("high_spoof_risk_threshold", 0.70))

    est_high = float(signals.get("estimate_band_high_inr", 0.0) or 0.0)
    loss_type = str(signals.get("loss_type") or "own_damage_accident").strip().lower()
    injury_or_tp = bool(signals.get("injury_or_third_party", False))
    structural_cue = bool(signals.get("structural_total_loss_cue", False))
    duplicate_hit = bool(signals.get("duplicate_hit", False))
    max_spoof = float(signals.get("max_spoof_risk", 0.0) or 0.0)
    story = str(signals.get("story_consistency") or "unclear").strip().lower()
    plate_mismatch = bool(signals.get("plate_mismatch", False))
    binding_review = bool(signals.get("binding_requires_review", False))
    open_flag = bool(signals.get("open_integrity_flag", False))
    quarantined = bool(signals.get("quarantined_file_present", False))
    gallery = bool(signals.get("gallery_upload_present", False))
    delayed = bool(signals.get("delayed_upload_present", False))
    missing_items = bool(signals.get("missing_compulsory_items", False))
    evidence_count = int(signals.get("evidence_count", 0) or 0)

    rule_checks = {
        "R01_ESTIMATE_AT_OR_ABOVE_STATUTORY_LIMIT": est_high >= stat_limit,
        "R02_THIRD_PARTY_OR_INJURY_OR_THEFT_FIRE": (
            injury_or_tp or loss_type in ("theft", "fire_natural_calamity") or structural_cue
        ),
        "R03_HIGH_FRAUD_DUPLICATE_OR_SPOOF_RISK": duplicate_hit or max_spoof >= spoof_thresh,
        "R04_ESTIMATE_IN_SAFETY_MARGIN_BAND": ft_ceiling <= est_high < stat_limit,
        "R05_STORY_DAMAGE_INCONSISTENT": story == "inconsistent",
        "R06_BINDING_OR_PLATE_MISMATCH": plate_mismatch or binding_review,
        "R07_OPEN_INTEGRITY_FLAG_OR_QUARANTINE": open_flag or quarantined,
        "R08_GALLERY_OR_DELAYED_CAPTURE": gallery or delayed,
        "R09_MISSING_COMPULSORY_ITEMS_OR_UNCLEAR_STORY": (
            missing_items or story == "unclear" or evidence_count <= 0
        ),
    }

    matched_rules: List[Dict[str, Any]] = []
    for rule in table["rules"]:
        rid = str(rule["rule_id"])
        if rid == "R10_CLEAN_LIVE_FAST_TRACK":
            continue
        if rule_checks.get(rid, False):
            matched_rules.append(rule)

    if not matched_rules:
        fallback = next(r for r in table["rules"] if r["rule_id"] == "R10_CLEAN_LIVE_FAST_TRACK")
        matched_rules.append(fallback)

    # Choose highest severity outcome: field_survey > desk_review > fast_track
    best_outcome_str = max(
        (str(r["outcome"]) for r in matched_rules),
        key=lambda o: OUTCOME_SEVERITY_RANK[o],
    )
    if best_outcome_str not in ALLOWED_TRIAGE_OUTCOMES:
        raise AssertionError(f"Forbidden automated triage outcome produced: {best_outcome_str}")
    outcome: AutomatedTriageOutcome = best_outcome_str  # type: ignore[assignment]

    reason_codes = [str(r["reason_code"]) for r in matched_rules]
    reasons = [str(r["plain_language_reason"]) for r in matched_rules]
    matched_rule_ids = [str(r["rule_id"]) for r in matched_rules]
    risk_score = _compute_composite_risk_score(signals, outcome)

    return {
        "outcome": outcome,
        "reason_codes": reason_codes,
        "reasons": reasons,
        "matched_rule_ids": matched_rule_ids,
        "composite_risk_score": risk_score,
        "triage_decision_table_version": table["version"],
        "claims_expert_signoff": table["claims_expert_signoff"],
        "automated_decline_possible": False,
        "statutory_surveyor_threshold_inr": stat_limit,
        "fast_track_safety_ceiling_inr": ft_ceiling,
    }
