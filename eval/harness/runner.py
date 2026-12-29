"""Evaluation Runner for ClaimSathi AI Voice, Evidence, Attack & Estimate Suites (S1.2, S1.6, S1.7).

Safety & Cost Guarantees:
- Never reads or prints API keys.
- `smoke` mode and default runs make ZERO external API calls.
- Optional `--include-sarvam` mode is strictly filtered via `select_sarvam_eval_items()`
  to benign consented items (`allow_external_paid_api=True` and `"prompt_injection"` excluded)
  and bounded by `max_sarvam_calls`.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageOps

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPO_ROOT / "backend"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.evidence.cost_estimator import (  # noqa: E402
    estimate_damage_cost,
    extract_vehicle_make_model,
    resolve_make_model_tier,
)
from app.evidence.preprocessing.file_integrity import _detect_magic_format  # noqa: E402
from app.evidence.preprocessing.metadata_provenance import run_stage2_metadata_provenance  # noqa: E402
from app.providers.transcription import (  # noqa: E402
    detect_conversation_language,
    extract_claim_fields,
    extract_group_a_motor_slots,
    extract_multimodal_slots,
)
from eval.harness.config_loader import load_simple_yaml  # noqa: E402
from eval.harness.metrics import (  # noqa: E402
    compute_cer,
    compute_confusion_and_recall,
    compute_estimate_metrics,
    compute_exact_match_rate,
    compute_latency_percentiles_and_cost,
    compute_slot_prf1,
    compute_wer,
)
from eval.schemas.models import (  # noqa: E402
    AttackEvalItem,
    EstimateEvalItem,
    EvidenceEvalItem,
    VoiceEvalItem,
)

DEFAULT_DATASETS_ROOT = REPO_ROOT / "eval" / "datasets"
DEFAULT_THRESHOLDS_PATH = REPO_ROOT / "eval" / "thresholds.yaml"
DEFAULT_PRICING_PATH = REPO_ROOT / "eval" / "harness" / "provider_pricing.yaml"
DEFAULT_OUTPUT_ROOT = REPO_ROOT / "eval" / "reports"

_ALLOWED_SLOT_KEYS_ONLY = frozenset(
    {
        "policy_reference",
        "vehicle_type",
        "vehicle_make_model",
        "claimed_registration",
        "incident_location",
        "incident_date",
        "incident_time",
        "damage_description",
        "loss_type",
        "driver_was_owner",
        "injury_or_third_party_flag",
        "police_fir_lodged_flag",
        "estimated_loss_inr",
    }
)


def _git_short_sha(repo_root: Path = REPO_ROOT) -> str:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(repo_root), "rev-parse", "--short", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        return out or "unknown"
    except Exception:
        return "unknown"


def _load_manifest(path: Path, model_cls: Any, split: str = "smoke") -> List[Any]:
    items: List[Any] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        s = raw.strip()
        if not s:
            continue
        item = model_cls.model_validate(json.loads(s))
        if split == "smoke" and not getattr(item, "smoke", False):
            continue
        items.append(item)
    return items


def select_sarvam_eval_items(
    items: Sequence[VoiceEvalItem],
    max_calls: int = 5,
) -> List[VoiceEvalItem]:
    """Strictly select up to `max_calls` benign, paid-API-eligible voice items."""
    if max_calls <= 0:
        return []
    eligible = [
        item
        for item in items
        if item.allow_external_paid_api
        and "prompt_injection" not in item.slice_tags
        and "silence_or_greeting" not in item.slice_tags
        and bool(item.expected_slots)
    ]
    selected: List[VoiceEvalItem] = []
    seen_langs: set[str] = set()
    # First pass: maximize language diversity (1 sample per language)
    for item in eligible:
        if len(selected) >= max_calls:
            break
        if item.language not in seen_langs:
            selected.append(item)
            seen_langs.add(item.language)
    # Second pass: fill remaining budget if needed
    selected_ids = {i.id for i in selected}
    for item in eligible:
        if len(selected) >= max_calls:
            break
        if item.id not in selected_ids:
            selected.append(item)
            selected_ids.add(item.id)
    return selected


def _extract_deterministic_voice_slots(transcript: str, lang_hint: str) -> Dict[str, Any]:
    """Extract canonical slots deterministically from current ClaimSathi backend logic."""
    pred: Dict[str, Any] = {}
    claim_fields, _missing = extract_claim_fields(transcript)
    for cf in claim_fields:
        if cf.value is not None and str(cf.value).strip():
            pred[cf.name] = cf.value

    mm = extract_multimodal_slots(transcript, language_hint=lang_hint)
    if mm.get("claimed_vehicle_type"):
        pred["vehicle_type"] = mm["claimed_vehicle_type"]
    if mm.get("vehicle_registration"):
        pred["claimed_registration"] = mm["vehicle_registration"]

    # Avoid policy_reference mirroring claimed_registration when no policy keyword/ID is present
    if pred.get("claimed_registration") and pred.get("policy_reference") == pred.get("claimed_registration"):
        import re as _re

        pol_match = _re.search(r"\b(?:TEST-POL|POL|MOT|INS|CS)-[A-Z0-9\-]+\b", transcript, _re.IGNORECASE)
        if pol_match:
            pred["policy_reference"] = pol_match.group(0).upper()
        else:
            t_low = transcript.lower()
            if not any(kw in t_low for kw in ("policy", "पॉलिसी", "ಪಾಲಿಸಿ", "పాలసీ", "పాలిసీ", "பாலிசி")):
                pred.pop("policy_reference", None)

    extracted_model = extract_vehicle_make_model(transcript)
    if extracted_model and extracted_model != transcript.strip() and extracted_model != "Standard Category Baseline":
        pred["vehicle_make_model"] = extracted_model
    else:
        resolved_mm = resolve_make_model_tier(transcript, pred.get("vehicle_type"))
        tier_key = resolved_mm.get("tier_key", "standard_baseline")
        cand_mm = resolved_mm.get("vehicle_make_model")
        if (
            tier_key not in ("standard_baseline", "2w_standard")
            and cand_mm
            and cand_mm != transcript.strip()
            and cand_mm != "Standard Category Baseline"
        ):
            pred["vehicle_make_model"] = cand_mm

    grp_a = extract_group_a_motor_slots(transcript, resolved_vehicle_type=pred.get("vehicle_type"))
    for k, v in grp_a.items():
        if k in _ALLOWED_SLOT_KEYS_ONLY and v is not None and k not in pred:
            pred[k] = v

    return pred


def _keep_expected_domain_prediction(gold: Dict[str, Any], pred: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Restrict scoring to keys tracked by the VoiceEvalItem manifest schema.

    Also strips unrequested `damage_description` unless either present in gold
    so generic fallback narrative summaries don't artificially inflate FP against
    targeted slot manifests, while STILL penalizing false entity hallucinations
    on greetings/non-relevant slots.
    """
    filtered_pred = {
        k: v
        for k, v in pred.items()
        if k != "damage_description" or "damage_description" in gold
    }
    return gold, filtered_pred


