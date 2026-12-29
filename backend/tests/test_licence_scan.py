"""Tests for S0.3/S0.4/S0.7/S4.1 CI licence scanner, model registry, ADRs, and partner kit."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCS_DIR = REPO_ROOT / "docs"
SCANNER_SCRIPT = REPO_ROOT / "scripts" / "scan_licences.py"
REGISTRY_PATH = REPO_ROOT / "models" / "MODEL_AND_DATASET_REGISTRY.yaml"

if str(SCANNER_SCRIPT.parent) not in sys.path:
    sys.path.insert(0, str(SCANNER_SCRIPT.parent))

import scan_licences  # noqa: E402


def test_default_licence_scan_exits_zero() -> None:
    """Default mode succeeds (exit 0) with all commercial-clean models registered."""
    proc = subprocess.run(
        [sys.executable, str(SCANNER_SCRIPT)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "Registered models        : 5" in proc.stdout


def test_strict_commercial_mode_passes_after_s4_1_cutover() -> None:
    """Stage 4 --strict-commercial gate must exit 0 with zero AGPL/CarDD assets active."""
    proc = subprocess.run(
        [sys.executable, str(SCANNER_SCRIPT), "--strict-commercial"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Expected exit 0 under --strict-commercial:\n{proc.stdout}\n{proc.stderr}"
    assert "ultralytics" not in proc.stdout.lower()


def test_strict_commercial_mode_rejects_synthetic_agpl_and_cardd(tmp_path: Path) -> None:
    """Negative fixture: --strict-commercial must still exit 1 if AGPL or CarDD re-enters."""
    bad_reqs = tmp_path / "requirements.txt"
    bad_reqs.write_text("fastapi==0.168.3\nultralytics>=8.0.0\n", encoding="utf-8")

    bad_registry = tmp_path / "MODEL_AND_DATASET_REGISTRY.yaml"
    bad_registry.write_text(
        """
schema_version: 2
stage_policy: stage4_strict_commercial
tracked_dependency_watchlist: []
models:
  - id: bad_cardd_model
    path: models/damage_detector/cardd_damage_yolov8s.pt
    runtime: ultralytics
    runtime_licence: AGPL-3.0
    commercial_status: NON_COMMERCIAL_RETIRE_BEFORE_STAGE4
datasets:
  - id: cardd
    source: KaggleHub / CarDD
    licence: NON_COMMERCIAL_RESEARCH_ONLY
    commercial_use: PROHIBITED_RETIRE_BEFORE_STAGE4
""",
        encoding="utf-8",
    )

    report = scan_licences.run_scan(
        repo_root=REPO_ROOT,
        registry_path=bad_registry,
        requirements_path=bad_reqs,
        strict_commercial=True,
    )
    assert report["passed"] is False
    joined = "\n".join(report["violations"]).lower()
    assert "ultralytics" in joined
    assert "cardd" in joined


def test_registry_tampered_sha256_fails_scan(tmp_path: Path) -> None:
    """Tampered SHA-256 or untracked model artifacts must cause run_scan to fail."""
    bad_registry = tmp_path / "MODEL_AND_DATASET_REGISTRY.yaml"
    original = REGISTRY_PATH.read_text(encoding="utf-8")
    tampered = original.replace(
        "42904d7f87758ab625363940321b3093f3ee045bff109fbf7244f426d8bc99dd",
        "0" * 64,
    )
    assert tampered != original
    bad_registry.write_text(tampered, encoding="utf-8")

    report = scan_licences.run_scan(
        repo_root=REPO_ROOT,
        registry_path=bad_registry,
        strict_commercial=False,
    )
    assert report["passed"] is False
    assert any("SHA-256 mismatch" in v for v in report["violations"])


def test_untracked_restricted_python_dependency_fails_scan(tmp_path: Path, monkeypatch) -> None:
    """Introducing any untracked GPL/AGPL dependency in requirements must fail default scan."""
    bad_reqs = tmp_path / "requirements.txt"
    bad_reqs.write_text("fastapi==0.115.0\nsome-gpl-lib==1.0.0\n", encoding="utf-8")
    monkeypatch.setattr(
        scan_licences,
        "KNOWN_PYTHON_LICENCES",
        {**scan_licences.KNOWN_PYTHON_LICENCES, "some-gpl-lib": "GPL-3.0"},
    )
    report = scan_licences.run_scan(
        repo_root=REPO_ROOT,
        registry_path=REGISTRY_PATH,
        requirements_path=bad_reqs,
        strict_commercial=False,
    )
    assert report["passed"] is False
    assert any("some-gpl-lib" in v and "untracked restricted" in v for v in report["violations"])
    assert scan_licences.is_restricted_licence("GPL-3.0") is True
    assert scan_licences.is_restricted_licence("AGPL-3.0-only") is True
    assert scan_licences.is_restricted_licence("LGPL-2.1") is False
    assert scan_licences.is_restricted_licence("Apache-2.0") is False


def test_adr_001_002_and_partner_kit_exist_and_cover_required_decisions() -> None:
    """ADR-001, ADR-002, PARTNER_OUTREACH_KIT, and consent MOU template exist with required sections."""
    adr1 = (DOCS_DIR / "adr" / "ADR-001-vision-licences.md").read_text(encoding="utf-8")
    adr2 = (DOCS_DIR / "adr" / "ADR-002-data-residency.md").read_text(encoding="utf-8")
    outreach = (DOCS_DIR / "PARTNER_OUTREACH_KIT.md").read_text(encoding="utf-8")
    mou = (DOCS_DIR / "templates" / "partner_data_consent_mou.md").read_text(encoding="utf-8")

    assert "Option B" in adr1
    assert "D-FINE" in adr1
    assert "AGPL-3.0" in adr1
    assert "CarDD" in adr1

    assert "ap-south-1" in adr2
    assert "ap-south-2" in adr2
    assert "india_only" in adr2
    assert "50,000 claims" in adr2

    assert "0 / 2" in outreach
    assert "G0-6" in outreach
    assert "DRAFT" in mou
    assert "DPDP Act, 2023 and the DPDP Rules, 2025" in mou
