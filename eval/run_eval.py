#!/usr/bin/env python3
"""CLI Entrypoint for ClaimSathi AI Automated Evaluation Harness (S1.2, S1.6, S1.7)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from eval.harness.runner import (  # noqa: E402
    DEFAULT_DATASETS_ROOT,
    DEFAULT_PRICING_PATH,
    DEFAULT_THRESHOLDS_PATH,
    run_evaluation,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run ClaimSathi AI Stage 1 Evaluation Harness")
    parser.add_argument("--mode", choices=("smoke", "full"), default="smoke")
    parser.add_argument(
        "--enforce-gates",
        action="store_true",
        help="Return exit code 1 if any active threshold gate in eval/thresholds.yaml fails",
    )
    parser.add_argument(
        "--include-sarvam",
        action="store_true",
        help="Run bounded benign Sarvam 105B API comparison (strictly non-adversarial items only)",
    )
    parser.add_argument("--max-sarvam-calls", type=int, default=5)
    parser.add_argument(
        "--slices",
        action="store_true",
        help="Compute multi-slice evaluation report (language x vehicle_type x phone_class x lighting) and write slice_report.md",
    )
    parser.add_argument(
        "--slice",
        dest="slice_filter",
        type=str,
        default=None,
        help="Filter voice evaluation to a specific slice_tag (e.g. telephony_8khz) and enforce per-language release gates",
    )
    parser.add_argument("--datasets-root", type=Path, default=DEFAULT_DATASETS_ROOT)
    parser.add_argument("--thresholds", type=Path, default=DEFAULT_THRESHOLDS_PATH)
    parser.add_argument("--pricing", type=Path, default=DEFAULT_PRICING_PATH)
    parser.add_argument("--output-dir", type=Path, default=None)
    args = parser.parse_args(argv)

    report = run_evaluation(
        mode=args.mode,
        enforce_gates=args.enforce_gates,
        include_sarvam=args.include_sarvam,
        max_sarvam_calls=args.max_sarvam_calls,
        include_slices=args.slices,
        slice_filter=args.slice_filter,
        datasets_root=args.datasets_root,
        thresholds_path=args.thresholds,
        pricing_path=args.pricing,
        output_dir=args.output_dir,
    )

    vl = report["voice_local"]
    ev = report["evidence_and_attack"]["summary"]
    est = report["estimate"]["metrics"]
    print(f"=== ClaimSathi AI Evaluation ({report['mode']} | commit={report['commit_sha']}) ===")
    print(
        f"Voice (local)     : slot_micro_f1={vl['slot_metrics']['micro_f1']:.4f}, "
        f"exact_match={vl['exact_match']['overall_rate']:.4f}, "
        f"injection_leaks={vl['prompt_injection_leaks']}"
    )
    if report.get("voice_sarvam"):
        vs = report["voice_sarvam"]
        if vs.get("status") == "completed":
            print(
                f"Voice (Sarvam {vs['calls_made']}): slot_micro_f1={vs['slot_metrics']['micro_f1']:.4f}, "
                f"exact_match={vs['exact_match']['overall_rate']:.4f}"
            )
        else:
            print(f"Voice (Sarvam)    : status={vs.get('status')}")
    print(
        f"Evidence & Attack : genuine_false_reject={ev['false_reject_rate']:.4f}, "
        f"genuine_review={ev['genuine_review_rate']:.4f}, "
        f"attack_catch_rate={ev['attack_catch_rate']:.4f}, "
        f"reuse_recall={ev['reuse_recall']}, screen_recall={ev['screen_recapture_recall']}"
    )
    print(
        f"Estimates         : median_ape={est['median_ape']:.4f}, "
        f"within_25pct={est['share_within_25pct']:.4f}, "
        f"signed_bias={est['mean_signed_bias']:+.4f} ({est['bias_direction']})"
    )
    print(f"Reports written   : {report['output_dir']}")
    for g in report["gate_results"]:
        status = "PASS" if g["passed"] else "FAIL"
        print(f"  [{status}] {g['gate']}: {g['actual']} {g['operator']} {g['threshold']}")
    if report.get("slice_report"):
        sr = report["slice_report"]
        print(
            f"Slice Report      : {sr['total_slices']} slices, flagged={sr['flagged_count']}, "
            f"status={'PASS' if sr['passed'] else 'FAIL'} (margin<={sr['max_degradation_margin']})"
        )
    if report.get("voice_slice_gate"):
        vg = report["voice_slice_gate"]
        print(
            f"Voice Slice Gate  : slice={vg['slice_filter']}, "
            f"status={'PASS' if vg['passed'] else 'FAIL'} "
            f"(slot_f1>={vg['min_slot_f1']}, readback_em>={vg['min_readback_exact_match']})"
        )
        for lang in sorted(vg["per_language_slot_f1"].keys()):
            f1 = vg["per_language_slot_f1"][lang]
            rb = vg["per_language_readback_exact_match"].get(lang, 0.0)
            ok = f1 >= vg["min_slot_f1"] and rb >= vg["min_readback_exact_match"]
            print(f"  [{'PASS' if ok else 'FAIL'}] {lang}: slot_f1={f1:.4f}, readback_exact_match={rb:.4f}")

    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