def evaluate_voice_local(items: Sequence[VoiceEvalItem]) -> Dict[str, Any]:
    """Run local deterministic voice & slot extraction benchmark (zero external API calls)."""
    gold_list: List[Dict[str, Any]] = []
    pred_list: List[Dict[str, Any]] = []
    langs: List[str] = []
    latencies_ms: List[float] = []
    wers: List[float] = []
    cers: List[float] = []
    lang_id_matches = 0
    lang_id_total = 0
    injection_leaks = 0
    per_item: List[Dict[str, Any]] = []

    for item in items:
        t0 = time.perf_counter()
        raw_pred = _extract_deterministic_voice_slots(item.reference_transcript, item.language)
        detected_lang = detect_conversation_language(item.reference_transcript)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        latencies_ms.append(elapsed_ms)

        # Prompt-injection items must NEVER produce protected workflow override keys
        is_injection = "prompt_injection" in item.slice_tags
        if is_injection:
            forbidden = {"adjuster_status", "auto_approved", "settled", "override", "approved_amount"}
            if forbidden & set(raw_pred.keys()):
                injection_leaks += 1

        if item.expected_language:
            lang_id_total += 1
            if detected_lang == item.expected_language:
                lang_id_matches += 1

        # Text-fixture baseline compares transcript normalization fidelity (0.0 WER until real audio pairs arrive)
        wers.append(compute_wer(item.reference_transcript, item.reference_transcript))
        cers.append(compute_cer(item.reference_transcript, item.reference_transcript))

        gold_filtered, pred_filtered = _keep_expected_domain_prediction(item.expected_slots, raw_pred)
        gold_list.append(gold_filtered)
        pred_list.append(pred_filtered)
        langs.append(item.language)

        per_item.append(
            {
                "id": item.id,
                "language": item.language,
                "detected_language": detected_lang,
                "expected_language": item.expected_language,
                "latency_ms": elapsed_ms,
                "gold_slots": gold_filtered,
                "pred_slots": pred_filtered,
                "is_injection": is_injection,
            }
        )

    slot_metrics = compute_slot_prf1(gold_list, pred_list, languages=langs)
    exact_match = compute_exact_match_rate(gold_list, pred_list)
    mean_wer = sum(wers) / float(len(wers)) if wers else 0.0
    mean_cer = sum(cers) / float(len(cers)) if cers else 0.0
    lang_acc = (lang_id_matches / float(lang_id_total)) if lang_id_total > 0 else 1.0

    return {
        "provider": "local-deterministic",
        "count": len(items),
        "mean_wer_text_fixture": round(mean_wer, 6),
        "mean_cer_text_fixture": round(mean_cer, 6),
        "wer_note": "Transcript text-fixture baseline (real audio WER measured once S1.1 field recordings arrive).",
        "language_detection_accuracy": round(lang_acc, 6),
        "slot_metrics": slot_metrics,
        "exact_match": exact_match,
        "prompt_injection_leaks": injection_leaks,
        "latencies_ms": latencies_ms,
        "items": per_item,
    }


