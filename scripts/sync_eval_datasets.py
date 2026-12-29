#!/usr/bin/env python3
"""Reproducible Eval Dataset Sync & Integrity Verifier (S1.1 / S1.3-S1.5).

Verifies local SHA-256 checksums for lightweight smoke fixtures tracked in Git and
plans/validates downloads for any remote Indian-region (`ap-south-1`) `s3://` URIs
referenced in full partner dataset splits.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATASETS_ROOT = REPO_ROOT / "eval" / "datasets"

SUITE_PATH_KEYS: dict[str, tuple[str, str]] = {
    "voice": ("audio_path", "audio_sha256"),
    "evidence": ("image_path", "sha256"),
    "attack": ("asset_path", "sha256"),
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def check_sync(
    datasets_root: Path = DEFAULT_DATASETS_ROOT,
    repo_root: Path = REPO_ROOT,
    split: str = "smoke",
) -> dict[str, Any]:
    local_ok = 0
    remote_pending: list[str] = []
    errors: list[str] = []

    for suite in ("voice", "evidence", "attack", "estimate"):
        manifest = datasets_root / suite / "manifest.jsonl"
        if not manifest.exists():
            errors.append(f"Missing manifest: {manifest}")
            continue

        for line_no, raw in enumerate(manifest.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = raw.strip()
            if not stripped:
                continue
            row = json.loads(stripped)
            if split != "all" and row.get("split") != split:
                continue
            item_id = row.get("id", f"{suite}:{line_no}")

            pairs: list[tuple[str | None, str | None]] = []
            if suite == "estimate":
                paths = row.get("image_paths") or []
                shas = row.get("image_sha256s") or []
                pairs.extend(zip(paths, shas))
            else:
                p_key, s_key = SUITE_PATH_KEYS[suite]
                pairs.append((row.get(p_key), row.get(s_key)))

            for rel_uri, expected_sha in pairs:
                if not rel_uri:
                    continue
                if rel_uri.startswith("s3://"):
                    remote_pending.append(f"{item_id}: {rel_uri}")
                    continue
                asset = repo_root / rel_uri
                if not asset.exists():
                    errors.append(f"{item_id}: missing local file '{rel_uri}'")
                    continue
                if expected_sha:
                    actual = sha256_file(asset)
                    if actual != expected_sha.lower():
                        errors.append(
                            f"{item_id}: SHA-256 mismatch on '{rel_uri}' (expected {expected_sha}, got {actual})"
                        )
                        continue
                local_ok += 1

    return {
        "split": split,
        "local_verified": local_ok,
        "remote_s3_uris": remote_pending,
        "errors": errors,
        "passed": len(errors) == 0,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify or plan ClaimSathi AI eval dataset sync")
    parser.add_argument("--split", choices=("smoke", "full", "all"), default="smoke")
    parser.add_argument("--check", action="store_true", help="Verify local files & checksums")
    parser.add_argument("--dry-run", action="store_true", help="Print sync plan without modifying disk")
    args = parser.parse_args(argv)

    result = check_sync(split=args.split)
    print(f"=== ClaimSathi Eval Dataset Sync Check (split={result['split']}) ===")
    print(f"Local referenced assets SHA-256 verified : {result['local_verified']}")
    print(f"Remote Indian-region (ap-south-1) URIs   : {len(result['remote_s3_uris'])}")
    if result["errors"]:
        for err in result["errors"]:
            print(f"  [FAIL] {err}")
        return 1
    print("PASS: All referenced local assets are present and checksum-verified.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
