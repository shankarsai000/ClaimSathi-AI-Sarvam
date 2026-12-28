"""Story-Damage Consistency Engine [S4.5][G-12].

Compares the claimant's narrated impact (direction, part, cause from voice/form statement)
against detected visual damages using deterministic directional/part-zone rules first.
Optional multimodal/LLM second-opinion hook is gated behind `ENABLE_MULTIMODAL_CONSISTENCY=true`
and respects PII redaction and `india_only` org residency constraints.

HARD POLICY: `inconsistent` ALWAYS routes to `human_review` — NEVER rejection or decline.
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Literal, Optional, Sequence, Set, Tuple

ConsistencyStatus = Literal["consistent", "unclear", "inconsistent"]

# Opposing directional pairs (zero overlap across these => inconsistent -> human_review)
OPPOSING_ZONE_PAIRS: Tuple[Tuple[str, str], ...] = (
    ("front", "rear"),
    ("rear", "front"),
    ("left", "right"),
    ("right", "left"),
)

# Regex rules extracting narrated impact directions/causes across English & Hinglish
_NARRATIVE_ZONE_PATTERNS: Dict[str, re.Pattern[str]] = {
    "front": re.compile(
        r"\b(?:front|frontal|head[\s\-]?on|bonnet|hood|windshield|windscreen|headlamp|headlight|bumper[\s\-_]?front|front[\s\-_]?bumper|aage|samne|saamne|fork)\b",
        re.IGNORECASE,
    ),
    "rear": re.compile(
        r"\b(?:rear|rear[\s\-]?end(?:ed)?|back|behind|tail[\s\-]?lamp|taillight|tailgate|trunk|boot|dickie|dickey|peeche|piche|bumper[\s\-_]?rear|rear[\s\-_]?bumper)\b",
        re.IGNORECASE,
    ),
    "left": re.compile(
        r"\b(?:left|left[\s\-]?side|lh|baaye|baye|front[\s\-_]?left|rear[\s\-_]?left)\b",
        re.IGNORECASE,
    ),
    "right": re.compile(
        r"\b(?:right|right[\s\-]?side|rh|daaye|daye|front[\s\-_]?right|rear[\s\-_]?right)\b",
        re.IGNORECASE,
    ),
    "rollover_skid": re.compile(
        r"\b(?:skid(?:ded)?|slip(?:ped)?|fell|fall|rollover|overturn(?:ed)?|fisal|gir\s+gaya|slide)\b",
        re.IGNORECASE,
    ),
    "stationary": re.compile(
        r"\b(?:parked|stationary|unattended|khadi|standing\s+still)\b",
        re.IGNORECASE,
    ),
}

_SKID_COMPATIBLE_PARTS = frozenset(
    {"fairing", "fuel_tank", "mirror", "silencer", "door", "fender", "wheel_rim", "fork", "bumper_front", "bumper_rear"}
)


def extract_narrated_zones(statement_text: Optional[str]) -> Set[str]:
    """Extract canonical impact zones mentioned in the claimant's narrative."""
    text = (statement_text or "").strip()
    if not text:
        return set()
    zones: Set[str] = set()
    for zone, pat in _NARRATIVE_ZONE_PATTERNS.items():
        if pat.search(text):
            zones.add(zone)
    return zones


def extract_visual_zones(damages: Sequence[Dict[str, Any]]) -> Tuple[Set[str], Set[str]]:
    """Map detected part-level damages to directional zones and base part names."""
    zones: Set[str] = set()
    base_parts: Set[str] = set()
    for d in damages or []:
        part = str(d.get("part_name") or d.get("part") or d.get("class_name") or "").strip().lower().replace("-", "_").replace(" ", "_")
        if not part:
            continue
        base_parts.add(part)

        # Explicit directional prefixes
        if "front_left" in part:
            zones.update({"front", "left"})
        elif "front_right" in part:
            zones.update({"front", "right"})
        elif "rear_left" in part:
            zones.update({"rear", "left"})
        elif "rear_right" in part:
            zones.update({"rear", "right"})
        elif part.startswith("left_"):
            zones.add("left")
        elif part.startswith("right_"):
            zones.add("right")

        # Inherently front / rear parts
        if any(tok in part for tok in ("bumper_front", "front_bumper", "hood", "bonnet", "headlamp", "headlight", "windshield", "windscreen", "fork", "grille", "glass_shatter", "glass shatter")):
            zones.add("front")
        if any(tok in part for tok in ("bumper_rear", "rear_bumper", "tail_lamp", "taillight", "trunk_lid")):
            zones.add("rear")

        # Check raw base names after stripping prefixes
        stripped = re.sub(r"^(front_left|front_right|rear_left|rear_right|front|rear|left|right)_", "", part)
        base_parts.add(stripped)

    return zones, base_parts


