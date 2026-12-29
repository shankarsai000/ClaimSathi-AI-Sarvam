"""Inter-Annotator Agreement (IAA) checker using Cohen's kappa & bbox IoU [S4.2].

Enforces on the double-labelled sample (>= 10% of dataset):
- double_labelled_ratio >= 0.10
- mean_iou >= 0.70
- part_kappa >= 0.75
- damage_type_kappa >= 0.75
- severity_kappa >= 0.70
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple


def compute_iou(box_a: Sequence[float], box_b: Sequence[float]) -> float:
    ax1, ay1, ax2, ay2 = [float(v) for v in box_a]
    bx1, by1, bx2, by2 = [float(v) for v in box_b]
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    union = area_a + area_b - inter
    if union <= 0.0:
        return 0.0
    return inter / union


def cohens_kappa(labels_a: Sequence[str], labels_b: Sequence[str]) -> float:
    """Compute unweighted Cohen's kappa across two aligned categorical sequences."""
    n = len(labels_a)
    if n == 0 or n != len(labels_b):
        return 0.0
    po = sum(1 for a, b in zip(labels_a, labels_b) if a == b) / n
    ca = Counter(labels_a)
    cb = Counter(labels_b)
    all_keys = set(ca.keys()) | set(cb.keys())
    pe = sum((ca[k] / n) * (cb[k] / n) for k in all_keys)
    if abs(1.0 - pe) < 1e-12:
        return 1.0 if abs(1.0 - po) < 1e-12 else 0.0
    return (po - pe) / (1.0 - pe)


def _match_boxes(
    boxes_a: List[Dict[str, Any]],
    boxes_b: List[Dict[str, Any]],
    min_iou: float = 0.3,
) -> List[Tuple[Dict[str, Any], Dict[str, Any], float]]:
    """Greedy maximum-IoU one-to-one matching between two annotators' boxes."""
    candidates: List[Tuple[float, int, int]] = []
    for i, ba in enumerate(boxes_a):
        for j, bb in enumerate(boxes_b):
            iou = compute_iou(ba["bbox"], bb["bbox"])
            if iou >= min_iou:
                candidates.append((iou, i, j))
    candidates.sort(key=lambda t: t[0], reverse=True)

    used_a, used_b = set(), set()
    matches: List[Tuple[Dict[str, Any], Dict[str, Any], float]] = []
    for iou, i, j in candidates:
        if i in used_a or j in used_b:
            continue
        used_a.add(i)
        used_b.add(j)
        matches.append((boxes_a[i], boxes_b[j], iou))
    return matches


def evaluate_iaa(
    manifest: Dict[str, Any],
    *,
    min_double_labelled_ratio: float = 0.10,
    min_mean_iou: float = 0.70,
    min_part_kappa: float = 0.75,
    min_damage_kappa: float = 0.75,
    min_severity_kappa: float = 0.70,
) -> Dict[str, Any]:
    """Evaluate Inter-Annotator Agreement on a canonical manifest dict."""
    images = manifest.get("images") or []
    total_images = len(images)
    double_images = [im for im in images if len(im.get("annotator_submissions") or []) >= 2]
    double_count = len(double_images)
    ratio = (double_count / total_images) if total_images > 0 else 0.0

    part_a: List[str] = []
    part_b: List[str] = []
    dmg_a: List[str] = []
    dmg_b: List[str] = []
    sev_a: List[str] = []
    sev_b: List[str] = []
    ious: List[float] = []
    unmatched_boxes = 0

    for im in double_images:
        subs = im["annotator_submissions"]
        boxes_a = subs[0].get("boxes") or []
        boxes_b = subs[1].get("boxes") or []
        matched = _match_boxes(boxes_a, boxes_b, min_iou=0.3)
        unmatched_boxes += (len(boxes_a) - len(matched)) + (len(boxes_b) - len(matched))
        for ba, bb, iou in matched:
            ious.append(iou)
            part_a.append(str(ba["part_name"]))
            part_b.append(str(bb["part_name"]))
            dmg_a.append(str(ba["damage_type"]))
            dmg_b.append(str(bb["damage_type"]))
            sev_a.append(str(ba["severity"]))
            sev_b.append(str(bb["severity"]))

    mean_iou = (sum(ious) / len(ious)) if ious else 0.0
    part_kappa = cohens_kappa(part_a, part_b)
    damage_kappa = cohens_kappa(dmg_a, dmg_b)
    severity_kappa = cohens_kappa(sev_a, sev_b)

    checks = {
        "double_labelled_ratio": ratio >= min_double_labelled_ratio,
        "mean_iou": mean_iou >= min_mean_iou,
        "part_kappa": part_kappa >= min_part_kappa,
        "damage_type_kappa": damage_kappa >= min_damage_kappa,
        "severity_kappa": severity_kappa >= min_severity_kappa,
    }
    return {
        "passed": all(checks.values()),
        "total_images": total_images,
        "double_labelled_count": double_count,
        "double_labelled_ratio": round(ratio, 4),
        "matched_box_pairs": len(ious),
        "unmatched_boxes": unmatched_boxes,
        "mean_iou": round(mean_iou, 4),
        "part_kappa": round(part_kappa, 4),
        "damage_type_kappa": round(damage_kappa, 4),
        "severity_kappa": round(severity_kappa, 4),
        "thresholds": {
            "min_double_labelled_ratio": min_double_labelled_ratio,
            "min_mean_iou": min_mean_iou,
            "min_part_kappa": min_part_kappa,
            "min_damage_kappa": min_damage_kappa,
            "min_severity_kappa": min_severity_kappa,
        },
        "checks": checks,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Check Inter-Annotator Agreement (Cohen's kappa & bbox IoU).")
    parser.add_argument("--input", required=True, type=Path, help="Canonical dataset manifest JSON")
    parser.add_argument("--min-ratio", type=float, default=0.10)
    parser.add_argument("--min-iou", type=float, default=0.70)
    parser.add_argument("--min-part-kappa", type=float, default=0.75)
    parser.add_argument("--min-damage-kappa", type=float, default=0.75)
    parser.add_argument("--min-severity-kappa", type=float, default=0.70)
    args = parser.parse_args(argv)

    manifest = json.loads(args.input.read_text(encoding="utf-8"))
    report = evaluate_iaa(
        manifest,
        min_double_labelled_ratio=args.min_ratio,
        min_mean_iou=args.min_iou,
        min_part_kappa=args.min_part_kappa,
        min_damage_kappa=args.min_damage_kappa,
        min_severity_kappa=args.min_severity_kappa,
    )
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
