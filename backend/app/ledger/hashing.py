"""Canonical JSON Serialization & Hash-Chain Primitives for Evidence Ledger [S3.1][G-08]."""

from __future__ import annotations

import hashlib
import json
from typing import Any

GENESIS_PREV_HASH = "0" * 64

VALID_LEDGER_EVENT_TYPES = frozenset(
    {
        "evidence_captured",
        "evidence_quarantined",
        "evidence_verdict",
        "statement_recorded",
        "statement_confirmed",
        "consent_recorded",
        "consent_withdrawn",
        "dossier_generated",
        "manual_override",
    }
)


def canonical_json_bytes(payload: Any) -> bytes:
    """Serialize payload into deterministic canonical UTF-8 JSON bytes."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def compute_payload_sha256(payload: Any) -> str:
    """Compute lowercase hex SHA-256 over canonical JSON payload bytes."""
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def compute_entry_hash(seq: int, prev_entry_hash: str, canonical_payload: bytes) -> str:
    """Compute SHA-256(seq || prev_hash || canonical_payload_bytes)."""
    prefix = f"{int(seq)}|{prev_entry_hash}|".encode("utf-8")
    return hashlib.sha256(prefix + canonical_payload).hexdigest()