def _run_optional_multimodal_second_opinion(
    statement_text: str,
    damages: Sequence[Dict[str, Any]],
    *,
    organisation_id: str = "ORG-DEFAULT",
    india_only: bool = False,
) -> Optional[Dict[str, Any]]:
    """Optional second-opinion hook (strictly opt-in via ENABLE_MULTIMODAL_CONSISTENCY=true)."""
    if os.getenv("ENABLE_MULTIMODAL_CONSISTENCY", "false").strip().lower() not in ("1", "true", "yes"):
        return None
    if india_only:
        return {
            "provider": "india_only_skipped_external",
            "rationale": "External multimodal second opinion skipped under india_only data residency mode.",
        }
    try:
        from ..privacy.redactor import redact_identifiers

        redacted_stmt, _ = redact_identifiers(statement_text)
        return {
            "provider": "redacted_second_opinion_ready",
            "rationale": f"Redacted summary prepared ({len(redacted_stmt)} chars, {len(damages)} visual damages); deterministic rules authoritative.",
        }
    except Exception:
        return None


def evaluate_story_damage_consistency(
    statement_text: Optional[str],
    damages: Sequence[Dict[str, Any]],
    *,
    organisation_id: str = "ORG-DEFAULT",
    india_only: bool = False,
) -> Dict[str, Any]:
    """Compare narrated impact story vs visual part damages.

    Returns:
      - `status`: `'consistent' | 'unclear' | 'inconsistent'`
      - `route_action`: `'proceed'` or `'human_review'` (NEVER `'reject'` or `'decline'`)
      - `reason_codes`, `reasons`, `narrated_zones`, `visual_zones`, `matched_zones`, `conflicting_pairs`
    """
    narrated_zones = extract_narrated_zones(statement_text)
    visual_zones, base_parts = extract_visual_zones(damages)
    directional_narrated = narrated_zones & {"front", "rear", "left", "right"}
    directional_visual = visual_zones & {"front", "rear", "left", "right"}

    second_opinion = _run_optional_multimodal_second_opinion(
        statement_text or "",
        damages,
        organisation_id=organisation_id,
        india_only=india_only,
    )

    if not damages or (not directional_narrated and "rollover_skid" not in narrated_zones):
        return {
            "status": "unclear",
            "route_action": "human_review",
            "narrated_zones": sorted(narrated_zones),
            "visual_zones": sorted(visual_zones),
            "matched_zones": [],
            "conflicting_pairs": [],
            "reason_codes": ["NARRATIVE_OR_VISUAL_ZONE_INSUFFICIENT"],
            "reasons": [
                "Insufficient directional cues in the narrated statement or visual damages to confirm alignment; routed for human review."
            ],
            "second_opinion": second_opinion,
        }

    # Check rollover/skid compatibility when no conflicting opposite direction is stated
    skid_match = "rollover_skid" in narrated_zones and bool(base_parts & _SKID_COMPATIBLE_PARTS)
    overlap = sorted(directional_narrated & directional_visual)

    # Check strict directional opposition (e.g. narrated rear-only vs visual front-only)
    conflicts: List[str] = []
    if directional_narrated and directional_visual and not overlap:
        for nz, vz in OPPOSING_ZONE_PAIRS:
            if nz in directional_narrated and vz in directional_visual:
                pair = f"narrated:{nz}_vs_visual:{vz}"
                if pair not in conflicts:
                    conflicts.append(pair)

    if conflicts:
        return {
            "status": "inconsistent",
            "route_action": "human_review",
            "narrated_zones": sorted(narrated_zones),
            "visual_zones": sorted(visual_zones),
            "matched_zones": [],
            "conflicting_pairs": conflicts,
            "reason_codes": ["STORY_DAMAGE_DIRECTION_CONFLICT"],
            "reasons": [
                f"Narrated impact direction conflicts with detected visual damage ({', '.join(conflicts)}). "
                "Routed for human review — never automated rejection or decline."
            ],
            "second_opinion": second_opinion,
        }

    if overlap or skid_match:
        matched = overlap if overlap else ["rollover_skid"]
        return {
            "status": "consistent",
            "route_action": "proceed",
            "narrated_zones": sorted(narrated_zones),
            "visual_zones": sorted(visual_zones),
            "matched_zones": matched,
            "conflicting_pairs": [],
            "reason_codes": ["STORY_DAMAGE_ZONES_ALIGNED"],
            "reasons": [
                f"Claimant statement aligns with detected visual damage zones ({', '.join(matched)})."
            ],
            "second_opinion": second_opinion,
        }

    return {
        "status": "unclear",
        "route_action": "human_review",
        "narrated_zones": sorted(narrated_zones),
        "visual_zones": sorted(visual_zones),
        "matched_zones": [],
        "conflicting_pairs": [],
        "reason_codes": ["STORY_DAMAGE_PARTIAL_AMBIGUITY"],
        "reasons": [
            "Detected damaged parts lack explicit directional confirmation matching the statement; routed for human desk review."
        ],
        "second_opinion": second_opinion,
    }
