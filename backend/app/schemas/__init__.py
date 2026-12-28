"""Versioned Canonical Dossier JSON Schema helpers [S2.6]."""

from .validator import (
    CANONICAL_SCHEMA_PATH,
    CANONICAL_SCHEMA_VERSION,
    CanonicalSchemaValidationError,
    load_canonical_dossier_schema,
    validate_canonical_dossier,
)

__all__ = [
    "CANONICAL_SCHEMA_PATH",
    "CANONICAL_SCHEMA_VERSION",
    "CanonicalSchemaValidationError",
    "load_canonical_dossier_schema",
    "validate_canonical_dossier",
]
