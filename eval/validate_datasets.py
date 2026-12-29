#!/usr/bin/env python3
"""ClaimSathi AI Golden Dataset, Datasheet, Checksum & PII Validator (S1.1, S1.3-S1.5).

Runs locally and in CI with zero external network or paid API calls.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Type

from pydantic import BaseModel, ValidationError

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from eval.schemas.models import (  # noqa: E402
    AttackEvalItem,
    EstimateEvalItem,
    EvidenceEvalItem,
    VoiceEvalItem,
)

DEFAULT_DATASETS_ROOT = REPO_ROOT / "eval" / "datasets"
DEFAULT_SCHEMAS_ROOT = REPO_ROOT / "eval" / "schemas"

REQUIRED_DATASHEET_SECTIONS = (
    "Dataset Version",
    "Collector & Provenance",
    "Consent & DPDP Safeguards",
    "Device & Ambient Conditions",
    "Annotation Rules",
    "Access Control Owner",
    "Paid API Safety Policy",
    "Coverage & Target Gap",
)

# Targets established in PHASE2_FIX_AND_BUILD_PLAN_README.md (S1.1, S1.3-S1.5)
SUITE_SPECS: dict[str, dict[str, Any]] = {
    "voice": {
        "model": VoiceEvalItem,
        "schema_file": "voice_manifest.schema.json",
        "target_count": 100,  # >= 50 per primary launch language
    },
    "evidence": {
        "model": EvidenceEvalItem,
        "schema_file": "evidence_manifest.schema.json",
        "target_count": 500,
    },
    "attack": {
        "model": AttackEvalItem,
        "schema_file": "attack_manifest.schema.json",
        "target_count": 200,
    },
    "estimate": {
        "model": EstimateEvalItem,
        "schema_file": "estimate_manifest.schema.json",
        "target_count": 50,
    },
}

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
PAN_RE = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")
AADHAAR_RE = re.compile(r"\b\d{4}[\s-]?\d{4}[\s-]?\d{4}\b")
INDIA_PHONE_RE = re.compile(r"(?:\+91[\s-]?|(?<!\d))[6-9]\d{9}\b")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def scan_text_for_pii(text: str) -> list[str]:
    findings: list[str] = []
    if EMAIL_RE.search(text):
        findings.append("email_address")
    if PAN_RE.search(text):
        findings.append("pan_identifier")
    if AADHAAR_RE.search(text):
        findings.append("aadhaar_12_digit")
    if INDIA_PHONE_RE.search(text):
        findings.append("indian_mobile_10_digit")
    return findings


def _check_asset(
    repo_root: Path,
    rel_path: str,
    expected_sha: str | None,
    expected_size: int | None = None,
) -> str | None:
    if rel_path.startswith("s3://"):
        return None
    target = repo_root / rel_path
    if not target.exists():
        return f"missing local asset '{rel_path}'"
    actual_sha = sha256_file(target)
    if expected_sha and actual_sha != expected_sha.lower():
        return f"SHA-256 mismatch on '{rel_path}': expected {expected_sha}, got {actual_sha}"
    if expected_size is not None and target.stat().st_size != expected_size:
        return (
            f"byte-size mismatch on '{rel_path}': expected {expected_size}, "
            f"got {target.stat().st_size}"
        )
    return None


def validate_all(
    datasets_root: Path = DEFAULT_DATASETS_ROOT,
    schemas_root: Path = DEFAULT_SCHEMAS_ROOT,
    repo_root: Path = REPO_ROOT,
) -> dict[str, Any]:
    errors: list[str] = []
    suite_reports: dict[str, dict[str, Any]] = {}

    for suite, spec in SUITE_SPECS.items():
        schema_path = schemas_root / spec["schema_file"]
        if not schema_path.exists():
            errors.append(f"[{suite}] Missing exported JSON Schema: {schema_path}")
        else:
            try:
                json.loads(schema_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                errors.append(f"[{suite}] Invalid JSON Schema {schema_path}: {exc}")

        suite_dir = datasets_root / suite
        datasheet = suite_dir / "DATASHEET.md"
        manifest = suite_dir / "manifest.jsonl"

        if not datasheet.exists():
            errors.append(f"[{suite}] Missing DATASHEET.md: {datasheet}")
        else:
            ds_text = datasheet.read_text(encoding="utf-8")
            for heading in REQUIRED_DATASHEET_SECTIONS:
                if f"## {heading}" not in ds_text:
                    errors.append(f"[{suite}] DATASHEET.md missing required section '## {heading}'")

        if not manifest.exists():
            errors.append(f"[{suite}] Missing manifest.jsonl: {manifest}")
            suite_reports[suite] = {
                "total": 0,
                "smoke": 0,
                "full": 0,
                "target": spec["target_count"],
                "gap": spec["target_count"],
            }
            continue

        model_cls: Type[BaseModel] = spec["model"]
        seen_ids: set[str] = set()
        total = 0
        smoke_count = 0
        full_count = 0
        partner_invoice_count = 0
        languages: dict[str, int] = {}

        for line_no, raw_line in enumerate(manifest.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                raw_obj = json.loads(stripped)
            except json.JSONDecodeError as exc:
                errors.append(f"[{suite}] line {line_no}: invalid JSON ({exc})")
                continue

            try:
                item = model_cls.model_validate(raw_obj)
            except ValidationError as exc:
                errors.append(f"[{suite}] line {line_no}: schema error ({exc.errors()[0]['msg']})")
                continue

            item_id = getattr(item, "id")
            if item_id in seen_ids:
                errors.append(f"[{suite}] duplicate id '{item_id}'")
                continue
            seen_ids.add(item_id)

            total += 1
            if getattr(item, "smoke"):
                smoke_count += 1
            else:
                full_count += 1

            # PII scrub check across string payloads
            pii_fields = [
                item.consent.consent_id,
                item.consent.collected_by,
            ]
            if isinstance(item, VoiceEvalItem):
                pii_fields.append(item.reference_transcript)
                languages[item.language] = languages.get(item.language, 0) + 1
                if item.audio_path:
                    err = _check_asset(repo_root, item.audio_path, item.audio_sha256)
                    if err:
                        errors.append(f"[{suite}:{item_id}] {err}")
            elif isinstance(item, EvidenceEvalItem):
                err = _check_asset(repo_root, item.image_path, item.sha256, item.size_bytes)
                if err:
                    errors.append(f"[{suite}:{item_id}] {err}")
            elif isinstance(item, AttackEvalItem):
                pii_fields.append(item.notes)
                err = _check_asset(repo_root, item.asset_path, item.sha256, item.size_bytes)
                if err:
                    errors.append(f"[{suite}:{item_id}] {err}")
            elif isinstance(item, EstimateEvalItem):
                pii_fields.append(item.invoice_ref)
                if item.is_partner_invoice:
                    partner_invoice_count += 1
                for img_p, img_sha in zip(item.image_paths, item.image_sha256s):
                    err = _check_asset(repo_root, img_p, img_sha)
                    if err:
                        errors.append(f"[{suite}:{item_id}] {err}")

            for field_val in pii_fields:
                pii_hits = scan_text_for_pii(str(field_val))
                if pii_hits:
                    errors.append(f"[{suite}:{item_id}] Unmasked PII detected ({', '.join(pii_hits)})")

        effective_target_progress = partner_invoice_count if suite == "estimate" else total
        suite_report: dict[str, Any] = {
            "total": total,
            "smoke": smoke_count,
            "full": full_count,
            "target": spec["target_count"],
            "gap": max(0, spec["target_count"] - effective_target_progress),
        }
        if suite == "estimate":
            suite_report["partner_invoices"] = partner_invoice_count
        if languages:
            suite_report["languages"] = languages
        suite_reports[suite] = suite_report

    return {
        "suites": suite_reports,
        "errors": errors,
        "passed": len(errors) == 0,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate ClaimSathi AI Stage 1 eval datasets")
    parser.add_argument("--json", action="store_true", help="Print structured JSON summary")
    parser.add_argument("--datasets-root", type=Path, default=DEFAULT_DATASETS_ROOT)
    parser.add_argument("--schemas-root", type=Path, default=DEFAULT_SCHEMAS_ROOT)
    args = parser.parse_args(argv)

    result = validate_all(
        datasets_root=args.datasets_root,
        schemas_root=args.schemas_root,
        repo_root=REPO_ROOT,
    )

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print("=== ClaimSathi AI Eval Datasets Validation Summary ===")
        for suite, info in result["suites"].items():
            extra = ""
            if "partner_invoices" in info:
                extra = f", partner_invoices={info['partner_invoices']}"
            if "languages" in info:
                extra += f", languages={info['languages']}"
            print(
                f"  - {suite:<8}: total={info['total']} (smoke={info['smoke']}, full={info['full']}{extra}) "
                f"| stage1-5 target={info['target']} | remaining_gap={info['gap']}"
            )
        if result["errors"]:
            print("\nERRORS:")
            for err in result["errors"]:
                print(f"  [FAIL] {err}")
        else:
            print("\nPASS: All eval schemas, datasheets, manifests, checksums & PII guards verified.")

    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