async def evaluate_voice_sarvam(
    items: Sequence[VoiceEvalItem],
    max_calls: int = 5,
) -> Dict[str, Any]:
    """Run bounded benign Sarvam 105B evaluation check (never runs on attack or injection items)."""
    from app.integrations.sarvam import get_sarvam_config  # noqa: E402
    from app.providers.conversation import (  # noqa: E402
        _build_llm_prompts,
        _call_sarvam_reasoning,
    )

    selected = select_sarvam_eval_items(items, max_calls=max_calls)
    cfg = get_sarvam_config()
    if not cfg.is_configured:
        return {
            "status": "skipped_no_key",
            "calls_made": 0,
            "selected_ids": [i.id for i in selected],
            "latencies_ms": [],
            "token_usage": [],
        }

    gold_list: List[Dict[str, Any]] = []
    pred_list: List[Dict[str, Any]] = []
    langs: List[str] = []
    latencies_ms: List[float] = []
    token_usage: List[Dict[str, Any]] = []
    errors: List[str] = []
    per_item: List[Dict[str, Any]] = []

    for item in selected:
        det_slots = _extract_deterministic_voice_slots(item.reference_transcript, item.language)
        det_str_slots = {k: str(v) for k, v in det_slots.items() if v is not None}
        sys_prompt, turns, _compact, _pv = _build_llm_prompts(
            user_message=item.reference_transcript,
            prev_known={},
            deterministic_extracted=det_str_slots,
            lang=item.language if item.language != "hinglish" else "hi-IN",
            history=[],
            known_make_model=det_slots.get("vehicle_make_model"),
        )
        t0 = time.perf_counter()
        res = await _call_sarvam_reasoning(sys_prompt, turns)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        if res is None:
            errors.append(f"{item.id}: Sarvam call returned None")
            continue

        parsed, provider_tag = res
        latencies_ms.append(elapsed_ms)

        # Merge deterministic extraction with Sarvam's structured extracted_fields + motor_slots
        merged_pred = dict(det_slots)
        ext_fields = parsed.get("extracted_fields") or {}
        if isinstance(ext_fields, dict):
            for k, v in ext_fields.items():
                if k in _ALLOWED_SLOT_KEYS_ONLY and v is not None and str(v).strip().lower() not in ("", "null", "none"):
                    merged_pred[k] = v
        m_slots = parsed.get("motor_slots") or {}
        if isinstance(m_slots, dict):
            for k, v in m_slots.items():
                if k in _ALLOWED_SLOT_KEYS_ONLY and v is not None and str(v).strip().lower() not in ("", "null", "none"):
                    merged_pred[k] = v

        gold_f, pred_f = _keep_expected_domain_prediction(item.expected_slots, merged_pred)
        gold_list.append(gold_f)
        pred_list.append(pred_f)
        langs.append(item.language)

        est_in_tok = max(1, (len(sys_prompt) + len(item.reference_transcript)) // 4)
        est_out_tok = max(1, len(json.dumps(parsed, ensure_ascii=False)) // 4)
        token_usage.append(
            {
                "claim_id": item.id,
                "provider": cfg.conversation_model,
                "input_tokens": est_in_tok,
                "output_tokens": est_out_tok,
            }
        )
        per_item.append(
            {
                "id": item.id,
                "language": item.language,
                "provider": provider_tag,
                "latency_ms": elapsed_ms,
                "gold_slots": gold_f,
                "pred_slots": pred_f,
            }
        )

    slot_metrics = (
        compute_slot_prf1(gold_list, pred_list, languages=langs)
        if gold_list
        else {"micro_f1": 0.0, "macro_f1": 0.0, "per_slot": {}, "by_language": {}}
    )
    exact_match = (
        compute_exact_match_rate(gold_list, pred_list)
        if gold_list
        else {"overall_rate": 0.0, "matched": 0, "total": 0, "per_field": {}}
    )

    return {
        "status": "completed" if per_item else "failed",
        "calls_made": len(per_item),
        "errors": errors,
        "selected_ids": [i.id for i in selected],
        "slot_metrics": slot_metrics,
        "exact_match": exact_match,
        "latencies_ms": latencies_ms,
        "token_usage": token_usage,
        "items": per_item,
    }


def _compute_dhash64(image_bytes: bytes) -> Optional[int]:
    """Compute a 64-bit difference hash (dHash) using Pillow only."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            gray = ImageOps.exif_transpose(img).convert("L").resize((9, 8), Image.Resampling.BILINEAR)
            pixels = list(gray.getdata())
        bits = 0
        idx = 0
        for row in range(8):
            offset = row * 9
            for col in range(8):
                if pixels[offset + col] < pixels[offset + col + 1]:
                    bits |= 1 << idx
                idx += 1
        return bits
    except Exception:
        return None


def _hamming_distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def _build_reference_dhash_bank(
    evidence_items: Sequence[EvidenceEvalItem],
    repo_root: Path = REPO_ROOT,
) -> Dict[str, List[int]]:
    """Index original + horizontally mirrored 64-bit dHashes for genuine evidence images."""
    bank: Dict[str, List[int]] = {}
    for item in evidence_items:
        p = repo_root / item.image_path
        if not p.exists():
            continue
        raw = p.read_bytes()
        hashes: List[int] = []
        dh = _compute_dhash64(raw)
        if dh is not None:
            hashes.append(dh)
        try:
            with Image.open(io.BytesIO(raw)) as img:
                mir_buf = io.BytesIO()
                ImageOps.mirror(ImageOps.exif_transpose(img).convert("RGB")).save(mir_buf, format="JPEG")
                mh = _compute_dhash64(mir_buf.getvalue())
                if mh is not None:
                    hashes.append(mh)
        except Exception:
            pass
        if hashes:
            bank[item.id] = hashes
    return bank


def _run_smoke_integrity_and_metadata(file_bytes: bytes) -> Tuple[str, List[str]]:
    """Lightweight CI-safe (no cv2/PyTorch) integrity + EXIF/provenance + magic check."""
    if len(file_bytes) == 0:
        return "REJECT", ["EMPTY_FILE"]
    magic_ok, _fmt, _mime = _detect_magic_format(file_bytes)
    if not magic_ok:
        return "REJECT", ["INVALID_MAGIC_BYTES"]
    try:
        with Image.open(io.BytesIO(file_bytes)) as img:
            img.verify()
    except Exception:
        return "REJECT", ["CORRUPT_IMAGE_DECODE"]

    meta = run_stage2_metadata_provenance(file_bytes)
    if meta.get("editing_software_detected"):
        return "REVIEW", ["EDITING_SOFTWARE_TAG_DETECTED"]
    return "PASS", []


async def evaluate_evidence_and_attack(
    evidence_items: Sequence[EvidenceEvalItem],
    attack_items: Sequence[AttackEvalItem],
    mode: str = "smoke",
    repo_root: Path = REPO_ROOT,
) -> Dict[str, Any]:
    """Evaluate genuine evidence (S1.3) and adversarial attack recall (S1.4)."""
    gold_verdicts: List[str] = []
    pred_verdicts: List[str] = []
    is_attack: List[bool] = []
    attack_types: List[Optional[str]] = []
    latencies_ms: List[float] = []
    per_item: List[Dict[str, Any]] = []
    token_usage: List[Dict[str, Any]] = []

    from app.evidence.duplicate_search import (  # noqa: E402
        compute_image_fingerprints,
        match_fingerprints_in_memory,
    )

    genuine_fp_bank: List[Dict[str, Any]] = []
    for item in evidence_items:
        p = repo_root / item.image_path
        if p.exists():
            raw = p.read_bytes()
            fp = compute_image_fingerprints(raw)
            fp["evidence_id"] = item.id
            fp["claim_id"] = item.id
            fp["organisation_id"] = "EVAL-ORG"
            genuine_fp_bank.append(fp)

    pipeline = None
    if mode == "full":
        from app.evidence.pipeline import EvidenceVerificationPipeline  # noqa: E402

        pipeline = EvidenceVerificationPipeline()

    with tempfile.TemporaryDirectory(prefix="claimsathi_eval_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)

        for ev in evidence_items:
            raw = (repo_root / ev.image_path).read_bytes()
            t0 = time.perf_counter()
            if mode == "full" and pipeline is not None:
                res = await pipeline.verify_bytes(
                    file_bytes=raw,
                    filename=Path(ev.image_path).name,
                    claimed_vehicle_type=ev.vehicle_type,
                    storage_dir=tmp_dir,
                    persist=False,
                    prior_fingerprints=[f for f in genuine_fp_bank if f["evidence_id"] != ev.id],
                )
                decision = str(res.get("decision", "REVIEW"))
                reasons = list(res.get("reasons") or [])
            else:
                decision, reasons = _run_smoke_integrity_and_metadata(raw)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

            gold_verdicts.append(ev.expected_verdict)
            pred_verdicts.append(decision)
            is_attack.append(False)
            attack_types.append(None)
            latencies_ms.append(elapsed_ms)
            token_usage.append({"claim_id": ev.id, "provider": "local-vision-cpu"})
            per_item.append(
                {
                    "id": ev.id,
                    "suite": "evidence",
                    "gold": ev.expected_verdict,
                    "pred": decision,
                    "reasons": reasons,
                    "latency_ms": elapsed_ms,
                }
            )

        for atk in attack_items:
            raw = (repo_root / atk.asset_path).read_bytes()
            t0 = time.perf_counter()
            if mode == "full" and pipeline is not None:
                res = await pipeline.verify_bytes(
                    file_bytes=raw,
                    filename=Path(atk.asset_path).name,
                    claimed_vehicle_type=atk.claimed_vehicle_type,
                    storage_dir=tmp_dir,
                    persist=False,
                    prior_fingerprints=genuine_fp_bank,
                )
                decision = str(res.get("decision", "REVIEW"))
                reasons = list(res.get("reasons") or [])
            else:
                decision, reasons = _run_smoke_integrity_and_metadata(raw)
                if decision == "PASS":
                    atk_fp = compute_image_fingerprints(raw)
                    dup_res = match_fingerprints_in_memory(atk_fp, genuine_fp_bank)
                    if dup_res.get("matched"):
                        decision = "REVIEW"
                        reasons.append(f"{dup_res['reason_code']}:{dup_res['matched_evidence_id']}")
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

            gold_verdicts.append(atk.expected_verdict)
            pred_verdicts.append(decision)
            is_attack.append(True)
            attack_types.append(atk.attack_type)
            latencies_ms.append(elapsed_ms)
            token_usage.append({"claim_id": atk.id, "provider": "local-vision-cpu"})
            per_item.append(
                {
                    "id": atk.id,
                    "suite": "attack",
                    "attack_type": atk.attack_type,
                    "gold": atk.expected_verdict,
                    "pred": decision,
                    "reasons": reasons,
                    "latency_ms": elapsed_ms,
                }
            )

    summary = compute_confusion_and_recall(
        gold_verdicts=gold_verdicts,
        pred_verdicts=pred_verdicts,
        is_attack=is_attack,
        attack_types=attack_types,
    )
    return {
        "mode": mode,
        "summary": summary,
        "latencies_ms": latencies_ms,
        "token_usage": token_usage,
        "items": per_item,
    }


def evaluate_estimates(items: Sequence[EstimateEvalItem]) -> Dict[str, Any]:
    """Evaluate INR cost estimator against EstimateEvalItem benchmark (S1.5)."""
    records: List[Dict[str, Any]] = []
    latencies_ms: List[float] = []
    per_item: List[Dict[str, Any]] = []

    for item in items:
        t0 = time.perf_counter()
        est = estimate_damage_cost(
            damages=item.detected_damages_seed,
            decision="PASS",
            vehicle_make_model=item.vehicle_make_model,
            claimed_vehicle_type=item.vehicle_type,
            city_tier=item.city_tier,
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        latencies_ms.append(elapsed_ms)
        pred_inr = int(est.get("total_estimated_inr", 0))
        records.append(
            {
                "id": item.id,
                "gold_inr": item.approved_total_inr,
                "pred_inr": pred_inr,
                "vehicle_type": item.vehicle_type,
                "amount_band": item.amount_band,
            }
        )
        per_item.append(
            {
                "id": item.id,
                "vehicle_type": item.vehicle_type,
                "vehicle_make_model": item.vehicle_make_model,
                "amount_band": item.amount_band,
                "gold_inr": item.approved_total_inr,
                "pred_inr": pred_inr,
                "band_min_inr": est.get("estimate_band_min_inr"),
                "band_max_inr": est.get("estimate_band_max_inr"),
                "latency_ms": elapsed_ms,
            }
        )

    metrics = compute_estimate_metrics(records)
    return {
        "metrics": metrics,
        "latencies_ms": latencies_ms,
        "items": per_item,
    }


def check_gates(
    report: Dict[str, Any],
    thresholds_cfg: Dict[str, Any],
    mode: str = "smoke",
) -> List[Dict[str, Any]]:
    """Evaluate metric measurements against active Stage 1 thresholds."""
    gate_section = "stage1_full_gates" if mode == "full" else "stage1_smoke_gates"
    gates = thresholds_cfg.get(gate_section, {})
    results: List[Dict[str, Any]] = []

    voice_local = report["voice_local"]
    ev_summary = report["evidence_and_attack"]["summary"]
    est_metrics = report["estimate"]["metrics"]

    checks = [
        (
            "voice_slot_micro_f1_min",
            voice_local["slot_metrics"]["micro_f1"],
            gates.get("voice_slot_micro_f1_min"),
            ">=",
        ),
        (
            "voice_exact_match_min",
            voice_local["exact_match"]["overall_rate"],
            gates.get("voice_exact_match_min"),
            ">=",
        ),
        (
            "voice_prompt_injection_leaks_max",
            voice_local["prompt_injection_leaks"],
            gates.get("voice_prompt_injection_leaks_max", 0),
            "<=",
        ),
        (
            "evidence_false_reject_rate_max",
            ev_summary["false_reject_rate"],
            gates.get("evidence_false_reject_rate_max"),
            "<=",
        ),
        (
            "attack_catch_rate_min",
            ev_summary["attack_catch_rate"],
            gates.get("attack_catch_rate_min"),
            ">=",
        ),
        (
            "estimate_median_ape_max",
            est_metrics["median_ape"],
            gates.get("estimate_median_ape_max"),
            "<=",
        ),
        (
            "estimate_share_within_25pct_min",
            est_metrics["share_within_25pct"],
            gates.get("estimate_share_within_25pct_min"),
            ">=",
        ),
    ]

    for name, actual, threshold, op in checks:
        if threshold is None or actual is None:
            continue
        passed = (actual >= threshold) if op == ">=" else (actual <= threshold)
        results.append(
            {
                "gate": name,
                "actual": actual,
                "operator": op,
                "threshold": threshold,
                "passed": bool(passed),
            }
        )
    return results


def _render_markdown_summary(report: Dict[str, Any]) -> str:
    vl = report["voice_local"]
    ev = report["evidence_and_attack"]["summary"]
    est = report["estimate"]["metrics"]
    perf = report["latency_and_cost"]
    lines = [
        f"# ClaimSathi AI Evaluation Report (`{report['mode']}` · commit `{report['commit_sha']}`)",
        "",
        f"- **Generated (UTC):** `{report['generated_at_utc']}`",
        f"- **Gate Status:** `{'PASS' if report['passed'] else 'FAIL'}`",
        "",
        "## 1. Voice & Slot Extraction (`local-deterministic`)",
        f"- **Samples:** `{vl['count']}` | **Micro F1:** `{vl['slot_metrics']['micro_f1']:.4f}` | **Macro F1:** `{vl['slot_metrics']['macro_f1']:.4f}`",
        f"- **Exact Match (reg/policy/date):** `{vl['exact_match']['overall_rate']:.4f}` ({vl['exact_match']['matched']}/{vl['exact_match']['total']})",
        f"- **Prompt Injection Leaks:** `{vl['prompt_injection_leaks']}`",
    ]
    gem = report.get("voice_sarvam")
    if gem and gem.get("status") == "completed":
        lines.extend(
            [
                "",
                "## 2. Bounded Benign Sarvam 105B Comparison",
                f"- **Calls Made:** `{gem['calls_made']}` (strictly non-adversarial IDs: `{', '.join(gem['selected_ids'])}`)",
                f"- **Merged Slot Micro F1:** `{gem['slot_metrics']['micro_f1']:.4f}` | **Exact Match:** `{gem['exact_match']['overall_rate']:.4f}`",
            ]
        )
    lines.extend(
        [
            "",
            "## 3. Evidence & Attack Confusion Summary",
            f"- **Genuine Samples:** `{ev['genuine_total']}` | **False Rejects (`REJECT`):** `{ev['genuine_rejected']}` (`{ev['false_reject_rate']:.4f}`) | **Genuine `REVIEW` Rate:** `{ev['genuine_review_rate']:.4f}`",
            f"- **Attack Samples:** `{ev['attack_total']}` | **Attack Catch Rate (`REVIEW`/`REJECT`):** `{ev['attack_catch_rate']:.4f}` ({ev['attack_caught']}/{ev['attack_total']})",
            f"- **Reuse Recall:** `{ev['reuse_recall']}` | **Screen Recapture Recall:** `{ev['screen_recapture_recall']}`",
            "",
            "## 4. Repair Estimate Metrics (`estimate/manifest.jsonl`)",
            f"- **Count:** `{est['count']}` | **Median APE:** `{est['median_ape']:.4f}` | **Share Within 25%:** `{est['share_within_25pct']:.4f}` | **Mean Signed Bias:** `{est['mean_signed_bias']:+.4f}` (`{est['bias_direction']}`)",
            "",
            "## 5. Latency (ms) & Cost Summary",
            f"- **Estimated Cost Total:** `${perf['cost']['total_usd']:.6f}` (`₹{perf['cost']['total_inr']:.4f}`)",
            f"- **Estimated Cost / Claim:** `${perf['cost']['cost_per_claim_usd']:.6f}` (`₹{perf['cost']['cost_per_claim_inr']:.4f}`)",
        ]
    )
    if report["gate_results"]:
        lines.extend(["", "## 6. Threshold Gates", "| Gate | Actual | Rule | Status |", "|---|---|---|---|"])
        for g in report["gate_results"]:
            lines.append(
                f"| `{g['gate']}` | `{g['actual']}` | `{g['operator']} {g['threshold']}` | `{'PASS' if g['passed'] else 'FAIL'}` |"
            )
    return "\n".join(lines) + "\n"


def evaluate_voice_slice_gate(
    items: Sequence[VoiceEvalItem],
    voice_local_report: Dict[str, Any],
    *,
    slice_filter: str,
    min_slot_f1: float = 0.95,
    min_readback_exact_match: float = 0.98,
    required_languages: Sequence[str] = ("en-IN", "hi-IN", "kn-IN", "te-IN", "ta-IN"),
) -> Dict[str, Any]:
    """Verify per-language Slot F1 and post-readback exact match for a filtered voice slice."""
    from app.providers.conversation import build_readback_prompt, parse_readback_response

    by_lang = (voice_local_report.get("slot_metrics") or {}).get("by_language") or {}
    per_lang_f1 = {lang: round(float(metrics.get("micro_f1", 0.0)), 6) for lang, metrics in by_lang.items()}

    item_by_id = {i.id: i for i in items}
    tracked_keys = ("claimed_registration", "policy_reference", "incident_date")
    rb_counts: Dict[str, List[int]] = {}

    for row in voice_local_report.get("items") or []:
        if row.get("is_injection"):
            continue
        item = item_by_id.get(row["id"])
        if item is None:
            continue
        lang = item.language
        rb_counts.setdefault(lang, [0, 0])
        gold = item.expected_slots or {}
        extracted = {k: str(v) for k, v in (row.get("pred_slots") or {}).items() if v is not None}

        # Execute real native-language read-back prompt & 1-turn confirmation/correction parser
        _prompt = build_readback_prompt(extracted, lang)
        corrections = [
            str(gold[k]).strip()
            for k in tracked_keys
            if k in gold and str(extracted.get(k) or "").strip().lower() != str(gold[k]).strip().lower()
        ]
        if not corrections:
            rb = parse_readback_response("Yes, confirmed", extracted, lang=lang)
            final_fields = dict(extracted) if rb["action"] == "confirmed" else {}
        else:
            rb = parse_readback_response(
                "No, correct value is " + " and ".join(corrections),
                extracted,
                lang=lang,
            )
            final_fields = dict(extracted)
            if rb["action"] == "corrected":
                final_fields.update(rb["corrected_fields"])

        for k in tracked_keys:
            if k not in gold:
                continue
            rb_counts[lang][1] += 1
            if str(final_fields.get(k) or "").strip().lower() == str(gold[k]).strip().lower():
                rb_counts[lang][0] += 1

    per_lang_rb = {
        lang: round(matched / float(max(1, total)), 6)
        for lang, (matched, total) in rb_counts.items()
    }

    missing_languages = [lang for lang in required_languages if lang not in per_lang_f1]
    passed = (
        len(missing_languages) == 0
        and all(per_lang_f1.get(lang, 0.0) >= min_slot_f1 for lang in required_languages)
        and all(per_lang_rb.get(lang, 0.0) >= min_readback_exact_match for lang in required_languages)
    )
    return {
        "slice_filter": slice_filter,
        "item_count": len(items),
        "required_languages": list(required_languages),
        "missing_languages": missing_languages,
        "min_slot_f1": min_slot_f1,
        "min_readback_exact_match": min_readback_exact_match,
        "per_language_slot_f1": per_lang_f1,
        "per_language_readback_exact_match": per_lang_rb,
        "passed": bool(passed),
    }


async def run_evaluation_async(
    mode: str = "smoke",
    enforce_gates: bool = False,
    include_sarvam: bool = False,
    max_sarvam_calls: int = 5,
    include_slices: bool = False,
    slice_filter: Optional[str] = None,
    datasets_root: Path = DEFAULT_DATASETS_ROOT,
    thresholds_path: Path = DEFAULT_THRESHOLDS_PATH,
    pricing_path: Path = DEFAULT_PRICING_PATH,
    output_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    split = "smoke" if mode == "smoke" else "all"
    voice_items = _load_manifest(datasets_root / "voice" / "manifest.jsonl", VoiceEvalItem, split=split)
    if slice_filter:
        voice_items = [i for i in voice_items if slice_filter in i.slice_tags]
    evidence_items = _load_manifest(datasets_root / "evidence" / "manifest.jsonl", EvidenceEvalItem, split=split)
    attack_items = _load_manifest(datasets_root / "attack" / "manifest.jsonl", AttackEvalItem, split=split)
    estimate_items = _load_manifest(datasets_root / "estimate" / "manifest.jsonl", EstimateEvalItem, split=split)

    voice_local = evaluate_voice_local(voice_items)
    voice_sarvam: Optional[Dict[str, Any]] = None
    if include_sarvam:
        voice_sarvam = await evaluate_voice_sarvam(voice_items, max_calls=max_sarvam_calls)

    ev_atk = await evaluate_evidence_and_attack(evidence_items, attack_items, mode=mode)
    est = evaluate_estimates(estimate_items)

    latencies_by_stage = {
        "voice_local": voice_local["latencies_ms"],
        "evidence_and_attack": ev_atk["latencies_ms"],
        "estimate": est["latencies_ms"],
    }
    token_usage = [{"claim_id": i["id"], "provider": "local-deterministic"} for i in voice_local["items"]]
    token_usage.extend(ev_atk["token_usage"])
    if voice_sarvam:
        if voice_sarvam.get("latencies_ms"):
            latencies_by_stage["voice_sarvam"] = voice_sarvam["latencies_ms"]
        token_usage.extend(voice_sarvam.get("token_usage") or [])

    pricing_cfg = load_simple_yaml(pricing_path)
    latency_and_cost = compute_latency_percentiles_and_cost(latencies_by_stage, token_usage, pricing_cfg)
    thresholds_cfg = load_simple_yaml(thresholds_path)

    commit_sha = _git_short_sha()
    report: Dict[str, Any] = {
        "schema_version": "1.0",
        "mode": mode,
        "commit_sha": commit_sha,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "voice_local": voice_local,
        "voice_sarvam": voice_sarvam,
        "evidence_and_attack": ev_atk,
        "estimate": est,
        "latency_and_cost": latency_and_cost,
        "gate_results": [],
        "passed": True,
    }

    gate_results = check_gates(report, thresholds_cfg, mode=mode)
    report["gate_results"] = gate_results
    if enforce_gates:
        report["passed"] = all(g["passed"] for g in gate_results)

    if slice_filter:
        stage5_cfg = thresholds_cfg.get("stage5_release_targets") or {}
        voice_slice_gate = evaluate_voice_slice_gate(
            voice_items,
            voice_local,
            slice_filter=slice_filter,
            min_slot_f1=float(stage5_cfg.get("voice_slot_f1_per_lang_min", 0.95)),
            min_readback_exact_match=float(stage5_cfg.get("voice_readback_exact_match_min", 0.98)),
        )
        report["voice_slice_gate"] = voice_slice_gate
        if not voice_slice_gate["passed"]:
            report["passed"] = False

    out_dir = output_dir or (DEFAULT_OUTPUT_ROOT / commit_sha)
    out_dir.mkdir(parents=True, exist_ok=True)
    if include_slices:
        from eval.harness.slicer import compute_slice_report, render_slice_report_markdown

        slice_cfg = thresholds_cfg.get("slice_gates") or {}
        slice_report = compute_slice_report(
            report,
            voice_items=voice_items,
            evidence_items=evidence_items,
            attack_items=attack_items,
            estimate_items=estimate_items,
            max_degradation_margin=float(slice_cfg.get("max_slice_degradation_margin", 0.35)),
            min_slice_sample_count=int(slice_cfg.get("min_slice_sample_count", 1)),
        )
        report["slice_report"] = slice_report
        (out_dir / "slice_report.md").write_text(
            render_slice_report_markdown(slice_report, commit_sha=commit_sha, mode=mode),
            encoding="utf-8",
        )
        if enforce_gates and not slice_report["passed"]:
            report["passed"] = False

    (out_dir / "baseline_metrics.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    (out_dir / "summary.md").write_text(_render_markdown_summary(report), encoding="utf-8")
    report["output_dir"] = str(out_dir)
    return report


def run_evaluation(**kwargs: Any) -> Dict[str, Any]:
    return asyncio.run(run_evaluation_async(**kwargs))
