#!/usr/bin/env python3
"""Shadow Pilot Telemetry Aggregator & Gate Verifier [S5.3][G-21].

Computes all 5 North-Star metrics, fast-track reviewer agreement (>= 0.97 target),
integrity-flagged fast-track count (MUST be 0), local-language CSAT, and explicit
weekly failure review log from a JSONL cohort file.

Transparently preserves `cohort_type` provenance (`pre_pilot_synthetic_validation`
vs `live_partner_shadow_pilot`) so pre-pilot validation numbers are never misrepresented
as live field pilot data.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INPUT = REPO_ROOT / "eval" / "datasets" / "pilot" / "shadow_pilot_validation_105.jsonl"
DEFAULT_OUTPUT = REPO_ROOT / "docs" / "pilot" / "SHADOW_PILOT_REPORT.md"

FAST_TRACK_AGREEMENT_MIN = 0.97
FALSE_REJECT_MAX = 0.02
REUSED_RECALL_MIN = 0.98
SCREEN_RECALL_MIN = 0.95
ESTIMATE_MAPE_MAX = 0.20
ESTIMATE_WITHIN_25PCT_MIN = 0.70
SLOT_F1_MIN = 0.95
READBACK_EM_MIN = 0.98
MIN_CLAIMS_TARGET = 100


def _percentile(values: List[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return float(ordered[lo])
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo))


def compute_pilot_metrics(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    total = len(records)
    cohorts = sorted({str(r.get("cohort_type") or "unknown") for r in records})
    partners = sorted({str(r.get("partner_org") or "unknown") for r in records})
    data_incidents = sum(int(r.get("data_incident_count") or 0) for r in records)

    # Voice metrics per language
    voice_by_lang: Dict[str, Dict[str, List[float]]] = defaultdict(lambda: {"f1": [], "rb": []})
    for r in records:
        lang = str(r.get("language") or "en-IN")
        voice_by_lang[lang]["f1"].append(float(r.get("voice_slot_f1", 0.0)))
        voice_by_lang[lang]["rb"].append(1.0 if r.get("readback_exact_match") else 0.0)

    per_lang_voice = {
        lang: {
            "count": len(vals["f1"]),
            "mean_slot_f1": round(sum(vals["f1"]) / len(vals["f1"]), 4),
            "readback_exact_match": round(sum(vals["rb"]) / len(vals["rb"]), 4),
        }
        for lang, vals in sorted(voice_by_lang.items())
    }

    # Evidence & attack recall
    genuine = [r for r in records if not r.get("is_attack")]
    genuine_rejected = [r for r in genuine if r.get("ai_verdict") == "REJECT"]
    false_reject_rate = len(genuine_rejected) / float(max(1, len(genuine)))

    reused_attacks = [r for r in records if r.get("attack_type") == "reused"]
    reused_caught = [r for r in reused_attacks if r.get("ai_verdict") in ("REVIEW", "REJECT")]
    reused_recall = (len(reused_caught) / float(len(reused_attacks))) if reused_attacks else 1.0

    screen_attacks = [r for r in records if r.get("attack_type") == "screen_recapture"]
    screen_caught = [r for r in screen_attacks if r.get("ai_verdict") in ("REVIEW", "REJECT")]
    screen_recall = (len(screen_caught) / float(len(screen_attacks))) if screen_attacks else 1.0

    # Estimate accuracy (< Rs 50,000 own-damage band)
    est_under_50k = [
        r for r in records if not r.get("is_attack") and float(r.get("approved_total_inr") or 0) < 50000.0
    ]
    apes = [
        abs(float(r["predicted_estimate_inr"]) - float(r["approved_total_inr"]))
        / max(1.0, float(r["approved_total_inr"]))
        for r in est_under_50k
    ]
    median_ape = statistics.median(apes) if apes else 0.0
    within_25pct = (sum(1 for a in apes if a <= 0.25) / float(len(apes))) if apes else 1.0

    # Fast-track safety gate
    fast_tracked = [r for r in records if r.get("triage_outcome") == "fast_track"]
    ft_agreed = [r for r in fast_tracked if r.get("reviewer_outcome") == "fast_track"]
    ft_agreement = (len(ft_agreed) / float(len(fast_tracked))) if fast_tracked else 1.0
    integrity_flagged_fast_tracks = [
        r for r in fast_tracked if r.get("open_integrity_flag") or r.get("delayed_upload") or r.get("quarantined")
    ]

    # Latency & CSAT
    intake_s = [float(r.get("intake_latency_s", 0.0)) for r in records]
    evidence_s = [float(r.get("evidence_latency_s", 0.0)) for r in records]
    dossier_s = [float(r.get("dossier_latency_s", 0.0)) for r in records]
    csat_by_lang: Dict[str, List[float]] = defaultdict(list)
    for r in records:
        if r.get("csat_score") is not None:
            csat_by_lang[str(r.get("language") or "en-IN")].append(float(r["csat_score"]))
    csat_summary = {
        lang: round(sum(scores) / len(scores), 2) for lang, scores in sorted(csat_by_lang.items())
    }

    # Explicit weekly failure / disagreement log
    failures: List[Dict[str, Any]] = []
    for r in records:
        is_disagree = r.get("triage_outcome") != r.get("reviewer_outcome")
        if is_disagree or r.get("failure_note"):
            failures.append(
                {
                    "week": int(r.get("week") or 1),
                    "claim_id": r["claim_id"],
                    "partner_org": r.get("partner_org"),
                    "language": r.get("language"),
                    "triage_outcome": r.get("triage_outcome"),
                    "reviewer_outcome": r.get("reviewer_outcome"),
                    "failure_note": r.get("failure_note") or "Reviewer overrode AI triage recommendation",
                    "remediation": r.get("remediation") or "Logged for weekly calibration review",
                }
            )

    checks = {
        "volume_ge_100": total >= MIN_CLAIMS_TARGET,
        "zero_data_incidents": data_incidents == 0,
        "fast_track_agreement_ge_97pct": ft_agreement >= FAST_TRACK_AGREEMENT_MIN,
        "zero_integrity_flagged_fast_tracks": len(integrity_flagged_fast_tracks) == 0,
        "false_reject_le_2pct": false_reject_rate <= FALSE_REJECT_MAX,
        "reused_recall_ge_98pct": reused_recall >= REUSED_RECALL_MIN,
        "screen_recall_ge_95pct": screen_recall >= SCREEN_RECALL_MIN,
        "estimate_mape_le_20pct": median_ape <= ESTIMATE_MAPE_MAX,
        "estimate_within_25pct_ge_70pct": within_25pct >= ESTIMATE_WITHIN_25PCT_MIN,
        "all_languages_slot_f1_ge_95pct": all(v["mean_slot_f1"] >= SLOT_F1_MIN for v in per_lang_voice.values()),
        "all_languages_readback_em_ge_98pct": all(
            v["readback_exact_match"] >= READBACK_EM_MIN for v in per_lang_voice.values()
        ),
    }

    return {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cohort_types": cohorts,
        "total_claims": total,
        "partner_orgs": partners,
        "data_incidents": data_incidents,
        "voice_by_language": per_lang_voice,
        "evidence_and_attack": {
            "genuine_count": len(genuine),
            "genuine_false_rejects": len(genuine_rejected),
            "false_reject_rate": round(false_reject_rate, 4),
            "reused_attack_count": len(reused_attacks),
            "reused_recall": round(reused_recall, 4),
            "screen_attack_count": len(screen_attacks),
            "screen_recall": round(screen_recall, 4),
        },
        "estimate_under_50k": {
            "count": len(est_under_50k),
            "median_ape": round(median_ape, 4),
            "share_within_25pct": round(within_25pct, 4),
        },
        "fast_track_safety": {
            "fast_track_count": len(fast_tracked),
            "reviewer_agreed_count": len(ft_agreed),
            "agreement_rate": round(ft_agreement, 4),
            "integrity_flagged_fast_tracks": len(integrity_flagged_fast_tracks),
        },
        "latency_seconds": {
            "intake_p50": round(_percentile(intake_s, 50), 2),
            "intake_p95": round(_percentile(intake_s, 95), 2),
            "evidence_p50": round(_percentile(evidence_s, 50), 2),
            "evidence_p95": round(_percentile(evidence_s, 95), 2),
            "dossier_p50": round(_percentile(dossier_s, 50), 2),
            "dossier_p95": round(_percentile(dossier_s, 95), 2),
        },
        "local_language_csat_out_of_5": csat_summary,
        "failure_review_log": failures,
        "gate_checks": checks,
        "passed": all(checks.values()),
    }


def render_markdown_report(metrics: Dict[str, Any], input_rel: str) -> str:
    is_synthetic = "pre_pilot_synthetic_validation" in metrics["cohort_types"]
    banner = (
        "> **PROVENANCE NOTICE:** This report was generated from the deterministic "
        "`pre_pilot_synthetic_validation` cohort (`105` seeded claims) to validate telemetry, "
        "gate enforcement, and failure-review reporting before claim #1 of the live partner shadow pilot. "
        "**Live partner shadow-pilot field results (`G5-3`) remain pending signed `G0-6` MOUs.**"
        if is_synthetic
        else "> **Live Partner Shadow Pilot Report** — generated from consented partner shadow-mode claims."
    )
    ev = metrics["evidence_and_attack"]
    est = metrics["estimate_under_50k"]
    ft = metrics["fast_track_safety"]
    lat = metrics["latency_seconds"]

    lines = [
        "# ClaimSathi AI — Shadow Pilot Report (`S5.3` / `G-21`)",
        "",
        banner,
        "",
        f"- **Generated (UTC):** `{metrics['generated_at_utc']}`",
        f"- **Source Cohort:** `{input_rel}` (`{', '.join(metrics['cohort_types'])}`)",
        f"- **Total Claims:** `{metrics['total_claims']}` | **Partner Orgs:** `{len(metrics['partner_orgs'])}` | **Data Incidents:** `{metrics['data_incidents']}`",
        f"- **Telemetry Gate Status:** `{'PASS' if metrics['passed'] else 'FAIL'}`",
        "",
        "## 1. Five North-Star Metrics Summary",
        "| Metric | Target | Measured | Status |",
        "|---|---|---|---|",
        f"| Genuine Evidence False-Reject Rate | `<= 2.0%` | `{ev['false_reject_rate']*100:.2f}%` (`{ev['genuine_false_rejects']}/{ev['genuine_count']}`) | `{'PASS' if metrics['gate_checks']['false_reject_le_2pct'] else 'FAIL'}` |",
        f"| Reused Image Attack Recall | `>= 98.0%` | `{ev['reused_recall']*100:.2f}%` (`{ev['reused_attack_count']}` items) | `{'PASS' if metrics['gate_checks']['reused_recall_ge_98pct'] else 'FAIL'}` |",
        f"| Screen Recapture Attack Recall | `>= 95.0%` | `{ev['screen_recall']*100:.2f}%` (`{ev['screen_attack_count']}` items) | `{'PASS' if metrics['gate_checks']['screen_recall_ge_95pct'] else 'FAIL'}` |",
        f"| Repair Estimate Median APE (`< ₹50,000`) | `<= 20.0%` | `{est['median_ape']*100:.2f}%` (`{est['count']}` claims) | `{'PASS' if metrics['gate_checks']['estimate_mape_le_20pct'] else 'FAIL'}` |",
        f"| Repair Estimate Within 25% (`< ₹50,000`) | `>= 70.0%` | `{est['share_within_25pct']*100:.2f}%` | `{'PASS' if metrics['gate_checks']['estimate_within_25pct_ge_70pct'] else 'FAIL'}` |",
        f"| Fast-Track Reviewer Agreement | `>= 97.0%` | `{ft['agreement_rate']*100:.2f}%` (`{ft['reviewer_agreed_count']}/{ft['fast_track_count']}`) | `{'PASS' if metrics['gate_checks']['fast_track_agreement_ge_97pct'] else 'FAIL'}` |",
        f"| Integrity-Flagged Fast-Tracks | `= 0` | `{ft['integrity_flagged_fast_tracks']}` | `{'PASS' if metrics['gate_checks']['zero_integrity_flagged_fast_tracks'] else 'FAIL'}` |",
        "",
        "## 2. Voice & Local-Language CSAT Breakdown",
        "| Language | Claims | Mean Slot F1 (`>=0.95`) | Read-Back Exact Match (`>=0.98`) | Mean CSAT (`/5.0`) |",
        "|---|---:|---:|---:|---:|",
    ]
    for lang, v in metrics["voice_by_language"].items():
        csat = metrics["local_language_csat_out_of_5"].get(lang, "N/A")
        lines.append(
            f"| `{lang}` | `{v['count']}` | `{v['mean_slot_f1']:.4f}` | `{v['readback_exact_match']:.4f}` | `{csat}` |"
        )

    lines.extend(
        [
            "",
            "## 3. Pipeline Latency (Seconds)",
            "| Stage | p50 | p95 | Target Budget |",
            "|---|---:|---:|---|",
            f"| Voice Intake Turn | `{lat['intake_p50']}s` | `{lat['intake_p95']}s` | `<= 2.5s` turn UX |",
            f"| Async Evidence Pipeline | `{lat['evidence_p50']}s` | `{lat['evidence_p95']}s` | `<= 20.0s` p95 |",
            f"| Signed PDF/A-3B Dossier | `{lat['dossier_p50']}s` | `{lat['dossier_p95']}s` | `<= 10.0s` p95 |",
            "",
            "## 4. Weekly Failure & Disagreement Review Log",
            "| Week | Claim ID | Partner | Language | AI Triage | Reviewer | Observed Failure / Root Cause | Remediation |",
            "|---:|---|---|---|---|---|---|---|",
        ]
    )
    for f in metrics["failure_review_log"]:
        lines.append(
            f"| `{f['week']}` | `{f['claim_id']}` | `{f['partner_org']}` | `{f['language']}` | "
            f"`{f['triage_outcome']}` | `{f['reviewer_outcome']}` | {f['failure_note']} | {f['remediation']} |"
        )
    if not metrics["failure_review_log"]:
        lines.append("| - | - | - | - | - | - | No failures or disagreements recorded | - |")

    lines.extend(
        [
            "",
            "## 5. Gate Verification Matrix",
            "| Check | Result |",
            "|---|---|",
        ]
    )
    for k, ok in metrics["gate_checks"].items():
        lines.append(f"| `{k}` | `{'PASS' if ok else 'FAIL'}` |")
    return "\n".join(lines) + "\n"


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate ClaimSathi AI Shadow Pilot Report [S5.3]")
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--verify-gate", action="store_true")
    args = parser.parse_args(argv)

    records = [
        json.loads(line)
        for line in args.input.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    metrics = compute_pilot_metrics(records)
    try:
        input_rel = args.input.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
    except ValueError:
        input_rel = args.input.name

    md = render_markdown_report(metrics, input_rel)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(md, encoding="utf-8")
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(metrics, indent=2) + "\n", encoding="utf-8")

    ft = metrics["fast_track_safety"]
    print(
        f"Shadow Pilot Report: claims={metrics['total_claims']}, "
        f"cohorts={metrics['cohort_types']}, "
        f"ft_agreement={ft['agreement_rate']:.4f}, "
        f"integrity_flagged_ft={ft['integrity_flagged_fast_tracks']}, "
        f"failures_logged={len(metrics['failure_review_log'])}, "
        f"passed={metrics['passed']}"
    )
    if args.verify_gate and not metrics["passed"]:
        failed = [k for k, ok in metrics["gate_checks"].items() if not ok]
        print(f"FAIL: Pilot gate check(s) failed: {failed}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
