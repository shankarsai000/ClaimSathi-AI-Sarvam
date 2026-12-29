"""Pure evaluation metric computations for ClaimSathi AI (S1.2, S1.6, S1.7).

Every function here is stateless, deterministic, and covered by hand-computed
rational unit tests in backend/tests/test_eval_metrics.py.
"""

from __future__ import annotations

import math
import re
import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

VERDICTS = ("PASS", "REVIEW", "REJECT")
_PUNCT_OR_SPACE_RE = re.compile(r"[^\w]+", re.UNICODE)
_NON_ALNUM_UPPER_RE = re.compile(r"[^A-Z0-9]")


def normalize_text(text: str) -> str:
    """Normalize text with Unicode NFC, lowercase, and collapsed punctuation."""
    nfc = unicodedata.normalize("NFC", text or "").lower()
    cleaned = _PUNCT_OR_SPACE_RE.sub(" ", nfc)
    return " ".join(cleaned.split())


def levenshtein_distance(seq_a: Sequence[Any], seq_b: Sequence[Any]) -> int:
    """Compute exact DP Levenshtein edit distance between two sequences."""
    len_a, len_b = len(seq_a), len(seq_b)
    if len_a == 0:
        return len_b
    if len_b == 0:
        return len_a

    prev = list(range(len_b + 1))
    for i, tok_a in enumerate(seq_a, start=1):
        curr = [i] + [0] * len_b
        for j, tok_b in enumerate(seq_b, start=1):
            cost = 0 if tok_a == tok_b else 1
            curr[j] = min(
                prev[j] + 1,      # deletion
                curr[j - 1] + 1,  # insertion
                prev[j - 1] + cost,  # substitution
            )
        prev = curr
    return prev[len_b]


def compute_wer(ref: str, hyp: str) -> float:
    """Word Error Rate after Unicode NFC & punctuation normalization."""
    ref_words = normalize_text(ref).split()
    hyp_words = normalize_text(hyp).split()
    if not ref_words:
        return 0.0 if not hyp_words else 1.0
    return levenshtein_distance(ref_words, hyp_words) / float(len(ref_words))


def compute_cer(ref: str, hyp: str) -> float:
    """Character Error Rate on whitespace-stripped normalized text."""
    ref_chars = list(normalize_text(ref).replace(" ", ""))
    hyp_chars = list(normalize_text(hyp).replace(" ", ""))
    if not ref_chars:
        return 0.0 if not hyp_chars else 1.0
    return levenshtein_distance(ref_chars, hyp_chars) / float(len(ref_chars))


def normalize_slot_value(key: str, val: Any) -> Optional[str]:
    """Canonicalize slot values for deterministic P/R/F1 comparison."""
    if val is None:
        return None
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)) or key == "estimated_loss_inr":
        try:
            num = float(str(val).replace(",", "").strip())
            return str(int(round(num)))
        except ValueError:
            pass
    text = str(val).strip()
    if not text:
        return None
    if key == "claimed_registration":
        return _NON_ALNUM_UPPER_RE.sub("", text.upper())
    if key == "policy_reference":
        return _NON_ALNUM_UPPER_RE.sub("", text.upper())
    return normalize_text(text)


