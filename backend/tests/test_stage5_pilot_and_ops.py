"""Tests for Stage 5 S5.3-S5.7: Pilot Telemetry, Retention Audit, Alerts & Pack [S5.3-S5.7]."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_generate_pilot_report_verify_gate_and_safety_rejection(tmp_path: Path):
    """generate_pilot_report.py passes on 105-claim fixture and FAILS if integrity-flagged claim is fast-tracked."""
    out_md = tmp_path / "pilot.md"
    out_json = tmp_path / "pilot.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "generate_pilot_report.py"),
            "--verify-gate",
            "--output",
            str(out_md),
            "--json-out",
            str(out_json),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    metrics = json.loads(out_json.read_text(encoding="utf-8"))
    assert metrics["total_claims"] >= 100
    assert "pre_pilot_synthetic_validation" in metrics["cohort_types"]
    assert metrics["fast_track_safety"]["agreement_rate"] >= 0.97
    assert metrics["fast_track_safety"]["integrity_flagged_fast_tracks"] == 0
    assert len(metrics["failure_review_log"]) >= 3
    md_text = out_md.read_text(encoding="utf-8")
    assert "Weekly Failure & Disagreement Review Log" in md_text

    # Negative test: mutating an integrity-flagged claim to fast_track MUST fail --verify-gate
    src_lines = (
        REPO_ROOT / "eval" / "datasets" / "pilot" / "shadow_pilot_validation_105.jsonl"
    ).read_text(encoding="utf-8").splitlines()
    bad_rows = [json.loads(l) for l in src_lines if l.strip()]
    bad_rows[0]["triage_outcome"] = "fast_track"
    bad_rows[0]["open_integrity_flag"] = True
    bad_path = tmp_path / "bad_pilot.jsonl"
    bad_path.write_text("\n".join(json.dumps(r) for r in bad_rows) + "\n", encoding="utf-8")

    bad_proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "generate_pilot_report.py"),
            "--input",
            str(bad_path),
            "--output",
            str(tmp_path / "bad.md"),
            "--verify-gate",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_proc.returncode == 1
    assert "zero_integrity_flagged_fast_tracks" in bad_proc.stderr


def test_audit_retention_purge_preserves_ledger_hashes():
    """Retention auditor flags expired/withdrawn claims for media purge while preserving legal holds & hashes."""
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "audit_retention_purge.py"),
            "--offline-fixture",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    purge_ids = {c["claim_id"] for c in report["purge_candidates"]}
    retained_ids = {c["claim_id"] for c in report["retained_claims"]}
    assert "CLM-RET-EXPIRED-01" in purge_ids
    assert "CLM-RET-WITHDRAWN-02" in purge_ids
    assert "CLM-RET-LEGALHOLD-03" in retained_ids
    assert "CLM-RET-ACTIVE-04" in retained_ids
    for c in report["purge_candidates"]:
        assert c["ledger_action"] == "PRESERVE_IMMUTABLE_SHA256_HASHES"


def test_prometheus_alerts_match_real_metrics():
    """monitoring/alerts.yml parses cleanly and references only real metrics exported in metrics.py."""
    alerts_path = REPO_ROOT / "monitoring" / "alerts.yml"
    data = yaml.safe_load(alerts_path.read_text(encoding="utf-8"))
    rules = data["groups"][0]["rules"]
    names = {r["alert"] for r in rules}
    assert {
        "ClaimSathiApiHighLatencyP95",
        "ClaimSathiEvidencePipelineSlowP95",
        "ClaimSathiDeadLetterQueueNonZero",
        "ClaimSathiProviderFailureSpike",
        "ClaimSathiIndiaOnlyEgressBlocked",
    }.issubset(names)

    metrics_src = (REPO_ROOT / "backend" / "app" / "observability" / "metrics.py").read_text(encoding="utf-8")
    exported_metrics = set(re.findall(r'"(claimsathi_[a-z0-9_]+)"', metrics_src))
    for r in rules:
        expr = r["expr"]
        referenced = {m.replace("_bucket", "") for m in re.findall(r"claimsathi_[a-z0-9_]+", expr)}
        assert referenced, f"Alert {r['alert']} references no claimsathi metrics"
        for m in referenced:
            assert m in exported_metrics, f"Alert {r['alert']} references unknown metric '{m}'"


def test_stage5_artifacts_and_wording_gate():
    """All Stage 5 S5.3-S5.7 artifacts exist, report positive margin, and pass check_wording.py."""
    required = [
        "docs/pilot/SHADOW_PILOT_PROTOCOL.md",
        "docs/pilot/SHADOW_PILOT_REPORT.md",
        "docs/security/PENTEST_TRACKER.md",
        "docs/security/DPDP_REVIEW_CHECKLIST.md",
        "docs/security/RETENTION_AND_DELETION_SCHEDULE.md",
        "docs/runbooks/RUNBOOK_BREACH_RESPONSE.md",
        "docs/runbooks/RUNBOOK_INCIDENT_AND_ONCALL.md",
        "docs/runbooks/RUNBOOK_PROVIDER_OUTAGE_AND_INDIA_ONLY.md",
        "docs/runbooks/RUNBOOK_LOCAL_LANGUAGE_SUPPORT.md",
        "docs/runbooks/GAME_DAY_01_REPORT.md",
        "docs/pricing/UNIT_ECONOMICS.md",
        "docs/templates/VENDOR_AND_CUSTOMER_DPA_TEMPLATE.md",
        "docs/templates/PILOT_ORDER_FORM.md",
        "docs/insurer_pack/README.md",
        "docs/insurer_pack/ARCHITECTURE_AND_DATA_FLOW.md",
        "docs/insurer_pack/INSURER_ADAPTER_INTEGRATION_GUIDE.md",
        "docs/insurer_pack/SECURITY_AND_RESIDENCY_SUMMARY.md",
        "docs/insurer_pack/REGULATORY_MAPPING_AND_SANDBOX_NOTE.md",
    ]
    for rel in required:
        assert (REPO_ROOT / rel).exists(), f"Missing Stage 5 artifact: {rel}"

    gd_text = (REPO_ROOT / "docs/runbooks/GAME_DAY_01_REPORT.md").read_text(encoding="utf-8")
    assert "Overall Result:** `PASS`" in gd_text
    assert "Measured RTO:" in gd_text
    assert "Measured RPO:" in gd_text

    ue_text = (REPO_ROOT / "docs/pricing/UNIT_ECONOMICS.md").read_text(encoding="utf-8")
    assert "positive gross unit margin" in ue_text.lower()

    wc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "check_wording.py")],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert wc.returncode == 0, wc.stdout
