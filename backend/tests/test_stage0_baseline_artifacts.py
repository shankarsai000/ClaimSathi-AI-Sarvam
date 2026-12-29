"""
Stage 0 Baseline Artifacts & Percentile Math Tests ([S0.2][S0.6][G-02]).
"""

import py_compile
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DOCS_DIR = REPO_ROOT / "docs"
SCRIPT_PATH = REPO_ROOT / "scripts" / "measure_v1_baseline.py"

if str(SCRIPT_PATH.parent) not in sys.path:
    sys.path.insert(0, str(SCRIPT_PATH.parent))

from measure_v1_baseline import percentile_ms, summarize_timings  # noqa: E402


def test_measure_v1_baseline_script_syntax_and_math():
    """Verify baseline script compiles cleanly and percentile/summary math matches hand calculation."""
    py_compile.compile(str(SCRIPT_PATH), doraise=True)

    # Hand-computed check: [10, 20, 30, 40, 50] -> p50 = 30.0, p95 = 48.0
    vals = [40.0, 10.0, 50.0, 20.0, 30.0]
    assert percentile_ms(vals, 50) == 30.0
    assert percentile_ms(vals, 95) == 48.0
    assert percentile_ms([], 95) == 0.0
    assert percentile_ms([12.345], 95) == 12.35

    summary = summarize_timings(vals)
    assert summary["n"] == 5
    assert summary["min_ms"] == 10.0
    assert summary["max_ms"] == 50.0
    assert summary["mean_ms"] == 30.0
    assert summary["p50_ms"] == 30.0
    assert summary["p95_ms"] == 48.0


def test_v1_baseline_report_assumptions_audit_and_risk_register_complete():
    """Verify S0.2 and S0.6 Stage 0 deliverables contain all required baseline & audit artifacts."""
    baseline = (DOCS_DIR / "V1_BASELINE_REPORT.md").read_text(encoding="utf-8")
    assumptions = (DOCS_DIR / "ASSUMPTIONS_AUDIT.md").read_text(encoding="utf-8")
    risks = (DOCS_DIR / "RISK_REGISTER.md").read_text(encoding="utf-8")

    assert "v1-baseline" in baseline and "13f3db1" in baseline
    for ep in (
        "GET /api/health",
        "POST /api/auth/login",
        "POST /api/claims/",
        "POST /api/claims/extract-text",
        "POST /api/v1/evidence/verify",
        "POST /api/claims/{id}/report",
        "GET /api/claims/{id}/report/pdf",
    ):
        assert ep in baseline

    for idx in range(1, 12):
        assert f"**A{idx}**" in assumptions

    for idx in range(1, 11):
        assert f"**RSK-{idx:02d}**" in risks
