"""Versioned Prompt Registry & Untrusted Utterance Delimiter Helpers [S2.7][G-10]."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List

import yaml

PROMPTS_DIR = Path(__file__).resolve().parent
DEFAULT_INTAKE_PROMPT_VERSION = "1.0.0"

_DELIMITER_TAG_RE = re.compile(r"</?\s*claimant_utterance\s*>", re.IGNORECASE)


@dataclass(frozen=True)
class IntakePromptSpec:
    prompt_id: str
    prompt_version: str
    open_delimiter: str
    close_delimiter: str
    system_prompt_template: str
    compact_system_prompt_template: str
    protected_fields: tuple[str, ...]

    def render_system_prompt(
        self,
        *,
        lang: str,
        safety_already_checked: bool,
        already_captured: Dict[str, Any],
        still_missing: List[str],
    ) -> str:
        return self.system_prompt_template.format(
            prompt_version=self.prompt_version,
            lang=lang,
            safety_already_checked_json=json.dumps(bool(safety_already_checked)),
            already_captured_json=json.dumps(already_captured, ensure_ascii=False),
            still_missing_json=json.dumps(still_missing),
        )

    def render_compact_prompt(
        self,
        *,
        lang: str,
        already_captured: Dict[str, Any],
        still_missing: List[str],
    ) -> str:
        return self.compact_system_prompt_template.format(
            prompt_version=self.prompt_version,
            lang=lang,
            already_captured_json=json.dumps(already_captured, ensure_ascii=False),
            still_missing_json=json.dumps(still_missing),
        )


@lru_cache(maxsize=8)
def load_intake_prompt(version: str = DEFAULT_INTAKE_PROMPT_VERSION) -> IntakePromptSpec:
    """Load a versioned YAML intake prompt from `backend/app/prompts/intake/v<version>.yaml`."""
    clean_ver = (version or DEFAULT_INTAKE_PROMPT_VERSION).strip().lstrip("v")
    prompt_path = PROMPTS_DIR / "intake" / f"v{clean_ver}.yaml"
    if not prompt_path.exists():
        raise FileNotFoundError(f"Versioned intake prompt not found: {prompt_path}")
    raw = yaml.safe_load(prompt_path.read_text(encoding="utf-8")) or {}
    delims = raw.get("delimiters") or {}
    return IntakePromptSpec(
        prompt_id=str(raw.get("prompt_id") or f"claimsathi.intake.v{clean_ver}"),
        prompt_version=str(raw.get("prompt_version") or clean_ver),
        open_delimiter=str(delims.get("open") or "<claimant_utterance>"),
        close_delimiter=str(delims.get("close") or "</claimant_utterance>"),
        system_prompt_template=str(raw["system_prompt_template"]),
        compact_system_prompt_template=str(raw["compact_system_prompt_template"]),
        protected_fields=tuple(str(f) for f in (raw.get("protected_fields") or [])),
    )


def wrap_untrusted_utterance(text: str, spec: IntakePromptSpec | None = None) -> str:
    """Escape embedded delimiter tags and wrap claimant text as untrusted data."""
    prompt_spec = spec or load_intake_prompt()
    sanitized = _DELIMITER_TAG_RE.sub("[blocked_delimiter]", text or "")
    return f"{prompt_spec.open_delimiter}\n{sanitized}\n{prompt_spec.close_delimiter}"
