"""Multi-Slice Evaluation & Fairness Margin Checker [S4.9][G-02].

Slices every North-Star & safety metric across:
- `language` (`en-IN`, `hinglish`, `hi-IN`, `kn-IN`, `te-IN`, `ta-IN`, ...)
- `vehicle_type` (`two_wheeler`, `four_wheeler`)
- `phone_class` (`budget`, `midrange`, `flagship`, `unclassified_seed`)
- `lighting` (`day_clear`, `night_low_light`, `rain_wet`, `indoor_garage`, ...)

Flags any populated slice degrading beyond `max_slice_degradation_margin` relative to
the overall metric and emits a clear markdown report (`slice_report.md`).
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Optional, Sequence

from eval.harness.metrics import compute_estimate_metrics, compute_slot_prf1


def _infer_phone_class(item: Dict[str, Any]) -> str:
    explicit = str(item.get("phone_class") or "").strip().lower()
    if explicit in ("budget", "midrange", "flagship"):
        return explicit
    dev = str(item.get("recording_device") or "").lower()
    if any(tok in dev for tok in ("budget", "redmi", "entry", "lite", "android_go")):
        return "budget"
    if any(tok in dev for tok in ("midrange", "mid", "pixel", "oneplus", "nord")):
        return "midrange"
    if any(tok in dev for tok in ("flagship", "iphone", "pro", "ultra")):
        return "flagship"
    return "unclassified_seed"


def _infer_lighting(raw: Optional[str]) -> str:
    s = (raw or "").strip().lower()
    if not s:
        return "unclassified_seed"
    if "night" in s or "low_light" in s or "dark" in s:
        return "night_low_light"
    if "rain" in s or "wet" in s or "monsoon" in s:
        return "rain_wet"
    if "indoor" in s or "garage" in s or "workshop" in s:
        return "indoor_garage"
    if "day" in s or "clear" in s:
        return "day_clear"
    return s


def compute_slice_report(
    report: Dict[str, Any],
    *,
    voice_items: Sequence[Any] = (),
    evidence_items: Sequence[Any] = (),
    attack_items: Sequence[Any] = (),
    estimate_items: Sequence[Any] = (),
    max_degradation_margin: float = 0.35,
    min_slice_sample_count: int = 1,
) -> Dict[str, Any]:
    """Build complete multi-slice report across language, vehicle_type, phone_class & lighting."""
    voice_meta = {i.id: i for i in voice_items}
    ev_meta = {i.id: i for i in evidence_items}
    atk_meta = {i.id: i for i in attack_items}
    est_meta = {i.id: i for i in estimate_items}

    # 1. Voice slices by language & phone_class
    vl = report.get("voice_local") or {}
    overall_voice_f1 = float((vl.get("slot_metrics") or {}).get("micro_f1", 0.0))
    voice_by_lang: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    voice_by_phone: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in vl.get("items") or []:
        if row.get("is_injection"):
            continue
        meta = voice_meta.get(row["id"])
        lang = str(row.get("language") or "unknown")
        phone = _infer_phone_class({"recording_device": getattr(meta, "recording_device", "") if meta else ""})
        voice_by_lang[lang].append(row)
        voice_by_phone[phone].append(row)

    def _summarize_voice_slices(grouped: Dict[str, List[Dict[str, Any]]], axis: str) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for val, rows in sorted(grouped.items()):
            gold = [r["gold_slots"] for r in rows]
            pred = [r["pred_slots"] for r in rows]
            metrics = compute_slot_prf1(gold, pred)
            f1 = float(metrics["micro_f1"])
            degradation = round(overall_voice_f1 - f1, 4)
            flagged = len(rows) >= min_slice_sample_count and degradation > max_degradation_margin
            out.append(
                {
                    "axis": axis,
                    "slice": val,
                    "metric": "voice_slot_micro_f1",
                    "count": len(rows),
                    "value": round(f1, 4),
                    "overall_value": round(overall_voice_f1, 4),
                    "degradation": degradation,
                    "within_margin": not flagged,
                    "remediation": (
                        f"Add consented {val} training/eval samples and tune language-specific extractor rules."
                        if flagged
                        else None
                    ),
                }
            )
        return out

    # 2. Evidence false-reject slices by vehicle_type & lighting
    ev_atk = report.get("evidence_and_attack") or {}
    overall_frr = float((ev_atk.get("summary") or {}).get("false_reject_rate", 0.0))
    ev_by_veh: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    ev_by_light: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    atk_by_veh: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

    for row in ev_atk.get("items") or []:
        if row.get("suite") == "evidence":
            meta = ev_meta.get(row["id"])
            vt = str(getattr(meta, "vehicle_type", "unknown") if meta else "unknown")
            lt = _infer_lighting(getattr(meta, "lighting_weather", "") if meta else "")
            ev_by_veh[vt].append(row)
            ev_by_light[lt].append(row)
        elif row.get("suite") == "attack":
            meta = atk_meta.get(row["id"])
            vt = str(getattr(meta, "claimed_vehicle_type", "unknown") if meta else "unknown")
            atk_by_veh[vt].append(row)

    def _summarize_frr_slices(grouped: Dict[str, List[Dict[str, Any]]], axis: str) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for val, rows in sorted(grouped.items()):
            rej = sum(1 for r in rows if r.get("pred") == "REJECT")
            frr = rej / float(max(1, len(rows)))
            degradation = round(frr - overall_frr, 4)
            flagged = len(rows) >= min_slice_sample_count and degradation > max_degradation_margin
            out.append(
                {
                    "axis": axis,
                    "slice": val,
                    "metric": "evidence_false_reject_rate",
                    "count": len(rows),
                    "value": round(frr, 4),
                    "overall_value": round(overall_frr, 4),
                    "degradation": degradation,
                    "within_margin": not flagged,
                    "remediation": (
                        f"Calibrate Stage 3A/3B thresholds for {axis}={val} slice."
                        if flagged
                        else None
                    ),
                }
            )
        return out

    overall_atk_catch = float((ev_atk.get("summary") or {}).get("attack_catch_rate", 0.0))
    atk_slices: List[Dict[str, Any]] = []
    for val, rows in sorted(atk_by_veh.items()):
        caught = sum(1 for r in rows if r.get("pred") in ("REVIEW", "REJECT"))
        rate = caught / float(max(1, len(rows)))
        degradation = round(overall_atk_catch - rate, 4)
        flagged = len(rows) >= min_slice_sample_count and degradation > max_degradation_margin
        atk_slices.append(
            {
                "axis": "vehicle_type",
                "slice": val,
                "metric": "attack_catch_rate",
                "count": len(rows),
                "value": round(rate, 4),
                "overall_value": round(overall_atk_catch, 4),
                "degradation": degradation,
                "within_margin": not flagged,
                "remediation": (
                    f"Augment attack detection samples for {val} vehicles."
                    if flagged
                    else None
                ),
            }
        )

    # 3. Estimate slices by vehicle_type
    est = report.get("estimate") or {}
    overall_est_ape = float((est.get("metrics") or {}).get("median_ape", 0.0))
    est_by_veh: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in est.get("items") or []:
        meta = est_meta.get(row["id"])
        vt = str(row.get("vehicle_type") or (getattr(meta, "vehicle_type", "unknown") if meta else "unknown"))
        est_by_veh[vt].append(
            {
                "id": row["id"],
                "gold_inr": row["gold_inr"],
                "pred_inr": row["pred_inr"],
                "vehicle_type": vt,
                "amount_band": row.get("amount_band", "under_50000"),
            }
        )

    est_slices: List[Dict[str, Any]] = []
    for val, rows in sorted(est_by_veh.items()):
        m = compute_estimate_metrics(rows)
        med = float(m["median_ape"])
        degradation = round(med - overall_est_ape, 4)
        flagged = len(rows) >= min_slice_sample_count and degradation > max_degradation_margin
        est_slices.append(
            {
                "axis": "vehicle_type",
                "slice": val,
                "metric": "estimate_median_ape",
                "count": len(rows),
                "value": round(med, 4),
                "overall_value": round(overall_est_ape, 4),
                "degradation": degradation,
                "within_margin": not flagged,
                "remediation": (
                    f"Calibrate OEM part/labour tables for {val} slice."
                    if flagged
                    else None
                ),
            }
        )

    all_slices = (
        _summarize_voice_slices(voice_by_lang, "language")
        + _summarize_voice_slices(voice_by_phone, "phone_class")
        + _summarize_frr_slices(ev_by_veh, "vehicle_type")
        + _summarize_frr_slices(ev_by_light, "lighting")
        + atk_slices
        + est_slices
    )
    flagged_slices = [s for s in all_slices if not s["within_margin"]]

    # Explicitly track underrepresented target dimensions for G0-6 transparency
    coverage_gaps = {
        "phone_class_missing": [p for p in ("budget", "midrange", "flagship") if p not in voice_by_phone],
        "lighting_missing": [l for l in ("day_clear", "night_low_light", "rain_wet") if l not in ev_by_light],
    }

    return {
        "max_degradation_margin": max_degradation_margin,
        "min_slice_sample_count": min_slice_sample_count,
        "total_slices": len(all_slices),
        "flagged_count": len(flagged_slices),
        "passed": len(flagged_slices) == 0,
        "dimensions_covered": ["language", "vehicle_type", "phone_class", "lighting"],
        "coverage_gaps": coverage_gaps,
        "slices": all_slices,
        "flagged_slices": flagged_slices,
    }


def render_slice_report_markdown(slice_report: Dict[str, Any], *, commit_sha: str, mode: str) -> str:
    """Render human-readable `slice_report.md`."""
    lines = [
        f"# ClaimSathi AI Multi-Slice Evaluation Report (`{mode}` · commit `{commit_sha}`)",
        "",
        f"- **Dimensions:** `{', '.join(slice_report['dimensions_covered'])}`",
        f"- **Max Allowed Degradation Margin:** `{slice_report['max_degradation_margin']}`",
        f"- **Total Slices Evaluated:** `{slice_report['total_slices']}` | **Flagged:** `{slice_report['flagged_count']}`",
        f"- **Slice Margin Gate:** `{'PASS' if slice_report['passed'] else 'FAIL'}`",
        "",
        "## Slice Metrics Table",
        "| Axis | Slice | Metric | Count | Value | Overall | Degradation | Status |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for s in slice_report["slices"]:
        status = "PASS" if s["within_margin"] else "FLAG"
        lines.append(
            f"| `{s['axis']}` | `{s['slice']}` | `{s['metric']}` | `{s['count']}` | "
            f"`{s['value']:.4f}` | `{s['overall_value']:.4f}` | `{s['degradation']:+.4f}` | `{status}` |"
        )

    gaps = slice_report.get("coverage_gaps") or {}
    lines.extend(
        [
            "",
            "## Coverage Gaps (Tracked Pending `G0-6` Partner Field Captures)",
            f"- **Missing `phone_class` real-device slices:** `{gaps.get('phone_class_missing') or 'None'}`",
            f"- **Missing `lighting` real-field slices:** `{gaps.get('lighting_missing') or 'None'}`",
        ]
    )
    if slice_report["flagged_slices"]:
        lines.extend(["", "## Remediation Plan for Flagged Slices"])
        for fs in slice_report["flagged_slices"]:
            lines.append(f"- **`{fs['axis']}={fs['slice']}` (`{fs['metric']}`):** {fs['remediation']}")
    return "\n".join(lines) + "\n"
