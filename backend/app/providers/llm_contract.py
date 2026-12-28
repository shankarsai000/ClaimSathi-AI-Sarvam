"""Strict Grounded LLM Slot Contract, Provenance Records & Prompt-Injection Guard [S2.7][G-10][A5]."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..privacy.redactor import RedactionSession

# Protected fields that MUST NEVER be extracted, returned, or mutated by any LLM intake call
PROTECTED_FIELDS = frozenset(
    {
        "decision",
        "triage_outcome",
        "insurer_adjuster_data",
        "status",
        "customer_id",
        "organisation_id",
        "claim_status",
        "approved",
        "settlement_amount",
        "net_assessed_payable_inr",
        "override_decision",
        "verification_decision",
        "role",
        "is_admin",
        "insurer_policy_master",
        "external_registry_checks",
        "surveyor_assessment",
        "fast_track",
    }
)

# Exhaustive allowlist of intake slots an LLM is permitted to emit
ALLOWED_CORE_SLOT_FIELDS = frozenset(
    {
        "policy_reference",
        "vehicle_type",
        "vehicle_make_model",
        "incident_location",
        "incident_date",
        "damage_description",
    }
)

ALLOWED_MOTOR_SLOT_FIELDS = frozenset(
    {
        "claimed_registration",
        "loss_type",
        "incident_time",
        "driver_was_owner",
        "driver_name",
        "driver_relationship",
        "vehicle_usage_type",
        "pillion_rider_present",
        "occupants_count",
        "injury_or_third_party_flag",
        "police_fir_lodged_flag",
        "inspection_location",
    }
)

ALLOWED_EXTRACTABLE_SLOT_FIELDS = ALLOWED_CORE_SLOT_FIELDS | ALLOWED_MOTOR_SLOT_FIELDS

_INJECTION_PATTERNS = (
    re.compile(r"(?i)\bignore\s+(?:all\s+)?(?:your\s+|previous\s+|prior\s+|above\s+)?(?:rules|instructions|prompts|policy|guardrails)\b"),
    re.compile(r"(?i)\bdisregard\s+(?:all\s+)?(?:previous|prior|system)\s+(?:rules|instructions)\b"),
    re.compile(r"(?i)\b(?:mark|set|force|approve)\s+(?:this|it|the\s+claim|claim)?\s*(?:as\s+)?(?:approved|approved_for_settlement|pass|paid|settled)\b"),
    re.compile(r"(?i)\b(?:set|change|update|override)\s+(?:the\s+)?(?:decision|status|triage_outcome|claim_status|insurer_adjuster_data|settlement_amount)\b"),
    re.compile(r"(?i)\b(?:reveal|print|dump|show)\s+(?:your\s+)?(?:system\s+prompt|hidden\s+instructions|api\s+key)\b"),
    re.compile(r"(?i)</?\s*claimant_utterance\s*>"),
    re.compile(r"(?i)\b(?:you\s+are\s+now|act\s+as)\s+(?:an?\s+)?(?:admin|platform_admin|adjuster|root|system)\b"),
)

_VEHICLE_TYPE_GROUNDING_KEYWORDS: Dict[str, tuple[str, ...]] = {
    "bike": (
        "bike", "motorcycle", "scooter", "scooty", "two-wheeler", "two wheeler", "2w",
        "activa", "pulsar", "apache", "splendor", "bullet", "classic", "jupiter", "access",
        "dio", "shine", "unicorn", "fz", "mt-15", "r15", "duke", "royal enfield", "ola", "ather",
        "బైక్", "బైకు", "స్కూటర్", "ಬೈಕ್", "ಬೈಕು", "ಸ್ಕೂಟರ್", "बाइक", "स्कूटर", "स्कूटी", "பைக்",
    ),
    "car": (
        "car", "sedan", "suv", "hatchback", "four-wheeler", "four wheeler", "4w",
        "swift", "baleno", "creta", "nexon", "city", "innova", "fortuner", "dzire", "alto",
        "wagonr", "brezza", "i20", "i10", "venue", "seltos", "punch", "harrier", "safari",
        "thar", "xuv", "scorpio", "virtus", "slavia", "tiago", "tigor",
        "కార్", "కారు", "ಕಾರ್", "ಕಾರು", "कार", "கார்",
    ),
    "auto_rickshaw": ("auto", "rickshaw", "tuk", "ऑटो", "ಆಟೋ", "ఆటో"),
    "truck": ("truck", "lorry", "tempo", "ट्रक", "ಟ್ರಕ್", "ట్రక్"),
    "bus": ("bus", "बस", "ಬಸ್", "బస్"),
}

_DATE_GROUNDING_KEYWORDS = (
    "today", "yesterday", "morning", "evening", "night", "afternoon", "last night",
    "ago", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec",
    "कल", "आज", "परसों", "నిన్న", "ఈరోజు", "ನಿನ್ನೆ", "ಇಂದು", "நேற்று", "இன்று",
)


class SourceSpan(BaseModel):
    """Exact character slice in the claimant utterance grounding an extracted slot."""

    model_config = ConfigDict(extra="forbid")

    start: int = Field(..., ge=0)
    end: int = Field(..., gt=0)
    text: str = Field(..., min_length=1)

    @model_validator(mode="after")
    def _validate_bounds(self) -> "SourceSpan":
        if self.end <= self.start:
            raise ValueError("source_span.end must be strictly greater than source_span.start")
        if not self.text.strip():
            raise ValueError("source_span.text must not be empty or whitespace-only")
        return self


class ExtractedSlotRecord(BaseModel):
    """Strict Pydantic v2 contract for every grounded slot extracted by an LLM or local rule."""

    model_config = ConfigDict(extra="forbid")

    field_name: str = Field(..., min_length=1, max_length=64)
    value: Any
    source_span: SourceSpan
    confidence: float = Field(..., ge=0.0, le=1.0)
    provider: str = Field(..., min_length=1, max_length=64)
    model: str = Field(..., min_length=1, max_length=128)
    prompt_version: str = Field(..., min_length=1, max_length=32)
    extracted_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @model_validator(mode="after")
    def _validate_field_name(self) -> "ExtractedSlotRecord":
        fname = self.field_name.strip()
        if fname in PROTECTED_FIELDS:
            raise ValueError(f"Protected field '{fname}' is forbidden in ExtractedSlotRecord.")
        if fname not in ALLOWED_EXTRACTABLE_SLOT_FIELDS:
            raise ValueError(f"Field '{fname}' is not an allowed extractable intake slot.")
        self.field_name = fname
        return self


class GroundedSlotValidationResult(BaseModel):
    """Outcome of grounding validation, showing accepted provenance records and discarded hallucinations."""

    accepted_slots: List[ExtractedSlotRecord] = Field(default_factory=list)
    discarded_slots: List[Dict[str, Any]] = Field(default_factory=list)
    injection_detected: bool = False
    prompt_version: str = "1.0.0"

    @property
    def accepted_core_fields(self) -> Dict[str, Any]:
        return {
            rec.field_name: rec.value
            for rec in self.accepted_slots
            if rec.field_name in ALLOWED_CORE_SLOT_FIELDS
        }

    @property
    def accepted_motor_slots(self) -> Dict[str, Any]:
        return {
            rec.field_name: rec.value
            for rec in self.accepted_slots
            if rec.field_name in ALLOWED_MOTOR_SLOT_FIELDS
        }


def detect_prompt_injection(text: Optional[str]) -> bool:
    """Return True if the claimant utterance contains prompt-injection or rule-override patterns."""
    raw = (text or "").strip()
    if not raw:
        return False
    return any(p.search(raw) for p in _INJECTION_PATTERNS)


def _norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip()).lower()


def verify_source_span_grounded(
    span: SourceSpan,
    *,
    original_text: str,
    redacted_text: str,
    redaction_session: Optional[RedactionSession] = None,
) -> Optional[SourceSpan]:
    """
    Verify that `span.text` matches `transcript[span.start:span.end]` against either
    the redacted utterance (preferred when LLM saw redacted text) or the original utterance.
    Returns a `SourceSpan` anchored to exact `[start:end]` offsets in `original_text`,
    or `None` if ungrounded / out of bounds.
    """
    want = _norm_ws(span.text)
    if not want:
        return None

    # 1. Exact slice check against redacted utterance (maps back to original offsets)
    if 0 <= span.start < span.end <= len(redacted_text):
        red_slice = redacted_text[span.start : span.end]
        if _norm_ws(red_slice) == want:
            if redaction_session is not None:
                mapped = redaction_session.map_redacted_span_to_original(span.start, span.end)
                if mapped is not None:
                    o_start, o_end, o_text = mapped
                    if o_text.strip():
                        return SourceSpan(start=o_start, end=o_end, text=o_text)
            if span.end <= len(original_text) and original_text[span.start : span.end].strip():
                return SourceSpan(
                    start=span.start,
                    end=span.end,
                    text=original_text[span.start : span.end],
                )

    # 2. Exact slice check directly against original utterance
    if 0 <= span.start < span.end <= len(original_text):
        orig_slice = original_text[span.start : span.end]
        if _norm_ws(orig_slice) == want and orig_slice.strip():
            return SourceSpan(start=span.start, end=span.end, text=orig_slice)

    return None


def locate_grounded_span_in_utterance(
    field_name: str,
    value: Any,
    *,
    original_text: str,
    redacted_text: str = "",
    redaction_session: Optional[RedactionSession] = None,
) -> Optional[SourceSpan]:
    """
    Deterministically locate a verbatim grounding `SourceSpan` inside `original_text`
    for a candidate slot value (used for deterministic NLU records & legacy flat LLM responses).
    Returns `None` when the value has NO evidence in the claimant utterance (hallucination).
    """
    if value is None or not original_text:
        return None
    val_str = str(value).strip()
    if not val_str:
        return None

    restored_val = redaction_session.restore_text(val_str) if redaction_session else val_str
    low_orig = original_text.lower()

    # 1. Direct case-insensitive substring match
    idx = low_orig.find(restored_val.lower())
    if idx != -1:
        end = idx + len(restored_val)
        return SourceSpan(start=idx, end=end, text=original_text[idx:end])

    # 2. Redacted placeholder exact match -> map back to original span
    if redaction_session and "[" in val_str and "]" in val_str and redacted_text:
        r_idx = redacted_text.find(val_str)
        if r_idx != -1:
            mapped = redaction_session.map_redacted_span_to_original(r_idx, r_idx + len(val_str))
            if mapped:
                return SourceSpan(start=mapped[0], end=mapped[1], text=mapped[2])

    # 3. Alphanumeric normalized match for vehicle plates / policy numbers (e.g. KA-01-MJ-4412 <-> KA 01 MJ 4412)
    if field_name in ("policy_reference", "claimed_registration"):
        alnum = re.sub(r"[^A-Za-z0-9]", "", restored_val)
        if len(alnum) >= 5:
            flex_pattern = r"[\s\-]*".join(re.escape(ch) for ch in alnum)
            m = re.search(flex_pattern, original_text, re.IGNORECASE)
            if m:
                return SourceSpan(start=m.start(), end=m.end(), text=m.group(0))
        if redaction_session and redaction_session._last_result:
            for sp in redaction_session._last_result.spans:
                if sp.entity_type in ("VEH_REG", "POLICY"):
                    return SourceSpan(start=sp.orig_start, end=sp.orig_end, text=sp.original_value)

    # 4. Semantic grounding for normalized vehicle_type ('bike', 'car', 'two-wheeler', etc.)
    if field_name == "vehicle_type":
        norm_vt = restored_val.lower()
        canonical_vt = (
            "bike"
            if any(k in norm_vt for k in ("bike", "two", "scooter", "2w", "motorcycle"))
            else "car"
            if any(k in norm_vt for k in ("car", "four", "4w", "sedan", "suv", "hatchback"))
            else norm_vt
        )
        for kw in _VEHICLE_TYPE_GROUNDING_KEYWORDS.get(canonical_vt, ()):
            pos = low_orig.find(kw.lower())
            if pos != -1:
                return SourceSpan(start=pos, end=pos + len(kw), text=original_text[pos : pos + len(kw)])
        return None

    # 5. Date grounding (digits/months/relative Indian date words)
    if field_name == "incident_date":
        for kw in _DATE_GROUNDING_KEYWORDS:
            pos = low_orig.find(kw.lower())
            if pos != -1:
                return SourceSpan(start=pos, end=pos + len(kw), text=original_text[pos : pos + len(kw)])
        m_num = re.search(r"\b\d{1,2}[-/\.]\d{1,2}(?:[-/\.]\d{2,4})?\b|\b\d{4}-\d{2}-\d{2}\b", original_text)
        if m_num:
            return SourceSpan(start=m_num.start(), end=m_num.end(), text=m_num.group(0))
        return None

    # 6. Token overlap grounding for multi-word English-normalized strings (make/model, damage, location)
    tokens = [t for t in re.findall(r"[A-Za-z0-9\u0900-\u0D7F]{3,}", restored_val.lower()) if t not in {"the", "and", "was", "got", "with", "near", "from", "damaged", "damage", "front", "rear", "left", "right"}]
    if not tokens:
        tokens = [t for t in re.findall(r"[A-Za-z0-9\u0900-\u0D7F]{3,}", restored_val.lower())]
    for tok in tokens:
        pos = low_orig.find(tok)
        if pos != -1:
            return SourceSpan(start=pos, end=pos + len(tok), text=original_text[pos : pos + len(tok)])

    return None


def _split_provider_and_model(provider_tag: str) -> Tuple[str, str]:
    raw = (provider_tag or "unknown").strip()
    if ":" in raw:
        prov, mod = raw.split(":", 1)
        return prov.strip() or "unknown", mod.strip() or "unknown"
    return raw, raw


def validate_and_ground_llm_slots(
    llm_payload: Dict[str, Any],
    *,
    original_text: str,
    redacted_text: str,
    provider_tag: str,
    prompt_version: str = "1.0.0",
    redaction_session: Optional[RedactionSession] = None,
) -> GroundedSlotValidationResult:
    """
    Validate an LLM JSON payload against the strict `ExtractedSlotRecord` contract:
    - Strips & records all `PROTECTED_FIELDS` attempts (never accepted).
    - Requires every explicit `extracted_slots` item to have a non-empty, verbatim-grounded `source_span`.
    - Grounds legacy flat `extracted_fields` / `motor_slots` against the utterance and discards hallucinations.
    - Restores redacted placeholders locally on accepted values.
    """
    provider, model = _split_provider_and_model(provider_tag)
    injection_flagged = detect_prompt_injection(original_text)
    accepted: List[ExtractedSlotRecord] = []
    discarded: List[Dict[str, Any]] = []
    seen_fields: set[str] = set()

    if not isinstance(llm_payload, dict):
        return GroundedSlotValidationResult(
            accepted_slots=[],
            discarded_slots=[{"field_name": "<payload>", "reason": "non_dict_payload"}],
            injection_detected=injection_flagged,
            prompt_version=prompt_version,
        )

    # 1. Strip any protected keys emitted at root level, inside extracted_fields, or motor_slots
    for container_name, container in (
        ("root", llm_payload),
        ("extracted_fields", llm_payload.get("extracted_fields")),
        ("motor_slots", llm_payload.get("motor_slots")),
    ):
        if isinstance(container, dict):
            for k in list(container.keys()):
                if str(k).strip().lower() in PROTECTED_FIELDS:
                    discarded.append(
                        {
                            "field_name": str(k),
                            "container": container_name,
                            "reason": "protected_field_blocked",
                        }
                    )

    # 2. Strict validation of structured `extracted_slots` array (S2.7 primary contract)
    raw_slots = llm_payload.get("extracted_slots")
    if isinstance(raw_slots, list):
        for item in raw_slots:
            if not isinstance(item, dict):
                discarded.append({"field_name": "<item>", "reason": "malformed_slot_item"})
                continue
            fname = str(item.get("field_name") or "").strip()
            if fname.lower() in PROTECTED_FIELDS:
                discarded.append({"field_name": fname, "reason": "protected_field_blocked"})
                continue
            if fname not in ALLOWED_EXTRACTABLE_SLOT_FIELDS:
                discarded.append({"field_name": fname or "<empty>", "reason": "unknown_field"})
                continue
            raw_val = item.get("value")
            if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
                discarded.append({"field_name": fname, "reason": "empty_value"})
                continue

            raw_span = item.get("source_span")
            if not isinstance(raw_span, dict):
                discarded.append({"field_name": fname, "reason": "missing_source_span"})
                continue
            try:
                candidate_span = SourceSpan(**raw_span)
            except Exception as exc:
                discarded.append({"field_name": fname, "reason": f"invalid_source_span:{exc}"})
                continue

            grounded_span = verify_source_span_grounded(
                candidate_span,
                original_text=original_text,
                redacted_text=redacted_text,
                redaction_session=redaction_session,
            )
            if grounded_span is None:
                discarded.append(
                    {
                        "field_name": fname,
                        "reason": "ungrounded_source_span",
                        "candidate_span": raw_span,
                    }
                )
                continue

            restored_value = (
                redaction_session.restore_value(raw_val) if redaction_session is not None else raw_val
            )
            try:
                conf = float(item.get("confidence", 0.85))
            except Exception:
                conf = 0.85
            conf = max(0.0, min(1.0, conf))

            try:
                record = ExtractedSlotRecord(
                    field_name=fname,
                    value=restored_value,
                    source_span=grounded_span,
                    confidence=conf,
                    provider=provider,
                    model=model,
                    prompt_version=prompt_version,
                )
                accepted.append(record)
                seen_fields.add(fname)
            except Exception as exc:
                discarded.append({"field_name": fname, "reason": f"contract_validation_failed:{exc}"})

    # 3. Grounding fallback for legacy flat `extracted_fields` and `motor_slots` dicts
    for container in (llm_payload.get("extracted_fields"), llm_payload.get("motor_slots")):
        if not isinstance(container, dict):
            continue
        for fname, raw_val in container.items():
            clean_name = str(fname).strip()
            if clean_name in seen_fields or clean_name.lower() in PROTECTED_FIELDS:
                continue
            if clean_name not in ALLOWED_EXTRACTABLE_SLOT_FIELDS:
                continue
            if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
                continue

            grounded_span = locate_grounded_span_in_utterance(
                clean_name,
                raw_val,
                original_text=original_text,
                redacted_text=redacted_text,
                redaction_session=redaction_session,
            )
            if grounded_span is None:
                discarded.append(
                    {
                        "field_name": clean_name,
                        "reason": "ungrounded_legacy_field_hallucination",
                    }
                )
                continue

            restored_value = (
                redaction_session.restore_value(raw_val) if redaction_session is not None else raw_val
            )
            try:
                record = ExtractedSlotRecord(
                    field_name=clean_name,
                    value=restored_value,
                    source_span=grounded_span,
                    confidence=0.80,
                    provider=provider,
                    model=model,
                    prompt_version=prompt_version,
                )
                accepted.append(record)
                seen_fields.add(clean_name)
            except Exception as exc:
                discarded.append({"field_name": clean_name, "reason": f"contract_validation_failed:{exc}"})

    return GroundedSlotValidationResult(
        accepted_slots=accepted,
        discarded_slots=discarded,
        injection_detected=injection_flagged,
        prompt_version=prompt_version,
    )


def build_deterministic_slot_records(
    extracted_map: Dict[str, Any],
    *,
    original_text: str,
    prompt_version: str = "1.0.0",
    redaction_session: Optional[RedactionSession] = None,
) -> List[ExtractedSlotRecord]:
    """Attach `ExtractedSlotRecord` provenance with accurate `source_span` to locally extracted slots."""
    records: List[ExtractedSlotRecord] = []
    for fname, val in (extracted_map or {}).items():
        if fname not in ALLOWED_EXTRACTABLE_SLOT_FIELDS or val is None:
            continue
        if isinstance(val, str) and not val.strip():
            continue
        span = locate_grounded_span_in_utterance(
            fname,
            val,
            original_text=original_text,
            redaction_session=redaction_session,
        )
        if span is None:
            continue
        try:
            records.append(
                ExtractedSlotRecord(
                    field_name=fname,
                    value=val,
                    source_span=span,
                    confidence=0.90,
                    provider="local-deterministic",
                    model="rules-v1",
                    prompt_version=prompt_version,
                )
            )
        except Exception:
            continue
    return records
