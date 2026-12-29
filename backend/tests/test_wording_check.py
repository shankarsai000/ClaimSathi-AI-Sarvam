"""
Tests for ClaimSathi AI Wording & Terminology Gate ([S0.1][S0.5][G-05]).
"""

import subprocess
import sys
from pathlib import Path

from app.dossier_engine import DOSSIER_I18N

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "check_wording.py"
DOCS_DIR = REPO_ROOT / "docs"

if str(SCRIPT_PATH.parent) not in sys.path:
    sys.path.insert(0, str(SCRIPT_PATH.parent))

from check_wording import scan_directory  # noqa: E402


def test_live_repository_passes_wording_gate():
    """Entire repository must have zero banned-phrase or local-path violations."""
    files_scanned, violations = scan_directory(REPO_ROOT)
    assert files_scanned >= 30
    assert violations == [], f"Wording violations detected: {violations}"

    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--root", str(REPO_ROOT)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_wording_gate_flags_all_banned_phrases_and_allows_approved_terms(tmp_path: Path):
    """Negative + positive test proving check_wording.py catches every disallowed pattern."""
    bad_file = tmp_path / "bad_copy.md"
    bad_file.write_text(
        "\n".join([
            "We are DPDP Act 2025 protected.",
            "Built for every motor TPA workflow.",
            "Supports 10+ Indian languages natively.",
            "Sign via binding Digital Signature in browser.",
            "Certified IRDAI compliant product.",
            "Inspect d:\\ClaimSathi AI\\secret.txt now.",
        ]),
        encoding="utf-8",
    )

    _, violations = scan_directory(tmp_path)
    rules_hit = {v["rule"] for v in violations}
    assert rules_hit == {
        "DPDP_ACT_2025",
        "BANNED_TPA",
        "BANNED_10_PLUS_LANG",
        "BANNED_DIGITAL_SIGNATURE_PROSE",
        "BANNED_UNQUALIFIED_COMPLIANT",
        "BANNED_LOCAL_FILE_PATH",
    }

    good_dir = tmp_path / "clean_case"
    good_dir.mkdir()
    (good_dir / "good_copy.md").write_text(
        "\n".join([
            "Designed for the DPDP Act, 2023 and the DPDP Rules, 2025.",
            "Outputs a surveyor and workshop package for the licensed insurer.",
            "STT supports 9 Indian languages + EN; HTML dossier supports 5 languages.",
            "Customer provides e-consent (OTP-verified) pending ADR-003.",
            "See [claims routes](../backend/app/routes/claims.py).",
        ]),
        encoding="utf-8",
    )
    _, clean_violations = scan_directory(good_dir)
    assert clean_violations == []


def test_claims_register_and_scope_note_links_and_contents():
    """Verify S0.1 & S0.5 docs exist, are linked from README/Pitch, and state exact capabilities."""
    scope_note = (DOCS_DIR / "SCOPE_NOTE.md").read_text(encoding="utf-8")
    claims_reg = (DOCS_DIR / "CLAIMS_REGISTER.md").read_text(encoding="utf-8")
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    pitch = (REPO_ROOT / "SOLUTION_PITCH.md").read_text(encoding="utf-8")

    assert "Private Two-Wheelers (2W)" in scope_note
    assert "Private Four-Wheelers (4W)" in scope_note
    assert "Third-Party Bodily Injury" in scope_note
    assert "SCOPE_NOTE.md" in readme
    assert "SCOPE_NOTE.md" in pitch
    assert "CLAIMS_REGISTER.md" in readme
    assert "CLAIMS_REGISTER.md" in pitch
    assert "CLM-01" in claims_reg and "CLM-12" in claims_reg
    assert set(DOSSIER_I18N.keys()) == {"en", "kn", "te", "hi", "ta"}
