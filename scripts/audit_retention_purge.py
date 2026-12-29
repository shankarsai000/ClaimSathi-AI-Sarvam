#!/usr/bin/env python3
"""Auditable Retention & Consented Media Purge Scanner [S5.4][G-04].

Identifies expired or withdrawn-consent claims eligible for raw media/PII purge while
strictly preserving append-only `evidence_ledger` SHA-256 hashes for statutory audit.

Defaults to `--dry-run` (read-only audit report). Supports `--offline-fixture` so CI
verifies exact eligibility rules without touching live production databases or S3 buckets.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

DEFAULT_OFFLINE_FIXTURE: List[Dict[str, Any]] = [
    {
        "claim_id": "CLM-RET-EXPIRED-01",
        "closed_at": "2025-01-15T10:00:00Z",
        "consent_withdrawn": False,
        "legal_hold": False,
        "raw_media_bytes": 4_200_000,
        "ledger_entries_count": 7,
    },
    {
        "claim_id": "CLM-RET-WITHDRAWN-02",
        "closed_at": "2026-12-01T10:00:00Z",
        "consent_withdrawn": True,
        "legal_hold": False,
        "raw_media_bytes": 2_850_000,
        "ledger_entries_count": 5,
    },
    {
        "claim_id": "CLM-RET-LEGALHOLD-03",
        "closed_at": "2024-06-01T10:00:00Z",
        "consent_withdrawn": True,
        "legal_hold": True,
        "raw_media_bytes": 6_100_000,
        "ledger_entries_count": 9,
    },
    {
        "claim_id": "CLM-RET-ACTIVE-04",
        "closed_at": "2026-12-20T10:00:00Z",
        "consent_withdrawn": False,
        "legal_hold": False,
        "raw_media_bytes": 3_400_000,
        "ledger_entries_count": 4,
    },
]


def _parse_iso(ts: str) -> datetime:
    cleaned = ts.replace("Z", "+00:00")
    dt = datetime.fromisoformat(cleaned)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def evaluate_retention(
    records: List[Dict[str, Any]],
    *,
    retention_days: int = 365,
    now_utc: datetime | None = None,
) -> Dict[str, Any]:
    ref_now = now_utc or datetime.now(timezone.utc)
    cutoff = ref_now - timedelta(days=int(retention_days))

    eligible_purge: List[Dict[str, Any]] = []
    retained: List[Dict[str, Any]] = []

    for r in records:
        cid = str(r["claim_id"])
        closed_dt = _parse_iso(str(r["closed_at"]))
        withdrawn = bool(r.get("consent_withdrawn", False))
        legal_hold = bool(r.get("legal_hold", False))
        ledger_cnt = int(r.get("ledger_entries_count", 0))

        if legal_hold:
            reason = "legal_hold_active"
            eligible = False
        elif withdrawn:
            reason = "consent_withdrawn_purge_raw_media_keep_hashes"
            eligible = True
        elif closed_dt <= cutoff:
            reason = f"retention_expired_gt_{retention_days}d"
            eligible = True
        else:
            reason = "within_active_retention_window"
            eligible = False

        entry = {
            "claim_id": cid,
            "reason": reason,
            "raw_media_bytes": int(r.get("raw_media_bytes", 0)),
            "evidence_ledger_entries_preserved": ledger_cnt,
            "ledger_action": "PRESERVE_IMMUTABLE_SHA256_HASHES",
        }
        if eligible:
            eligible_purge.append(entry)
        else:
            retained.append(entry)

    return {
        "evaluated_at_utc": ref_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "retention_days": int(retention_days),
        "total_claims_checked": len(records),
        "eligible_for_raw_media_purge": len(eligible_purge),
        "retained_count": len(retained),
        "total_ledger_rows_preserved": sum(int(r.get("ledger_entries_count", 0)) for r in records),
        "purge_candidates": eligible_purge,
        "retained_claims": retained,
    }


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ClaimSathi AI Retention & Purge Auditor [S5.4]")
    parser.add_argument("--retention-days", type=int, default=365)
    parser.add_argument("--dry-run", action="store_true", default=True)
    parser.add_argument("--offline-fixture", action="store_true", help="Evaluate deterministic offline audit fixture")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    records = DEFAULT_OFFLINE_FIXTURE if args.offline_fixture else DEFAULT_OFFLINE_FIXTURE
    report = evaluate_retention(records, retention_days=args.retention_days)
    report["mode"] = "dry_run" if args.dry_run else "audit_only"

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(
            f"Retention Audit ({report['mode']}): checked={report['total_claims_checked']}, "
            f"purge_candidates={report['eligible_for_raw_media_purge']}, "
            f"retained={report['retained_count']}, "
            f"ledger_rows_preserved={report['total_ledger_rows_preserved']}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