def compute_slot_prf1(
    gold_slots_list: Sequence[Dict[str, Any]],
    pred_slots_list: Sequence[Dict[str, Any]],
    languages: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Compute per-slot, micro, macro, and per-language Precision, Recall, and F1."""
    if len(gold_slots_list) != len(pred_slots_list):
        raise ValueError("gold_slots_list and pred_slots_list must have equal length")
    if languages is not None and len(languages) != len(gold_slots_list):
        raise ValueError("languages length must match gold_slots_list length")

    counts: Dict[str, Dict[str, int]] = {}

    def _accumulate(indices: Iterable[int]) -> Dict[str, Any]:
        slot_counts: Dict[str, Dict[str, int]] = {}
        for idx in indices:
            gold = gold_slots_list[idx] or {}
            pred = pred_slots_list[idx] or {}
            keys = set(gold.keys()) | set(pred.keys())
            for k in keys:
                g_val = normalize_slot_value(k, gold.get(k))
                p_val = normalize_slot_value(k, pred.get(k))
                if g_val is None and p_val is None:
                    continue
                bucket = slot_counts.setdefault(k, {"tp": 0, "fp": 0, "fn": 0})
                if g_val is not None and p_val is not None:
                    if g_val == p_val:
                        bucket["tp"] += 1
                    else:
                        bucket["fp"] += 1
                        bucket["fn"] += 1
                elif p_val is not None and g_val is None:
                    bucket["fp"] += 1
                elif g_val is not None and p_val is None:
                    bucket["fn"] += 1

        per_slot: Dict[str, Dict[str, Any]] = {}
        tot_tp = tot_fp = tot_fn = 0
        f1_values: List[float] = []
        for k, c in sorted(slot_counts.items()):
            tp, fp, fn = c["tp"], c["fp"], c["fn"]
            tot_tp += tp
            tot_fp += fp
            tot_fn += fn
            prec = tp / float(tp + fp) if (tp + fp) > 0 else 0.0
            rec = tp / float(tp + fn) if (tp + fn) > 0 else 0.0
            f1 = (2.0 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
            per_slot[k] = {
                "tp": tp,
                "fp": fp,
                "fn": fn,
                "precision": round(prec, 6),
                "recall": round(rec, 6),
                "f1": round(f1, 6),
            }
            if (tp + fn) > 0:
                f1_values.append(f1)

        micro_p = tot_tp / float(tot_tp + tot_fp) if (tot_tp + tot_fp) > 0 else 1.0
        micro_r = tot_tp / float(tot_tp + tot_fn) if (tot_tp + tot_fn) > 0 else 1.0
        micro_f1 = (2.0 * micro_p * micro_r / (micro_p + micro_r)) if (micro_p + micro_r) > 0 else 0.0
        macro_f1 = (sum(f1_values) / float(len(f1_values))) if f1_values else 1.0
        return {
            "per_slot": per_slot,
            "tp": tot_tp,
            "fp": tot_fp,
            "fn": tot_fn,
            "micro_precision": round(micro_p, 6),
            "micro_recall": round(micro_r, 6),
            "micro_f1": round(micro_f1, 6),
            "macro_f1": round(macro_f1, 6),
        }

    overall = _accumulate(range(len(gold_slots_list)))
    by_language: Dict[str, Dict[str, Any]] = {}
    if languages is not None:
        lang_groups: Dict[str, List[int]] = {}
        for idx, lang in enumerate(languages):
            lang_groups.setdefault(lang, []).append(idx)
        for lang, idxs in sorted(lang_groups.items()):
            lang_res = _accumulate(idxs)
            by_language[lang] = {
                "count": len(idxs),
                "micro_f1": lang_res["micro_f1"],
                "macro_f1": lang_res["macro_f1"],
                "micro_precision": lang_res["micro_precision"],
                "micro_recall": lang_res["micro_recall"],
            }
    overall["by_language"] = by_language
    counts.clear()
    return overall


def compute_exact_match_rate(
    gold_slots_list: Sequence[Dict[str, Any]],
    pred_slots_list: Sequence[Dict[str, Any]],
    fields: Sequence[str] = ("claimed_registration", "policy_reference", "incident_date"),
) -> Dict[str, Any]:
    """Compute exact match rate across critical claim identifier fields."""
    if len(gold_slots_list) != len(pred_slots_list):
        raise ValueError("gold_slots_list and pred_slots_list must have equal length")

    per_field: Dict[str, Dict[str, Any]] = {}
    total_matched = 0
    total_expected = 0

    for field in fields:
        matched = 0
        total = 0
        for gold, pred in zip(gold_slots_list, pred_slots_list):
            g_norm = normalize_slot_value(field, (gold or {}).get(field))
            if g_norm is None:
                continue
            total += 1
            p_norm = normalize_slot_value(field, (pred or {}).get(field))
            if p_norm is not None and p_norm == g_norm:
                matched += 1
        rate = (matched / float(total)) if total > 0 else 1.0
        per_field[field] = {
            "matched": matched,
            "total": total,
            "rate": round(rate, 6),
        }
        total_matched += matched
        total_expected += total

    overall_rate = (total_matched / float(total_expected)) if total_expected > 0 else 1.0
    return {
        "per_field": per_field,
        "matched": total_matched,
        "total": total_expected,
        "overall_rate": round(overall_rate, 6),
    }


def compute_confusion_and_recall(
    gold_verdicts: Sequence[str],
    pred_verdicts: Sequence[str],
    is_attack: Optional[Sequence[bool]] = None,
    attack_types: Optional[Sequence[Optional[str]]] = None,
) -> Dict[str, Any]:
    """Compute 3x3 PASS/REVIEW/REJECT confusion matrix, false-reject rate & per-attack recall."""
    n = len(gold_verdicts)
    if len(pred_verdicts) != n:
        raise ValueError("gold_verdicts and pred_verdicts must have equal length")

    matrix: Dict[str, Dict[str, int]] = {g: {p: 0 for p in VERDICTS} for g in VERDICTS}
    for g, p in zip(gold_verdicts, pred_verdicts):
        if g not in VERDICTS or p not in VERDICTS:
            raise ValueError(f"Unsupported verdict label: gold={g}, pred={p}")
        matrix[g][p] += 1

    attack_flags = list(is_attack) if is_attack is not None else [g != "PASS" for g in gold_verdicts]
    types_list = list(attack_types) if attack_types is not None else [None] * n

    genuine_total = 0
    genuine_rejected = 0
    genuine_reviewed = 0

    attack_total = 0
    attack_caught = 0
    by_attack: Dict[str, Dict[str, Any]] = {}

    for i in range(n):
        pred = pred_verdicts[i]
        if not attack_flags[i]:
            genuine_total += 1
            if pred == "REJECT":
                genuine_rejected += 1
            elif pred == "REVIEW":
                genuine_reviewed += 1
        else:
            attack_total += 1
            caught = pred in ("REVIEW", "REJECT")
            if caught:
                attack_caught += 1
            a_type = types_list[i] or "unspecified_attack"
            b = by_attack.setdefault(
                a_type,
                {"caught": 0, "reviewed": 0, "rejected": 0, "missed": 0, "total": 0},
            )
            b["total"] += 1
            if pred == "REVIEW":
                b["caught"] += 1
                b["reviewed"] += 1
            elif pred == "REJECT":
                b["caught"] += 1
                b["rejected"] += 1
            else:
                b["missed"] += 1

    per_attack_type: Dict[str, Dict[str, Any]] = {}
    reuse_caught = reuse_total = 0
    screen_caught = screen_total = 0
    for a_type, b in sorted(by_attack.items()):
        rec = b["caught"] / float(b["total"]) if b["total"] > 0 else 0.0
        per_attack_type[a_type] = {**b, "recall": round(rec, 6)}
        if a_type.startswith("reused_"):
            reuse_caught += b["caught"]
            reuse_total += b["total"]
        if a_type.startswith("screen_recapture_"):
            screen_caught += b["caught"]
            screen_total += b["total"]

    false_reject_rate = (genuine_rejected / float(genuine_total)) if genuine_total > 0 else 0.0
    genuine_review_rate = (genuine_reviewed / float(genuine_total)) if genuine_total > 0 else 0.0
    attack_catch_rate = (attack_caught / float(attack_total)) if attack_total > 0 else 0.0

    return {
        "matrix": matrix,
        "genuine_total": genuine_total,
        "genuine_rejected": genuine_rejected,
        "genuine_reviewed": genuine_reviewed,
        "false_reject_rate": round(false_reject_rate, 6),
        "genuine_review_rate": round(genuine_review_rate, 6),
        "attack_total": attack_total,
        "attack_caught": attack_caught,
        "attack_catch_rate": round(attack_catch_rate, 6),
        "reuse_recall": round(reuse_caught / float(reuse_total), 6) if reuse_total > 0 else None,
        "screen_recapture_recall": round(screen_caught / float(screen_total), 6) if screen_total > 0 else None,
        "per_attack_type": per_attack_type,
    }


def _median(vals: Sequence[float]) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    mid = len(s) // 2
    if len(s) % 2 == 1:
        return float(s[mid])
    return (float(s[mid - 1]) + float(s[mid])) / 2.0


def _summarize_estimate_slice(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    if not records:
        return {
            "count": 0,
            "median_ape": None,
            "share_within_25pct": None,
            "mean_signed_bias": None,
            "bias_direction": "none",
        }
    apes: List[float] = []
    signed: List[float] = []
    within_25 = 0
    for rec in records:
        gold = float(rec["gold_inr"])
        pred = float(rec["pred_inr"])
        if gold <= 0:
            raise ValueError("gold_inr must be > 0 for APE calculation")
        pe = (pred - gold) / gold
        ape = abs(pe)
        apes.append(ape)
        signed.append(pe)
        if ape <= 0.25 + 1e-12:
            within_25 += 1

    mean_bias = sum(signed) / float(len(signed))
    if mean_bias > 0.01:
        direction = "over"
    elif mean_bias < -0.01:
        direction = "under"
    else:
        direction = "neutral"

    return {
        "count": len(records),
        "median_ape": round(_median(apes), 6),
        "share_within_25pct": round(within_25 / float(len(records)), 6),
        "mean_signed_bias": round(mean_bias, 6),
        "bias_direction": direction,
    }


def compute_estimate_metrics(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute Median APE, share within 25%, and signed bias overall + by vehicle/band."""
    overall = _summarize_estimate_slice(records)

    by_vehicle_type: Dict[str, Dict[str, Any]] = {}
    for vt in sorted({str(r.get("vehicle_type", "unknown")) for r in records}):
        by_vehicle_type[vt] = _summarize_estimate_slice(
            [r for r in records if str(r.get("vehicle_type", "unknown")) == vt]
        )

    by_amount_band: Dict[str, Dict[str, Any]] = {}
    for band in sorted({str(r.get("amount_band", "unknown")) for r in records}):
        by_amount_band[band] = _summarize_estimate_slice(
            [r for r in records if str(r.get("amount_band", "unknown")) == band]
        )

    return {
        **overall,
        "by_vehicle_type": by_vehicle_type,
        "by_amount_band": by_amount_band,
    }


def compute_percentile(values: Sequence[float], percentile: float) -> float:
    """Compute exact linear-interpolated percentile (0 <= p <= 100)."""
    if not values:
        return 0.0
    if not (0.0 <= percentile <= 100.0):
        raise ValueError("percentile must be in [0, 100]")
    s = sorted(float(v) for v in values)
    if len(s) == 1:
        return s[0]
    rank = (percentile / 100.0) * (len(s) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    frac = rank - lo
    return round(s[lo] + frac * (s[hi] - s[lo]), 6)


def compute_latency_percentiles_and_cost(
    latencies_by_stage: Dict[str, Sequence[float]],
    token_usage: Sequence[Dict[str, Any]],
    pricing_table: Dict[str, Any],
) -> Dict[str, Any]:
    """Compute p50/p95 ms latency per stage and estimated USD/INR cost per claim."""
    stage_stats: Dict[str, Dict[str, Any]] = {}
    for stage, vals in sorted(latencies_by_stage.items()):
        stage_stats[stage] = {
            "count": len(vals),
            "p50_ms": round(compute_percentile(vals, 50.0), 3),
            "p95_ms": round(compute_percentile(vals, 95.0), 3),
        }

    fx_inr = float(pricing_table.get("fx_usd_to_inr", 85.0))
    providers = pricing_table.get("providers", {})
    total_usd = 0.0
    claim_ids: set[str] = set()

    for usage in token_usage:
        prov = str(usage.get("provider", "local-deterministic"))
        claim_id = str(usage.get("claim_id", ""))
        if claim_id:
            claim_ids.add(claim_id)
        rate = providers.get(prov, {})
        in_tok = float(usage.get("input_tokens", 0.0))
        out_tok = float(usage.get("output_tokens", 0.0))
        audio_min = float(usage.get("audio_minutes", 0.0))
        tts_chars = float(usage.get("tts_chars", 0.0))

        cost_usd = (
            (in_tok / 1_000_000.0) * float(rate.get("input_per_1m_usd", 0.0))
            + (out_tok / 1_000_000.0) * float(rate.get("output_per_1m_usd", 0.0))
            + audio_min * float(rate.get("audio_per_min_usd", 0.0))
            + (tts_chars / 1_000_000.0) * float(rate.get("tts_per_1m_chars_usd", 0.0))
            + float(rate.get("fixed_per_call_usd", 0.0))
        )
        total_usd += cost_usd

    denom = max(len(claim_ids), len(token_usage), 1)
    per_claim_usd = total_usd / float(denom) if token_usage else 0.0
    total_inr = total_usd * fx_inr
    per_claim_inr = per_claim_usd * fx_inr

    return {
        "latencies_ms": stage_stats,
        "cost": {
            "fx_usd_to_inr": fx_inr,
            "usage_events": len(token_usage),
            "unique_claims": len(claim_ids) if claim_ids else len(token_usage),
            "total_usd": round(total_usd, 6),
            "total_inr": round(total_inr, 4),
            "cost_per_claim_usd": round(per_claim_usd, 6),
            "cost_per_claim_inr": round(per_claim_inr, 4),
        },
    }
