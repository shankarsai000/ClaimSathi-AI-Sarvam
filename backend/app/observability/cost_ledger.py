"""Per-Claim Cost Ledger Persistence & Org-Scoped Aggregation [S2.10][G-17].

Pricing baseline aligns with `eval/harness/provider_pricing.yaml` (FX: 1 USD = 85.0 INR).
Uses exact `Decimal` arithmetic quantized to 6 decimal places matching PostgreSQL `NUMERIC(12,6)`.
"""

from __future__ import annotations

import logging
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional
from uuid import uuid4

from .metrics import record_cost_metric
from .tracing import get_current_trace_id

logger = logging.getLogger("claimsathi.observability.cost_ledger")

FX_USD_TO_INR = Decimal("85.0")
_QUANT = Decimal("0.000001")

VALID_COST_STAGES = frozenset(
    {
        "stt",
        "llm_slots",
        "tts",
        "vision_worker",
        "storage",
        "sms_whatsapp",
        "digilocker",
    }
)

# Unit costs in INR (TBD — verify exact contractual rates with Sarvam AI)
# Units convention:
# - stt: audio seconds (sarvam-saaras-v4: TBD)
# - llm_slots: total tokens (sarvam-105b / sarvam-105b-conversations: TBD)
# - tts: characters (sarvam-bulbul-v4-flash: TBD)
# - vision_worker: inference job ($0.0025/job = ₹0.2125/job)
# - storage: bytes stored (₹0.000002 per KB ≈ ₹0.000000002/byte)
# - sms_whatsapp: template message (₹0.55/msg indicative India WhatsApp utility rate)
# - digilocker: verification pull (₹1.50/pull indicative)
DEFAULT_STAGE_PRICING_INR: Dict[tuple[str, str], Decimal] = {
    ("stt", "sarvam-saaras-v4"): Decimal("0.017000"),
    ("stt", "saaras:v4"): Decimal("0.017000"),
    ("stt", "sarvam"): Decimal("0.017000"),
    ("stt", "local-deterministic"): Decimal("0.000000"),
    ("llm_slots", "sarvam-105b"): Decimal("0.000021"),
    ("llm_slots", "sarvam-105b-conversations"): Decimal("0.000021"),
    ("llm_slots", "sarvam"): Decimal("0.000021"),
    ("llm_slots", "local-deterministic"): Decimal("0.000000"),
    ("tts", "sarvam-bulbul-v4-flash"): Decimal("0.001275"),
    ("tts", "bulbul:v4-flash"): Decimal("0.001275"),
    ("tts", "sarvam"): Decimal("0.001275"),
    ("tts", "local-deterministic"): Decimal("0.000000"),
    ("vision_worker", "sarvam-doc-ai"): Decimal("0.000000"),  # TBD — verify with Sarvam AI
    ("vision_worker", "local-vision-cpu"): Decimal("0.212500"),
    ("storage", "s3-worm-ap-south-1"): Decimal("0.000002"),
    ("sms_whatsapp", "whatsapp-utility"): Decimal("0.550000"),
    ("digilocker", "digilocker-api"): Decimal("1.500000"),
}

_FALLBACK_STAGE_UNIT_COST_INR: Dict[str, Decimal] = {
    "stt": Decimal("0.017000"),
    "llm_slots": Decimal("0.000021"),
    "tts": Decimal("0.001275"),
    "vision_worker": Decimal("0.212500"),
    "storage": Decimal("0.000002"),
    "sms_whatsapp": Decimal("0.550000"),
    "digilocker": Decimal("1.500000"),
}


def _to_decimal(val: Any) -> Decimal:
    if isinstance(val, Decimal):
        return val.quantize(_QUANT, rounding=ROUND_HALF_UP)
    return Decimal(str(val)).quantize(_QUANT, rounding=ROUND_HALF_UP)


def resolve_unit_cost_inr(stage: str, provider: str) -> Decimal:
    """Resolve indicative INR unit cost for `(stage, provider)` from the pricing catalog."""
    norm_stage = (stage or "").strip().lower()
    norm_provider = (provider or "").strip().lower()
    exact = DEFAULT_STAGE_PRICING_INR.get((norm_stage, norm_provider))
    if exact is not None:
        return exact
    for (st, prov), rate in DEFAULT_STAGE_PRICING_INR.items():
        if st == norm_stage and prov in norm_provider:
            return rate
    return _FALLBACK_STAGE_UNIT_COST_INR.get(norm_stage, Decimal("0.000000"))


