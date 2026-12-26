"""Deterministic Local Identifier Redactor for Outbound LLM Calls [S2.8][G-04].

Replaces sensitive Indian motor-claim identifiers locally BEFORE any external
LLM API call using typed placeholders (`[VEH_REG_1]`, `[POLICY_1]`, `[PHONE_1]`,
`[ACCT_1]`, `[IFSC_1]`, `[DL_1]`), keeps the reversible map strictly in memory
per request/session (masked in logs), and restores values + accurate original
transcript character offsets (`source_span`) post-response.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from ..evidence.vehicle_identity import mask_pii_value

_INDIAN_STATE_CODES = (
    "AN|AP|AR|AS|BR|CG|CH|DD|DL|DN|GA|GJ|HP|HR|JH|JK|KA|KL|LA|LD|"
    "MH|ML|MN|MP|MZ|NL|OD|OR|PB|PY|RJ|SK|TN|TR|TS|UK|UP|WB"
)

# Ordered from most specific to least specific to prevent partial-span collisions
_DL_RE = re.compile(
    rf"(?<![A-Za-z0-9])(?:{_INDIAN_STATE_CODES})[-\s]?\d{{2}}[-\s]?(?:19|20)\d{{2}}[-\s]?\d{{7}}(?![A-Za-z0-9])",
    re.IGNORECASE,
)

_POLICY_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:POL|MOT|INS|CS|OG|HDFC|ICICI|BAJAJ|TATA|ACKO|DIGIT)[-/][A-Z0-9][A-Z0-9\-/]{4,24}(?![A-Za-z0-9])",
    re.IGNORECASE,
)

_POLICY_CONTEXT_RE = re.compile(
    r"(?i)\bpolicy(?:\s+(?:no\.?|number|id|ref(?:erence)?))?\s*[:#-]?\s*([A-Z0-9][A-Z0-9\-/]{5,24})(?![A-Za-z0-9])"
)

_VEH_REG_STD_RE = re.compile(
    rf"(?<![A-Za-z0-9])(?:{_INDIAN_STATE_CODES})[-\s]?\d{{1,2}}[-\s]?[A-Z]{{1,3}}[-\s]?\d{{1,4}}(?![A-Za-z0-9])",
    re.IGNORECASE,
)

_VEH_REG_BH_RE = re.compile(
    r"(?<![A-Za-z0-9])\d{2}[-\s]?BH[-\s]?\d{4}[-\s]?[A-HJ-NP-Z]{1,2}(?![A-Za-z0-9])",
    re.IGNORECASE,
)

# Spaced letter-by-letter spoken plates (e.g. "K A 1 7 E A 4 5 9 0")
_VEH_REG_SPOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Z]\s+[A-Z]\s+\d(?:\s+\d)?\s+[A-Z](?:\s+[A-Z])?\s+\d(?:\s+\d){1,3}(?![A-Za-z0-9])",
    re.IGNORECASE,
)

# Indic-phonetic spoken plate clusters (Telugu/Hindi/Kannada/Tamil RTO code prefixes + spoken numbers)
_VEH_REG_INDIC_RE = re.compile(
    r"(?:కేఏ|కెఎ|केए|ಕೆಎ|கேஏ|ఎంహెచ్|एमएच|డిఎల్|डीएल|టీఎన్|टीएन)(?:\s+[^\s.,!?;\n]{1,14}){2,8}"
)

_IFSC_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z]{4}0[A-Z0-9]{6}(?![A-Za-z0-9])")

_ACCT_CONTEXT_RE = re.compile(
    r"(?i)(?:account\s*(?:no\.?|number|#)?|acct\.?\s*(?:no\.?|#)?|a/c\s*(?:no\.?|#)?|khata\s*(?:no\.?|number)?|bank\s*account)\s*[:#-]?\s*(\d(?:[\d\s-]{7,20}\d))"
)

_PHONE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:\+91[-\s]?|0091[-\s]?|91[-\s]|0)?[6-9]\d{4}[-\s]?\d{5}(?![A-Za-z0-9])"
)

_ACCT_STANDALONE_RE = re.compile(r"(?<![A-Za-z0-9])(?:\d{11,18}|\d{9})(?![A-Za-z0-9])")

_PLACEHOLDER_RE = re.compile(r"\[(?:VEH_REG|POLICY|PHONE|ACCT|IFSC|DL)_\d+\]")


@dataclass(frozen=True)
class RedactedSpan:
    placeholder: str
    entity_type: str
    original_value: str
    orig_start: int
    orig_end: int
    redacted_start: int
    redacted_end: int

    def __repr__(self) -> str:
        return (
            f"RedactedSpan(placeholder={self.placeholder!r}, entity_type={self.entity_type!r}, "
            f"masked={mask_pii_value(self.original_value, 4)!r}, "
            f"orig=[{self.orig_start}:{self.orig_end}], red=[{self.redacted_start}:{self.redacted_end}])"
        )


@dataclass
class RedactionResult:
    original_text: str
    redacted_text: str
    spans: List[RedactedSpan] = field(default_factory=list)


def _canonical_entity_key(entity_type: str, value: str) -> str:
    cleaned = re.sub(r"[\s\-+]", "", (value or "").strip()).upper()
    if entity_type == "PHONE" and len(cleaned) > 10 and cleaned.startswith(("91", "0091", "0")):
        cleaned = cleaned[-10:]
    return f"{entity_type}:{cleaned}"


def _overlaps(start: int, end: int, taken: List[Tuple[int, int]]) -> bool:
    for s, e in taken:
        if start < e and end > s:
            return True
    return False


def _find_identifier_matches(text: str) -> List[Tuple[int, int, str, str]]:
    """Return non-overlapping `(start, end, entity_type, matched_text)` sorted by start offset."""
    if not text:
        return []
    matches: List[Tuple[int, int, str, str]] = []
    taken: List[Tuple[int, int]] = []

    def _add(start: int, end: int, etype: str, raw: str) -> None:
        if end <= start or _overlaps(start, end, taken):
            return
        taken.append((start, end))
        matches.append((start, end, etype, raw))

    # 1. Driving Licence (15+ chars with state+RTO+year+7digits)
    for m in _DL_RE.finditer(text):
        _add(m.start(), m.end(), "DL", m.group(0))

    # 2. Policy Numbers (prefix & contextual)
    for m in _POLICY_PREFIX_RE.finditer(text):
        raw = m.group(0)
        if any(ch.isdigit() for ch in raw):
            _add(m.start(), m.end(), "POLICY", raw)
    for m in _POLICY_CONTEXT_RE.finditer(text):
        raw = m.group(1)
        if sum(ch.isdigit() for ch in raw) >= 3:
            _add(m.start(1), m.end(1), "POLICY", raw)

    # 3. Indian Vehicle Registration Plates (Standard, BH, Spaced Spoken, Indic Phonetic)
    for m in _VEH_REG_STD_RE.finditer(text):
        _add(m.start(), m.end(), "VEH_REG", m.group(0))
    for m in _VEH_REG_BH_RE.finditer(text):
        _add(m.start(), m.end(), "VEH_REG", m.group(0))
    for m in _VEH_REG_SPOKEN_RE.finditer(text):
        _add(m.start(), m.end(), "VEH_REG", m.group(0))
    for m in _VEH_REG_INDIC_RE.finditer(text):
        _add(m.start(), m.end(), "VEH_REG", m.group(0))

    # 4. IFSC Codes (strict uppercase 4 alpha + '0' + 6 alnum with >= 3 digits in tail)
    for m in _IFSC_RE.finditer(text):
        raw = m.group(0)
        if sum(ch.isdigit() for ch in raw[5:]) >= 3:
            _add(m.start(), m.end(), "IFSC", raw)

    # 5. Contextual Bank Account Numbers (9-18 digits, including space/hyphen grouped)
    for m in _ACCT_CONTEXT_RE.finditer(text):
        raw = m.group(1).strip()
        digits = re.sub(r"\D", "", raw)
        if 9 <= len(digits) <= 18:
            _add(m.start(1), m.end(1), "ACCT", raw)

    # 6. Indian Mobile Numbers
    for m in _PHONE_RE.finditer(text):
        _add(m.start(), m.end(), "PHONE", m.group(0))

    # 7. Standalone 9-digit or 11-18 digit Bank Account Numbers
    for m in _ACCT_STANDALONE_RE.finditer(text):
        _add(m.start(), m.end(), "ACCT", m.group(0))

    matches.sort(key=lambda item: item[0])
    return matches


class RedactionSession:
    """In-memory per-request/claim identifier redaction & restoration session (masked in logs)."""

    def __init__(self) -> None:
        self._counters: Dict[str, int] = {}
        self._key_to_placeholder: Dict[str, str] = {}
        self._placeholder_to_original: Dict[str, str] = {}
        self._placeholder_to_type: Dict[str, str] = {}
        self._last_result: Optional[RedactionResult] = None

    def _get_or_assign_placeholder(self, entity_type: str, original_value: str) -> str:
        key = _canonical_entity_key(entity_type, original_value)
        existing = self._key_to_placeholder.get(key)
        if existing:
            return existing
        next_idx = self._counters.get(entity_type, 0) + 1
        self._counters[entity_type] = next_idx
        placeholder = f"[{entity_type}_{next_idx}]"
        self._key_to_placeholder[key] = placeholder
        self._placeholder_to_original[placeholder] = original_value
        self._placeholder_to_type[placeholder] = entity_type
        return placeholder

    def redact_text(self, text: str, *, record_primary: bool = False) -> RedactionResult:
        """Redact all detected identifiers in `text`, tracking exact original/redacted offsets."""
        raw = text or ""
        matches = _find_identifier_matches(raw)
        if not matches:
            res = RedactionResult(original_text=raw, redacted_text=raw, spans=[])
            if record_primary:
                self._last_result = res
            return res

        parts: List[str] = []
        spans: List[RedactedSpan] = []
        cursor = 0
        red_cursor = 0

        for start, end, etype, matched_text in matches:
            prefix = raw[cursor:start]
            parts.append(prefix)
            red_cursor += len(prefix)

            placeholder = self._get_or_assign_placeholder(etype, matched_text)
            parts.append(placeholder)
            spans.append(
                RedactedSpan(
                    placeholder=placeholder,
                    entity_type=etype,
                    original_value=matched_text,
                    orig_start=start,
                    orig_end=end,
                    redacted_start=red_cursor,
                    redacted_end=red_cursor + len(placeholder),
                )
            )
            red_cursor += len(placeholder)
            cursor = end

        parts.append(raw[cursor:])
        res = RedactionResult(original_text=raw, redacted_text="".join(parts), spans=spans)
        if record_primary:
            self._last_result = res
        return res

    def redact_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact_text(value).redacted_text
        if isinstance(value, dict):
            return {k: self.redact_value(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.redact_value(item) for item in value]
        return value

    def restore_text(self, text: str) -> str:
        """Restore all typed placeholders in `text` back to original local values."""
        if not text or not self._placeholder_to_original:
            return text

        def _repl(match: re.Match[str]) -> str:
            token = match.group(0)
            return self._placeholder_to_original.get(token, token)

        return _PLACEHOLDER_RE.sub(_repl, text)

    def restore_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.restore_text(value)
        if isinstance(value, dict):
            return {k: self.restore_value(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.restore_value(item) for item in value]
        return value

    def map_redacted_span_to_original(
        self,
        red_start: int,
        red_end: int,
        result: Optional[RedactionResult] = None,
    ) -> Optional[Tuple[int, int, str]]:
        """Map character offsets `[red_start:red_end]` in redacted text back to original text offsets."""
        res = result or self._last_result
        if res is None:
            return None
        if red_start < 0 or red_end <= red_start or red_end > len(res.redacted_text):
            return None

        def _map_pos(pos: int, is_end: bool) -> int:
            delta = 0
            for sp in res.spans:
                if pos <= sp.redacted_start:
                    break
                if sp.redacted_start < pos < sp.redacted_end:
                    return sp.orig_end if is_end else sp.orig_start
                if pos == sp.redacted_end:
                    return sp.orig_end
                delta += (sp.orig_end - sp.orig_start) - (sp.redacted_end - sp.redacted_start)
            return pos + delta

        orig_start = max(0, min(len(res.original_text), _map_pos(red_start, False)))
        orig_end = max(orig_start, min(len(res.original_text), _map_pos(red_end, True)))
        if orig_end <= orig_start:
            return None
        return orig_start, orig_end, res.original_text[orig_start:orig_end]

    def get_original_for_placeholder(self, placeholder: str) -> Optional[str]:
        return self._placeholder_to_original.get(placeholder)

    def masked_summary(self) -> Dict[str, str]:
        """Log-safe summary mapping placeholders to masked values (never raw identifiers)."""
        return {
            ph: mask_pii_value(orig, 4)
            for ph, orig in self._placeholder_to_original.items()
        }

    def __repr__(self) -> str:
        return f"RedactionSession(entities={self.masked_summary()!r})"


def redact_identifiers(text: str) -> Tuple[str, RedactionSession]:
    """Convenience helper returning `(redacted_text, session)`."""
    session = RedactionSession()
    res = session.redact_text(text, record_primary=True)
    return res.redacted_text, session
