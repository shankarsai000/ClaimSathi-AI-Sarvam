"""Multi-Angle Vehicle-Level Part Damage Deduplication Aggregator [S4.3][G-11].

Aggregates photo-level `(part_name, damage_type, severity)` detections across all angles/shots
of a claim so the same physical damage seen from 3 angles is counted ONCE, retaining the
highest observed severity (`minor < moderate < severe`) and full `evidence_ids` provenance.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

SEVERITY_RANK: Dict[str, int] = {
    "minor": 1,
    "moderate": 2,
    "severe": 3,
}
RANK_TO_SEVERITY: Dict[int, str] = {v: k for k, v in SEVERITY_RANK.items()}

SIDE_QUALIFIABLE_PARTS = {
    "door",
    "fender",
    "mirror",
    "fairing",
    "headlamp",
    "tail_lamp",
    "fork",
    "wheel_rim",
    "silencer",
    "quarter_panel",
}

PART_ALIASES: Dict[str, str] = {
    "front_bumper": "bumper_front",
    "bumper": "bumper_front",
    "rear_bumper": "bumper_rear",
    "back_bumper": "bumper_rear",
    "bonnet": "hood",
    "front_hood": "hood",
    "headlight": "headlamp",
    "front_lamp": "headlamp",
    "taillight": "tail_lamp",
    "rear_lamp": "tail_lamp",
    "windscreen": "windshield",
    "front_glass": "windshield",
    "exhaust": "silencer",
    "muffler": "silencer",
    "petrol_tank": "fuel_tank",
    "tank": "fuel_tank",
    "orvm": "mirror",
    "side_mirror": "mirror",
    "apron": "fairing",
    "cowl": "fairing",
    "front_fork": "fork",
    "rim": "wheel_rim",
    "alloy": "wheel_rim",
}

DAMAGE_TYPE_ALIASES: Dict[str, str] = {
    "dent": "dent",
    "bike_dent": "dent",
    "scratch": "scratch",
    "bike_scratch": "scratch",
    "crack": "crack",
    "shatter": "shatter",
    "glass_shatter": "shatter",
    "glass shatter": "shatter",
    "missing_broken": "missing_broken",
    "broken": "missing_broken",
    "lamp_broken": "missing_broken",
    "lamp broken": "missing_broken",
    "broken_headlamp": "missing_broken",
    "broken_fairing": "missing_broken",
    "missing": "missing_broken",
    "tire_flat": "missing_broken",
    "tire flat": "missing_broken",
}

DIRECTION_PREFIXES = (
    "front_left_",
    "front_right_",
    "rear_left_",
    "rear_right_",
    "left_",
    "right_",
    "front_",
    "rear_",
)


def normalize_part_name(
    part_name: Optional[str],
    *,
    view_angle: Optional[str] = None,
    side: Optional[str] = None,
) -> str:
    """Normalize part name into canonical Indian 2W/4W taxonomy, preserving directional qualifiers."""
    raw = (part_name or "unknown_part").strip().lower().replace("-", "_").replace(" ", "_")
    raw = PART_ALIASES.get(raw, raw)

    # Check if an explicit directional prefix already exists (e.g., front_left_door)
    for pfx in DIRECTION_PREFIXES:
        if raw.startswith(pfx):
            base = raw[len(pfx) :]
            base = PART_ALIASES.get(base, base)
            if base in ("bumper_front", "bumper_rear"):
                return base
            return f"{pfx}{base}"

    # Apply explicit `side` or directional `view_angle` only to side-qualifiable parts
    if raw in SIDE_QUALIFIABLE_PARTS:
        eff_side = (side or "").strip().lower()
        if not eff_side and view_angle:
            va = view_angle.strip().lower()
            if "front_left" in va:
                eff_side = "front_left"
            elif "front_right" in va:
                eff_side = "front_right"
            elif "rear_left" in va:
                eff_side = "rear_left"
            elif "rear_right" in va:
                eff_side = "rear_right"
            elif va in ("left", "left_side"):
                eff_side = "left"
            elif va in ("right", "right_side"):
                eff_side = "right"
        if eff_side in ("left", "right", "front_left", "front_right", "rear_left", "rear_right"):
            return f"{eff_side}_{raw}"
    return raw


def normalize_damage_type(damage_type: Optional[str]) -> str:
    raw = (damage_type or "dent").strip().lower().replace("-", "_")
    if raw in DAMAGE_TYPE_ALIASES:
        return DAMAGE_TYPE_ALIASES[raw]
    raw_space = raw.replace("_", " ")
    if raw_space in DAMAGE_TYPE_ALIASES:
        return DAMAGE_TYPE_ALIASES[raw_space]
    return raw


def normalize_severity(severity: Optional[str]) -> str:
    raw = (severity or "moderate").strip().lower()
    if raw in SEVERITY_RANK:
        return raw
    return "moderate"


def aggregate_vehicle_level_damages(
    photo_detections: Sequence[Dict[str, Any]],
    *,
    claim_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Deduplicate damaged parts across multiple photos/angles of the same claim.

    Accepts either:
    - Photo envelopes: `[{"evidence_id": "EV-1", "view_angle": "front_wide", "detections": [...]}]`
    - Or flat detection dicts optionally carrying `"evidence_id"` and `"view_angle"`.

    Returns:
      - `damage_count`: unique count of `(canonical_part_name, normalized_damage_type)`
      - `raw_detection_count`: total un-deduplicated detections across all shots
      - `deduplicated_removed`: duplicates collapsed
      - `highest_severity`: max severity across all unique damages (`minor < moderate < severe` or `none`)
      - `damages`: list of unique merged damage entries with `evidence_ids` & `angles_observed`
    """
    merged: Dict[Tuple[str, str], Dict[str, Any]] = {}
    total_raw = 0

    for item in photo_detections or []:
        if "detections" in item and isinstance(item["detections"], list):
            ev_id = str(item.get("evidence_id") or "unknown_evidence")
            view_angle = item.get("view_angle")
            dets = item["detections"]
        else:
            ev_id = str(item.get("evidence_id") or "unknown_evidence")
            view_angle = item.get("view_angle")
            dets = [item]

        for det in dets:
            total_raw += 1
            raw_part = det.get("part_name") or det.get("part") or det.get("class_name") or "unknown_part"
            raw_dmg = det.get("damage_type") or det.get("class_name") or "dent"
            raw_sev = det.get("severity") or (
                "severe"
                if float(det.get("area_ratio", 0.0)) >= 0.22
                else ("moderate" if float(det.get("area_ratio", 0.0)) >= 0.10 else "minor")
            )

            canon_part = normalize_part_name(raw_part, view_angle=view_angle, side=det.get("side"))
            canon_dmg = normalize_damage_type(raw_dmg)
            canon_sev = normalize_severity(raw_sev)
            sev_rank = SEVERITY_RANK[canon_sev]
            conf = float(det.get("confidence", 0.0))
            area_ratio = float(det.get("area_ratio", 0.0))

            key = (canon_part, canon_dmg)
            if key not in merged:
                merged[key] = {
                    "part_name": canon_part,
                    "damage_type": canon_dmg,
                    "class_name": str(det.get("class_name") or canon_dmg),
                    "severity": canon_sev,
                    "severity_rank": sev_rank,
                    "max_confidence": round(conf, 4),
                    "max_area_ratio": round(area_ratio, 6),
                    "observation_count": 1,
                    "evidence_ids": [ev_id],
                    "angles_observed": [str(view_angle)] if view_angle else [],
                    "vehicle_category": det.get("vehicle_category"),
                    "representative_bbox": det.get("bbox"),
                }
            else:
                rec = merged[key]
                rec["observation_count"] += 1
                if ev_id not in rec["evidence_ids"]:
                    rec["evidence_ids"].append(ev_id)
                if view_angle and str(view_angle) not in rec["angles_observed"]:
                    rec["angles_observed"].append(str(view_angle))
                if sev_rank > rec["severity_rank"]:
                    rec["severity_rank"] = sev_rank
                    rec["severity"] = canon_sev
                    rec["representative_bbox"] = det.get("bbox")
                if conf > rec["max_confidence"]:
                    rec["max_confidence"] = round(conf, 4)
                if area_ratio > rec["max_area_ratio"]:
                    rec["max_area_ratio"] = round(area_ratio, 6)

    deduped_list: List[Dict[str, Any]] = []
    part_summary: Dict[str, List[str]] = {}
    highest_rank = 0
    for rec in sorted(merged.values(), key=lambda r: (-r["severity_rank"], r["part_name"], r["damage_type"])):
        rec["evidence_ids"] = sorted(rec["evidence_ids"])
        rec["angles_observed"] = sorted(rec["angles_observed"])
        highest_rank = max(highest_rank, rec["severity_rank"])
        part_summary.setdefault(rec["part_name"], []).append(f"{rec['damage_type']}:{rec['severity']}")
        public_rec = {k: v for k, v in rec.items() if k != "severity_rank"}
        deduped_list.append(public_rec)

    return {
        "claim_id": claim_id,
        "damage_count": len(deduped_list),
        "raw_detection_count": total_raw,
        "deduplicated_removed": max(0, total_raw - len(deduped_list)),
        "highest_severity": RANK_TO_SEVERITY.get(highest_rank, "none"),
        "damages": deduped_list,
        "part_summary": part_summary,
    }