async def record_cost_entry(
    *,
    organisation_id: str,
    claim_id: Optional[str],
    stage: str,
    provider: str,
    model: str,
    units: float,
    unit_cost_inr: Optional[Decimal | float | str] = None,
    total_cost_inr: Optional[Decimal | float | str] = None,
    trace_id: Optional[str] = None,
    raise_on_error: bool = False,
) -> Optional[Dict[str, Any]]:
    """Persist one metered cost line item in `claim_cost_ledger` and update Prometheus counter."""
    from ..database import get_db_tx

    norm_stage = (stage or "").strip().lower()
    if norm_stage not in VALID_COST_STAGES:
        raise ValueError(f"Unsupported cost ledger stage '{stage}'. Allowed: {sorted(VALID_COST_STAGES)}")

    safe_units = max(0.0, float(units))
    eff_unit_cost = (
        _to_decimal(unit_cost_inr)
        if unit_cost_inr is not None
        else resolve_unit_cost_inr(norm_stage, provider)
    )
    eff_total_cost = (
        _to_decimal(total_cost_inr)
        if total_cost_inr is not None
        else (eff_unit_cost * Decimal(str(safe_units))).quantize(_QUANT, rounding=ROUND_HALF_UP)
    )
    eff_trace_id = trace_id or get_current_trace_id()
    entry_id = f"COST-{uuid4().hex[:12].upper()}"
    eff_org = (organisation_id or "ORG-DEFAULT").strip()

    try:
        async with get_db_tx(org_id=eff_org, role="system", enforce_app_role=False) as conn:
            safe_claim_id: Optional[str] = claim_id
            if safe_claim_id:
                exists = await conn.fetchval("SELECT 1 FROM claims WHERE id = $1", safe_claim_id)
                if not exists:
                    safe_claim_id = None
            row = await conn.fetchrow(
                """
                INSERT INTO claim_cost_ledger (
                    entry_id, organisation_id, claim_id, stage, provider, model,
                    units, unit_cost_inr, total_cost_inr, trace_id
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                RETURNING entry_id, organisation_id, claim_id, stage, provider, model,
                          units, unit_cost_inr, total_cost_inr, trace_id, recorded_at
                """,
                entry_id,
                eff_org,
                safe_claim_id,
                norm_stage,
                str(provider),
                str(model),
                safe_units,
                eff_unit_cost,
                eff_total_cost,
                eff_trace_id,
            )
    except Exception as exc:
        logger.warning(
            "Failed to record cost ledger entry (stage=%s, provider=%s): %s",
            norm_stage,
            provider,
            type(exc).__name__,
        )
        if raise_on_error:
            raise
        return None

    record_cost_metric(norm_stage, provider, float(eff_total_cost))
    assert row is not None
    return {
        "entry_id": row["entry_id"],
        "organisation_id": row["organisation_id"],
        "claim_id": row["claim_id"],
        "stage": row["stage"],
        "provider": row["provider"],
        "model": row["model"],
        "units": float(row["units"]),
        "unit_cost_inr": float(row["unit_cost_inr"]),
        "total_cost_inr": float(row["total_cost_inr"]),
        "trace_id": row["trace_id"],
        "recorded_at": row["recorded_at"].isoformat() if row["recorded_at"] else None,
    }


