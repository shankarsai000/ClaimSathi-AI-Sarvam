"""Append-Only Evidence Ledger Writer & WORM Head Anchor Service [S3.1][G-08]."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from uuid import uuid4

import asyncpg

from ..auth import DEFAULT_ORG_ID
from ..database import get_db_conn, get_db_tx
from ..storage import ObjectStorageService, get_storage_service
from .hashing import (
    GENESIS_PREV_HASH,
    VALID_LEDGER_EVENT_TYPES,
    canonical_json_bytes,
    compute_entry_hash,
)
from .kms import LedgerKMSSigner, fetch_rfc3161_tsa_token, get_ledger_kms_signer

# Dedicated 64-bit PostgreSQL advisory transaction lock preventing hash-chain forks
LEDGER_ADVISORY_LOCK_KEY = 4851303923493545298


def _parse_json_obj(raw: Any) -> Any:
    if isinstance(raw, str):
        return json.loads(raw)
    return raw


def _ledger_row_to_dict(row: asyncpg.Record) -> Dict[str, Any]:
    return {
        "seq": int(row["seq"]),
        "entry_id": str(row["entry_id"]),
        "organisation_id": row["organisation_id"],
        "claim_id": row["claim_id"],
        "event_type": row["event_type"],
        "actor_id": row["actor_id"],
        "payload_canonical_json": _parse_json_obj(row["payload_canonical_json"]),
        "payload_sha256": str(row["payload_sha256"]).strip(),
        "prev_entry_hash": str(row["prev_entry_hash"]).strip(),
        "entry_hash": str(row["entry_hash"]).strip(),
        "recorded_at": row["recorded_at"].isoformat() if row["recorded_at"] else None,
    }


def _head_row_to_dict(row: asyncpg.Record) -> Dict[str, Any]:
    return {
        "head_id": str(row["head_id"]),
        "head_seq": int(row["head_seq"]),
        "head_hash": str(row["head_hash"]).strip(),
        "kms_key_id": row["kms_key_id"],
        "signature_b64": row["signature_b64"],
        "tsa_token_b64": row["tsa_token_b64"],
        "worm_s3_key": row["worm_s3_key"],
        "signed_at": row["signed_at"].isoformat() if row["signed_at"] else None,
    }


async def _append_in_tx(
    conn: asyncpg.Connection,
    *,
    organisation_id: str,
    claim_id: Optional[str],
    event_type: str,
    actor_id: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    await conn.execute("SELECT pg_advisory_xact_lock($1)", LEDGER_ADVISORY_LOCK_KEY)
    tip = await conn.fetchrow("SELECT seq, entry_hash FROM evidence_ledger ORDER BY seq DESC LIMIT 1")
    next_seq = (int(tip["seq"]) + 1) if tip else 1
    prev_hash = str(tip["entry_hash"]).strip() if tip else GENESIS_PREV_HASH

    safe_claim_id: Optional[str] = claim_id
    if safe_claim_id:
        exists = await conn.fetchval("SELECT 1 FROM claims WHERE id = $1", safe_claim_id)
        if not exists:
            safe_claim_id = None

    canon_bytes = canonical_json_bytes(payload)
    payload_sha256 = hashlib.sha256(canon_bytes).hexdigest()
    entry_hash = compute_entry_hash(next_seq, prev_hash, canon_bytes)
    entry_uuid = uuid4()
    now = datetime.now(timezone.utc)

    row = await conn.fetchrow(
        """
        INSERT INTO evidence_ledger (
            seq, entry_id, organisation_id, claim_id, event_type, actor_id,
            payload_canonical_json, payload_sha256, prev_entry_hash, entry_hash, recorded_at
        ) VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8, $9, $10, $11)
        RETURNING *
        """,
        next_seq,
        entry_uuid,
        (organisation_id or DEFAULT_ORG_ID).strip(),
        safe_claim_id,
        event_type,
        str(actor_id or "system"),
        canon_bytes.decode("utf-8"),
        payload_sha256,
        prev_hash,
        entry_hash,
        now,
    )
    await conn.execute("SELECT setval('evidence_ledger_seq_seq', $1, true)", next_seq)
    assert row is not None
    return _ledger_row_to_dict(row)


async def append_ledger_event(
    *,
    organisation_id: str,
    claim_id: Optional[str],
    event_type: str,
    actor_id: str,
    payload: Dict[str, Any],
    conn: Optional[asyncpg.Connection] = None,
) -> Dict[str, Any]:
    """Append a canonical, hash-chained entry to `evidence_ledger` under serialized advisory lock."""
    norm_type = (event_type or "").strip()
    if norm_type not in VALID_LEDGER_EVENT_TYPES:
        raise ValueError(
            f"Unsupported evidence_ledger event_type '{event_type}'. "
            f"Expected one of {sorted(VALID_LEDGER_EVENT_TYPES)}."
        )
    if not isinstance(payload, dict):
        raise ValueError("evidence_ledger payload must be a JSON object dict.")

    if conn is not None:
        return await _append_in_tx(
            conn,
            organisation_id=organisation_id,
            claim_id=claim_id,
            event_type=norm_type,
            actor_id=actor_id,
            payload=payload,
        )

    async with get_db_tx(org_id=organisation_id or DEFAULT_ORG_ID, role="system", enforce_app_role=False) as tx_conn:
        return await _append_in_tx(
            tx_conn,
            organisation_id=organisation_id,
            claim_id=claim_id,
            event_type=norm_type,
            actor_id=actor_id,
            payload=payload,
        )


async def get_latest_ledger_head() -> Optional[Dict[str, Any]]:
    async with get_db_conn() as conn:
        row = await conn.fetchrow("SELECT * FROM evidence_ledger_heads ORDER BY head_seq DESC, signed_at DESC LIMIT 1")
        return _head_row_to_dict(row) if row else None


async def get_claim_ledger_events(claim_id: str) -> List[Dict[str, Any]]:
    async with get_db_conn() as conn:
        rows = await conn.fetch(
            "SELECT * FROM evidence_ledger WHERE claim_id = $1 ORDER BY seq ASC",
            claim_id,
        )
        return [_ledger_row_to_dict(r) for r in rows]


async def sign_and_anchor_ledger_head(
    *,
    signer: Optional[LedgerKMSSigner] = None,
    storage: Optional[ObjectStorageService] = None,
    force: bool = False,
    anchor_prefix: str = "anchors",
) -> Optional[Dict[str, Any]]:
    """Sign the current `evidence_ledger` head with KMS/HSM and persist anchor JSON into WORM S3."""
    eff_signer = signer or get_ledger_kms_signer()
    eff_storage = storage or get_storage_service()
    norm_prefix = (anchor_prefix or "anchors").strip().strip("/")

    async with get_db_tx(role="system", enforce_app_role=False) as conn:
        await conn.execute("SELECT pg_advisory_xact_lock($1)", LEDGER_ADVISORY_LOCK_KEY)
        tip = await conn.fetchrow("SELECT seq, entry_hash FROM evidence_ledger ORDER BY seq DESC LIMIT 1")
        if not tip:
            return None
        head_seq = int(tip["seq"])
        head_hash = str(tip["entry_hash"]).strip()

        existing_head = await conn.fetchrow(
            "SELECT * FROM evidence_ledger_heads WHERE head_seq = $1 ORDER BY signed_at DESC LIMIT 1",
            head_seq,
        )
        if existing_head and not force:
            return _head_row_to_dict(existing_head)

        now = datetime.now(timezone.utc)
        head_uuid = uuid4()
        head_id_str = str(head_uuid)
        head_payload = {
            "schema": "claimsathi.ledger_head.v1",
            "head_id": head_id_str,
            "head_seq": head_seq,
            "head_hash": head_hash,
            "kms_key_id": eff_signer.key_id,
            "algorithm": eff_signer.algorithm,
            "signed_at": now.isoformat(),
        }
        head_canon_bytes = canonical_json_bytes(head_payload)
        head_digest_bytes = hashlib.sha256(head_canon_bytes).digest()
        head_digest_hex = head_digest_bytes.hex()
        sig_bytes = eff_signer.sign_digest(head_digest_bytes)
        sig_b64 = base64.b64encode(sig_bytes).decode("ascii")
        tsa_token_b64 = fetch_rfc3161_tsa_token(head_digest_hex)
        pub_key_sha256 = hashlib.sha256(eff_signer.get_public_key_pem()).hexdigest()

        anchor_doc = {
            **head_payload,
            "head_digest_sha256": head_digest_hex,
            "signature_b64": sig_b64,
            "tsa_token_b64": tsa_token_b64,
            "public_key_sha256": pub_key_sha256,
        }
        anchor_bytes = canonical_json_bytes(anchor_doc)

        base_key = f"{norm_prefix}/{now.year:04d}/{now.month:02d}/{head_seq}.json"
        worm_key = f"{norm_prefix}/{now.year:04d}/{now.month:02d}/{head_seq}_{head_id_str[:8]}.json" if existing_head else base_key
        await eff_storage.put_worm_anchor(
            key=worm_key,
            data_bytes=anchor_bytes,
            content_type="application/json",
        )

        row = await conn.fetchrow(
            """
            INSERT INTO evidence_ledger_heads (
                head_id, head_seq, head_hash, kms_key_id,
                signature_b64, tsa_token_b64, worm_s3_key, signed_at
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            RETURNING *
            """,
            head_uuid,
            head_seq,
            head_hash,
            eff_signer.key_id,
            sig_b64,
            tsa_token_b64,
            worm_key,
            now,
        )
        assert row is not None
        return _head_row_to_dict(row)
