#!/usr/bin/env python3
"""
ClaimSathi AI — CI Wording & Terminology Gate ([S0.1][G-05]).

Fails the build (exit 1) when banned regulatory overclaims, wrong insurance
domain terms, blanket language overclaims, or local developer filesystem paths
reappear in tracked code, UI screens, or documentation.

Zero third-party dependencies (stdlib only).
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
from typing import Dict, List, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent

SKIP_DIRS = frozenset({
    ".git",
    "venv",
    "node_modules",
    "dist",
    "storage",
    "__pycache__",
    ".pytest_cache",
    "phase2_tracker",
    "claimsathi_bike_test_samples",
    "claimsathi_local_test_samples",
    "test_evidence_samples",
})

# Files that intentionally document disallowed terms for comparison or governance rules
SKIP_REL_PATHS = frozenset({
    "AGENTS.md",
    "PHASE2_FIX_AND_BUILD_PLAN_README.md",
    "docs/CLAIMS_REGISTER.md",
    "scripts/check_wording.py",
    "backend/tests/test_wording_check.py",
    "frontend/package-lock.json",
    "backend/.env",
    "backend/.env.example",
})

SCAN_EXTENSIONS = frozenset({
    ".py",
    ".ts",
    ".tsx",
    ".md",
    ".sql",
    ".yml",
    ".yaml",
    ".html",
})

BANNED_RULES: List[Tuple[str, re.Pattern[str], str]] = [
    (
        "DPDP_ACT_2025",
        re.compile(r"\bDPDP\s+(?:Act\s+)?2025\b|\bDPDP-2025\b", re.IGNORECASE),
        "Use 'DPDP Act, 2023 and the DPDP Rules, 2025' instead of 'DPDP Act 2025' / 'DPDP 2025'.",
    ),
    (
        "BANNED_TPA",
        re.compile(r"\bTPAs?\b|Third[- ]Party\s+Administrator", re.IGNORECASE),
        "Use 'surveyor and workshop package' or 'licensed insurer and surveyor/adjuster' instead of 'TPA'.",
    ),
    (
        "BANNED_10_PLUS_LANG",
        re.compile(r"10\+\s*(?:Indian\s+)?lang", re.IGNORECASE),
        "List languages strictly per capability as measured (STT vs TTS vs Dossier I18N).",
    ),
    (
        "BANNED_DIGITAL_SIGNATURE_PROSE",
        re.compile(r"\bdigital\s+signature\b", re.IGNORECASE),
        "Use 'e-consent confirmation' or 'e-consent (OTP-verified)' until formal e-signature ADR-003 is integrated.",
    ),
    (
        "BANNED_UNQUALIFIED_COMPLIANT",
        re.compile(r"\b(?:DPDP|IRDAI|BSA|legally|100%)\s+(?:Act\s+)?compliant\b", re.IGNORECASE),
        "Use 'designed for' / 'aligned with' until external legal counsel signs off.",
    ),
    (
        "BANNED_LOCAL_FILE_PATH",
        re.compile(r"file:///[a-zA-Z]:/|[dDcC]:\\ClaimSathi|[dDcC]:/ClaimSathi|[cCdD]:\\Users\\|[cCdD]:/Users/|/Users/[A-Za-z0-9._-]+/"),
        "Use repository-relative paths instead of local machine filesystem paths.",
    ),
]


def scan_directory(root_dir: Path) -> Tuple[int, List[Dict[str, str]]]:
    """Scan all eligible files under `root_dir` and return `(files_scanned, violations)`."""
    root = root_dir.resolve()
    files_scanned = 0
    violations: List[Dict[str, str]] = []

    for dirpath, dirnames, filenames in os.walk(root, topdown=True):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        cur_dir = Path(dirpath)
        for fname in sorted(filenames):
            path = cur_dir / fname
            if path.suffix.lower() not in SCAN_EXTENSIONS:
                continue
            rel = path.relative_to(root).as_posix()
            if rel in SKIP_REL_PATHS:
                continue

            files_scanned += 1
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue

            for lineno, line in enumerate(text.splitlines(), 1):
                for rule_id, regex, hint in BANNED_RULES:
                    if regex.search(line):
                        violations.append({
                            "file": rel,
                            "line": str(lineno),
                            "rule": rule_id,
                            "snippet": line.strip()[:140],
                            "hint": hint,
                        })

    return files_scanned, violations


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ClaimSathi AI CI Wording Checker ([S0.1][G-05])")
    parser.add_argument("--root", default=str(REPO_ROOT), help="Directory root to scan")
    args = parser.parse_args(argv)

    root = Path(args.root)
    files_scanned, violations = scan_directory(root)
    if violations:
        print(f"FAIL: Found {len(violations)} banned-wording violation(s) across {files_scanned} files:")
        for v in violations:
            print(f"  {v['file']}:{v['line']} [{v['rule']}] {v['snippet']}")
            print(f"    -> {v['hint']}")
        return 1

    print(f"PASS: Wording check passed (0 violations across {files_scanned} files).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