async def get_org_cost_metrics(
    *,
    org_id: str,
    actor_id: str,
    actor_role: str,
    claim_id: Optional[str] = None,
    days: int = 30,
    limit_recent: int = 50,
) -> Dict[str, Any]:
    """Return RLS-isolated per-claim and per-stage INR cost dashboard metrics."""
    from ..database import get_db_tx

    window_days = max(1, min(365, int(days)))
    safe_limit = max(1, min(200, int(limit_recent)))

    async with get_db_tx(
        customer_id=actor_id,
        org_id=org_id,
        role=actor_role,
        enforce_app_role=True,
    ) as conn:
        if claim_id:
            rows = await conn.fetch(
                """
                SELECT entry_id, organisation_id, claim_id, stage, provider, model,
                       units, unit_cost_inr, total_cost_inr, trace_id, recorded_at
                FROM claim_cost_ledger
                WHERE recorded_at >= NOW() - make_interval(days => $1)
                  AND claim_id = $2
                ORDER BY recorded_at DESC
                """,
                window_days,
                claim_id,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT entry_id, organisation_id, claim_id, stage, provider, model,
                       units, unit_cost_inr, total_cost_inr, trace_id, recorded_at
                FROM claim_cost_ledger
                WHERE recorded_at >= NOW() - make_interval(days => $1)
                ORDER BY recorded_at DESC
                """,
                window_days,
            )

    total_cost = Decimal("0.000000")
    by_stage: Dict[str, Dict[str, Any]] = {}
    by_claim: Dict[str, Dict[str, Any]] = {}
    recent_entries: List[Dict[str, Any]] = []

    for idx, row in enumerate(rows):
        entry_cost = _to_decimal(row["total_cost_inr"])
        total_cost += entry_cost
        st = str(row["stage"])
        cid = row["claim_id"] or "UNASSIGNED"
        tid = row["trace_id"]

        st_bucket = by_stage.setdefault(
            st,
            {"stage": st, "total_cost_inr": Decimal("0.000000"), "entries": 0, "units": 0.0},
        )
        st_bucket["total_cost_inr"] += entry_cost
        st_bucket["entries"] += 1
        st_bucket["units"] += float(row["units"])

        cl_bucket = by_claim.setdefault(
            cid,
            {
                "claim_id": row["claim_id"],
                "total_cost_inr": Decimal("0.000000"),
                "entries": 0,
                "stages": {},
                "trace_ids": [],
            },
        )
        cl_bucket["total_cost_inr"] += entry_cost
        cl_bucket["entries"] += 1
        prev_stage_cost = cl_bucket["stages"].get(st, Decimal("0.000000"))
        cl_bucket["stages"][st] = prev_stage_cost + entry_cost
        if tid and tid not in cl_bucket["trace_ids"]:
            cl_bucket["trace_ids"].append(tid)

        if idx < safe_limit:
            recent_entries.append(
                {
                    "entry_id": row["entry_id"],
                    "organisation_id": row["organisation_id"],
                    "claim_id": row["claim_id"],
                    "stage": st,
                    "provider": row["provider"],
                    "model": row["model"],
                    "units": float(row["units"]),
                    "unit_cost_inr": float(row["unit_cost_inr"]),
                    "total_cost_inr": float(entry_cost),
                    "trace_id": tid,
                    "recorded_at": row["recorded_at"].isoformat() if row["recorded_at"] else None,
                }
            )

    metered_claim_ids = [cid for cid in by_claim if cid != "UNASSIGNED"]
    claims_metered = len(metered_claim_ids)
    avg_cost = (
        (total_cost / Decimal(claims_metered)).quantize(_QUANT, rounding=ROUND_HALF_UP)
        if claims_metered > 0
        else Decimal("0.000000")
    )

    by_stage_out = {
        k: {
            "stage": v["stage"],
            "total_cost_inr": float(v["total_cost_inr"].quantize(_QUANT, rounding=ROUND_HALF_UP)),
            "entries": v["entries"],
            "units": round(v["units"], 4),
        }
        for k, v in sorted(by_stage.items())
    }

    by_claim_out = [
        {
            "claim_id": v["claim_id"],
            "total_cost_inr": float(v["total_cost_inr"].quantize(_QUANT, rounding=ROUND_HALF_UP)),
            "entries": v["entries"],
            "stages": {
                sk: float(sv.quantize(_QUANT, rounding=ROUND_HALF_UP))
                for sk, sv in sorted(v["stages"].items())
            },
            "trace_ids": v["trace_ids"],
        }
        for v in sorted(by_claim.values(), key=lambda x: x["total_cost_inr"], reverse=True)
    ]

    return {
        "organisation_id": org_id,
        "window_days": window_days,
        "total_cost_inr": float(total_cost.quantize(_QUANT, rounding=ROUND_HALF_UP)),
        "total_entries": len(rows),
        "claims_metered": claims_metered,
        "average_cost_per_claim_inr": float(avg_cost),
        "by_stage": by_stage_out,
        "by_claim": by_claim_out,
        "recent_entries": recent_entries,
    }
