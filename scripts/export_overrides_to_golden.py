#!/usr/bin/env python3
"""Export anonymized reviewer override feedback rows to eval/datasets/overrides_staging/ [S4.7]."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from uuid import uuid4

import asyncpg

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STAGING_DIR = REPO_ROOT / "eval" / "datasets" / "overrides_staging"


def export_override_records_to_jsonl(
    records: List[Dict[str, Any]],
    output_dir: Path = DEFAULT_STAGING_DIR,
) -> Optional[Path]:
    """Write anonymized override feedback records to a timestamped JSONL staging file."""
    if not records:
        return None
    output_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_path = output_dir / f"overrides_export_{ts}_{uuid4().hex[:6]}.jsonl"
    with out_path.open("w", encoding="utf-8") as fh:
        for rec in records:
            # Strip any accidental direct contact/PII keys before staging
            clean = {
                k: (
                    re.sub(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", "[EMAIL_REDACTED]", v)
                    if isinstance(v, str)
                    else v
                )
                for k, v in rec.items()
                if k.lower() not in ("email", "phone", "mobile", "name", "customer_name", "policy_number", "registration")
            }
            fh.write(json.dumps(clean, ensure_ascii=False, sort_keys=True) + "\n")
    return out_path


async def _run_db_export(database_url: str, output_dir: Path, mark_exported: bool) -> int:
    conn = await asyncpg.connect(database_url)
    try:
        rows = await conn.fetch(
            """
            SELECT id, ai_original_outcome, human_decision, override_kind,
                   reason_code, reviewer_note_anonymized, triage_table_version,
                   composite_risk_score, payload_anonymized_json, created_at
            FROM override_dataset_feedback
            WHERE exported_to_golden = FALSE
            ORDER BY created_at ASC
            """
        )
        records: List[Dict[str, Any]] = []
        ids: List[str] = []
        for r in rows:
            ids.append(str(r["id"]))
            payload = r["payload_anonymized_json"]
            if isinstance(payload, str):
                payload = json.loads(payload)
            records.append(
                {
                    "id": str(r["id"]),
                    "ai_original_outcome": str(r["ai_original_outcome"]),
                    "human_decision": str(r["human_decision"]),
                    "override_kind": str(r["override_kind"]),
                    "reason_code": str(r["reason_code"]),
                    "reviewer_note_anonymized": str(r["reviewer_note_anonymized"]),
                    "triage_table_version": str(r["triage_table_version"]),
                    "composite_risk_score": float(r["composite_risk_score"]),
                    "signals": payload,
                    "created_at": r["created_at"].isoformat(),
                }
            )
        out_path = export_override_records_to_jsonl(records, output_dir=output_dir)
        if out_path and mark_exported and ids:
            await conn.execute(
                "UPDATE override_dataset_feedback SET exported_to_golden = TRUE, exported_at = NOW() WHERE id = ANY($1::text[])",
                ids,
            )
        print(f"Exported {len(records)} override record(s) -> {out_path}")
        return 0
    finally:
        await conn.close()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Export anonymized reviewer overrides to golden staging JSONL.")
    parser.add_argument("--database-url", default=os.getenv("DATABASE_URL") or os.getenv("TEST_DATABASE_URL"))
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--dry-run", action="store_true", help="Do not mark rows exported_to_golden=true")
    args = parser.parse_args(argv)
    if not args.database_url:
        print("ERROR: --database-url or DATABASE_URL environment variable is required.", file=sys.stderr)
        return 1
    return asyncio.run(_run_db_export(args.database_url, args.output_dir, not args.dry_run))


if __name__ == "__main__":
    sys.exit(main())
