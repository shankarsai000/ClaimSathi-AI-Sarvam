"""Evidence Ledger Integrity Verifier & CLI (`python -m app.ledger.verify`) [S3.1][G-08].

Verifies:
1. WORM-anchored signed ledger heads stored outside PostgreSQL (verifying KMS/HSM signatures).
2. Contiguous sequence numbers (`1..N`) with zero gaps or rogue insertions.
3. Canonical JSON payload SHA-256 and chained `entry_hash = SHA256(seq || prev_hash || payload_bytes)`.
4. DB head >= highest verified WORM anchor (catches DBA truncation / rollback attacks).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config import get_settings
from ..database import close_db_pool, get_db_conn, open_db_pool
from ..storage import ObjectStorageService, get_storage_service
from .hashing import (
    GENESIS_PREV_HASH,
    canonical_json_bytes,
    compute_entry_hash,
    compute_payload_sha256,
)
from .kms import get_ledger_kms_signer, verify_digest_signature
from .service import sign_and_anchor_ledger_head


def _load_public_key_pem(explicit_pem: Optional[bytes] = None) -> bytes:
    if explicit_pem:
        return explicit_pem
    settings = get_settings()
    if settings.ledger_kms_public_key_pem and settings.ledger_kms_public_key_pem.strip():
        return settings.ledger_kms_public_key_pem.replace("\\n", "\n").encode("utf-8")
    return get_ledger_kms_signer().get_public_key_pem()


def _parse_json_obj(raw: Any) -> Any:
    if isinstance(raw, str):
        return json.loads(raw)
    return raw


def _build_head_payload(doc: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "schema": doc.get("schema", "claimsathi.ledger_head.v1"),
        "head_id": doc["head_id"],
        "head_seq": int(doc["head_seq"]),
        "head_hash": str(doc["head_hash"]).strip(),
        "kms_key_id": doc["kms_key_id"],
        "algorithm": doc.get("algorithm", "Ed25519"),
        "signed_at": doc["signed_at"],
    }


async def verify_ledger(
    *,
    public_key_pem: Optional[bytes] = None,
    storage: Optional[ObjectStorageService] = None,
    require_worm_anchor: bool = False,
    anchor_prefix: str = "anchors",
) -> Dict[str, Any]:
    """Walk `evidence_ledger`, verify KMS-signed WORM anchors, and pinpoint exact `seq` on tamper."""
    eff_pub_pem = _load_public_key_pem(public_key_pem)
    eff_storage = storage or get_storage_service()
    norm_prefix = (anchor_prefix or "anchors").strip().strip("/") + "/"

    errors: List[Dict[str, Any]] = []
    verified_anchors: List[Dict[str, Any]] = []

    # 1. Fetch & cryptographically verify all external WORM S3 signed heads
    worm_keys = await eff_storage.list_worm_anchors(prefix=norm_prefix)
    worm_keys_set = set(worm_keys)

    for key in worm_keys:
        try:
            raw_bytes = await eff_storage.get_object_bytes(eff_storage.originals_bucket, key)
            doc = json.loads(raw_bytes.decode("utf-8"))
            head_payload = _build_head_payload(doc)
        except Exception as exc:
            errors.append(
                {
                    "code": "INVALID_WORM_ANCHOR_JSON",
                    "seq": None,
                    "worm_s3_key": key,
                    "message": f"Failed to parse WORM anchor '{key}': {type(exc).__name__}: {exc}",
                }
            )
            continue

        head_digest = hashlib.sha256(canonical_json_bytes(head_payload)).digest()
        if doc.get("head_digest_sha256") != head_digest.hex():
            errors.append(
                {
                    "code": "INVALID_WORM_ANCHOR_DIGEST",
                    "seq": head_payload["head_seq"],
                    "worm_s3_key": key,
                    "message": f"WORM anchor '{key}' head_digest_sha256 does not match canonical payload.",
                }
            )
            continue

        try:
            sig_bytes = base64.b64decode(str(doc.get("signature_b64") or ""))
        except Exception:
            sig_bytes = b""

        if not sig_bytes or not verify_digest_signature(
            head_digest,
            sig_bytes,
            eff_pub_pem,
            algorithm=str(head_payload.get("algorithm") or "Ed25519"),
        ):
            errors.append(
                {
                    "code": "INVALID_WORM_ANCHOR_SIGNATURE",
                    "seq": head_payload["head_seq"],
                    "worm_s3_key": key,
                    "message": f"WORM anchor '{key}' failed KMS signature verification.",
                }
            )
            continue

        verified_anchors.append({**head_payload, "worm_s3_key": key})

    if require_worm_anchor and not verified_anchors:
        errors.append(
            {
                "code": "MISSING_WORM_ANCHOR",
                "seq": None,
                "message": f"No verified WORM head anchors found under s3://{eff_storage.originals_bucket}/{norm_prefix}.",
            }
        )

    # 2. Walk every evidence_ledger row in PostgreSQL and recompute hash chain
    async with get_db_conn() as conn:
        rows = await conn.fetch("SELECT * FROM evidence_ledger ORDER BY seq ASC")
        db_heads = await conn.fetch("SELECT * FROM evidence_ledger_heads ORDER BY head_seq ASC")

    seq_to_hash: Dict[int, str] = {}
    expected_seq = 1
    expected_prev_hash = GENESIS_PREV_HASH
    db_head_seq = 0
    db_head_hash: Optional[str] = None

    for row in rows:
        seq = int(row["seq"])
        row_prev = str(row["prev_entry_hash"]).strip()
        row_entry_hash = str(row["entry_hash"]).strip()
        row_payload_sha = str(row["payload_sha256"]).strip()
        payload_obj = _parse_json_obj(row["payload_canonical_json"])
        canon_bytes = canonical_json_bytes(payload_obj)

        seq_to_hash[seq] = row_entry_hash
        db_head_seq = seq
        db_head_hash = row_entry_hash

        if seq != expected_seq:
            errors.append(
                {
                    "code": "SEQ_GAP_DETECTED" if seq > expected_seq else "SEQ_NON_CONTIGUOUS",
                    "seq": expected_seq if seq > expected_seq else seq,
                    "observed_seq": seq,
                    "message": f"Expected contiguous seq={expected_seq} but observed seq={seq}.",
                }
            )

        actual_payload_sha = compute_payload_sha256(payload_obj)
        if actual_payload_sha != row_payload_sha:
            errors.append(
                {
                    "code": "PAYLOAD_SHA256_MISMATCH",
                    "seq": seq,
                    "message": f"Row seq={seq} payload_sha256 mismatch (stored={row_payload_sha}, computed={actual_payload_sha}).",
                }
            )

        if row_prev != expected_prev_hash:
            errors.append(
                {
                    "code": "PREV_HASH_MISMATCH",
                    "seq": seq,
                    "message": f"Row seq={seq} prev_entry_hash mismatch (stored={row_prev}, expected={expected_prev_hash}).",
                }
            )

        recomputed_hash = compute_entry_hash(seq, row_prev, canon_bytes)
        if recomputed_hash != row_entry_hash:
            errors.append(
                {
                    "code": "ENTRY_HASH_MISMATCH",
                    "seq": seq,
                    "message": f"Row seq={seq} entry_hash mismatch (stored={row_entry_hash}, computed={recomputed_hash}).",
                }
            )

        expected_seq = seq + 1
        expected_prev_hash = row_entry_hash

    # 3. Cross-check verified WORM anchors against DB rows (catches truncation / rollback)
    highest_worm_seq = 0
    for anchor in verified_anchors:
        w_seq = int(anchor["head_seq"])
        w_hash = str(anchor["head_hash"]).strip()
        if w_seq > highest_worm_seq:
            highest_worm_seq = w_seq
        if db_head_seq < w_seq:
            errors.append(
                {
                    "code": "HEAD_TRUNCATED_BELOW_WORM_ANCHOR",
                    "seq": w_seq,
                    "worm_s3_key": anchor["worm_s3_key"],
                    "actual_max_seq": db_head_seq,
                    "message": (
                        f"Ledger truncated/rolled back: DB head_seq={db_head_seq} "
                        f"is below WORM-anchored head_seq={w_seq} ({anchor['worm_s3_key']})."
                    ),
                }
            )
        elif seq_to_hash.get(w_seq) != w_hash:
            errors.append(
                {
                    "code": "WORM_ANCHOR_HASH_MISMATCH",
                    "seq": w_seq,
                    "worm_s3_key": anchor["worm_s3_key"],
                    "message": (
                        f"DB hash at seq={w_seq} ({seq_to_hash.get(w_seq)}) does not match "
                        f"WORM-anchored hash ({w_hash})."
                    ),
                }
            )

    # 4. Cross-check DB head rows against WORM S3 existence
    for head in db_heads:
        h_seq = int(head["head_seq"])
        w_key = str(head["worm_s3_key"])
        if w_key.startswith(norm_prefix) and w_key not in worm_keys_set:
            errors.append(
                {
                    "code": "DB_HEAD_MISSING_WORM_OBJECT",
                    "seq": h_seq,
                    "worm_s3_key": w_key,
                    "message": f"DB head row references missing WORM anchor object '{w_key}'.",
                }
            )

    return {
        "passed": len(errors) == 0,
        "total_entries": len(rows),
        "db_head_seq": db_head_seq,
        "db_head_hash": db_head_hash,
        "worm_anchors_verified": len(verified_anchors),
        "highest_worm_seq": highest_worm_seq,
        "errors": errors,
    }


async def _amain(args: argparse.Namespace) -> int:
    await open_db_pool()
    try:
        if args.sign_head:
            await sign_and_anchor_ledger_head(anchor_prefix=args.anchor_prefix)
        pub_pem = Path(args.public_key_path).read_bytes() if args.public_key_path else None
        report = await verify_ledger(
            public_key_pem=pub_pem,
            require_worm_anchor=args.require_worm_anchor,
            anchor_prefix=args.anchor_prefix,
        )
    finally:
        await close_db_pool()

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        status = "PASS" if report["passed"] else "FAIL"
        print(
            f"[{status}] evidence_ledger verification: entries={report['total_entries']}, "
            f"db_head_seq={report['db_head_seq']}, worm_anchors_verified={report['worm_anchors_verified']}, "
            f"highest_worm_seq={report['highest_worm_seq']}"
        )
        for err in report["errors"]:
            print(f"  - {err['code']} (seq={err.get('seq')}): {err['message']}")

    return 0 if report["passed"] else 1


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="ClaimSathi AI Evidence Ledger Integrity Verifier")
    parser.add_argument("--json", action="store_true", help="Emit JSON report.")
    parser.add_argument("--public-key-path", default=None, help="Path to immutable KMS public key PEM file.")
    parser.add_argument(
        "--require-worm-anchor",
        action="store_true",
        help="Fail if zero verified WORM head anchors exist in S3.",
    )
    parser.add_argument(
        "--sign-head",
        action="store_true",
        help="Sign and anchor the current head to WORM S3 before verifying (for scheduled cron runs).",
    )
    parser.add_argument(
        "--anchor-prefix",
        default="anchors",
        help="S3 key prefix containing WORM ledger head anchors.",
    )
    args = parser.parse_args(argv)
    return asyncio.run(_amain(args))


if __name__ == "__main__":
    sys.exit(main())
