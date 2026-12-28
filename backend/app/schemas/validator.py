"""JSON Schema Draft 2020-12 Validator for ClaimSathi Canonical Dossier v1.0.0 [S2.6]."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict

import jsonschema

CANONICAL_SCHEMA_VERSION = "1.0.0"
CANONICAL_SCHEMA_PATH = Path(__file__).resolve().parent / "canonical_dossier_v1.0.json"


class CanonicalSchemaValidationError(ValueError):
    """Raised when a Canonical Dossier JSON payload violates canonical_dossier_v1.0.json."""


@lru_cache(maxsize=1)
def load_canonical_dossier_schema() -> Dict[str, Any]:
    return json.loads(CANONICAL_SCHEMA_PATH.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def _get_canonical_validator() -> jsonschema.Draft202012Validator:
    return jsonschema.Draft202012Validator(load_canonical_dossier_schema())


def validate_canonical_dossier(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Validate `payload` against canonical_dossier_v1.0.json (Draft 2020-12)."""
    if not isinstance(payload, dict):
        raise CanonicalSchemaValidationError("Canonical dossier payload must be a JSON object.")

    validator = _get_canonical_validator()
    errors = sorted(validator.iter_errors(payload), key=lambda e: list(e.path))
    if errors:
        first = errors[0]
        path_str = ".".join(str(p) for p in first.path) or "<root>"
        raise CanonicalSchemaValidationError(
            f"Canonical dossier schema validation failed at '{path_str}': {first.message}"
        )
    return payload
