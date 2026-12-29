"""Hypothesis property, traceability, DB-seeding & S1.5 benchmark tests for Estimate Engine [S4.4][G-11]."""

from __future__ import annotations

import json
import os
import statistics
from pathlib import Path
from typing import Any, Dict

import asyncpg
import pytest
from hypothesis import given, settings, strategies as st

from app.decisions.estimator import (
    calculate_itemised_estimate,
    load_labour_paint_rates,
    load_oem_part_prices,
    seed_estimate_tables_to_db,
)
from app.evidence.cost_estimator import estimate_damage_cost

REPO_ROOT = Path(__file__).resolve().parents[2]
ESTIMATE_MANIFEST = REPO_ROOT / "eval" / "datasets" / "estimate" / "manifest.jsonl"

PARTS_4W = ["bumper_front", "bumper_rear", "fender", "door", "hood", "headlamp", "tail_lamp", "windshield", "mirror", "wheel_rim"]
PARTS_2W = ["fuel_tank", "fairing", "fork", "headlamp", "tail_lamp", "mirror", "silencer", "wheel_rim", "fender"]
DAMAGE_TYPES = ["dent", "scratch", "crack", "shatter", "missing_broken"]
SEVERITIES = ["minor", "moderate", "severe"]
CITY_TIERS = ["T1", "T2", "T3"]
WORKSHOPS = ["authorized", "local"]


def test_top_50_indian_models_coverage_and_unique_row_ids() -> None:
    oem = load_oem_part_prices()
    lp = load_labour_paint_rates()

    models_2w = {r["make_model"] for r in oem["rows"] if r["vehicle_type"] == "2W" and r["make_model"] != "Standard Category Baseline"}
    models_4w = {r["make_model"] for r in oem["rows"] if r["vehicle_type"] == "4W" and r["make_model"] != "Standard Category Baseline"}

    assert len(models_2w) >= 25, f"Expected >=25 2W models, got {len(models_2w)}"
    assert len(models_4w) >= 25, f"Expected >=25 4W models, got {len(models_4w)}"
    assert len(models_2w) + len(models_4w) >= 50
    assert len(oem["by_row_id"]) == len(oem["rows"])
    assert len(lp["by_row_id"]) == len(lp["rows"])


@settings(max_examples=80, deadline=None)
@given(
    vt=st.sampled_from(["two_wheeler", "four_wheeler"]),
    part_idx=st.integers(min_value=0, max_value=8),
    dmg_type=st.sampled_from(DAMAGE_TYPES),
    sev_pair=st.sampled_from([("minor", "moderate"), ("moderate", "severe"), ("minor", "severe")]),
    city=st.sampled_from(CITY_TIERS),
    ws=st.sampled_from(WORKSHOPS),
    age=st.floats(min_value=0.0, max_value=15.0, allow_nan=False, allow_infinity=False),
    zero_dep=st.booleans(),
)
def test_property_monotonicity_under_escalated_and_added_damage(
    vt: str,
    part_idx: int,
    dmg_type: str,
    sev_pair: tuple[str, str],
    city: str,
    ws: str,
    age: float,
    zero_dep: bool,
) -> None:
    """Escalating severity or adding another damage NEVER lowers point_inr, max_inr, or net_payable_inr."""
    part = PARTS_2W[part_idx % len(PARTS_2W)] if vt == "two_wheeler" else PARTS_4W[part_idx % len(PARTS_4W)]
    model = "Honda Activa 6G" if vt == "two_wheeler" else "Maruti Suzuki Swift"
    ctx: Dict[str, Any] = {
        "vehicle_type": vt,
        "vehicle_make_model": model,
        "variant": "base",
        "vehicle_age_years": age,
        "city_tier": city,
        "workshop_type": ws,
        "zero_dep": zero_dep,
        "decision": "PASS",
    }
    low_sev, high_sev = sev_pair
    est_low = calculate_itemised_estimate(ctx, [{"part_name": part, "damage_type": dmg_type, "severity": low_sev}])
    est_high = calculate_itemised_estimate(ctx, [{"part_name": part, "damage_type": dmg_type, "severity": high_sev}])

    assert est_high["gross_total_inr"] >= est_low["gross_total_inr"]
    assert est_high["point_inr"] >= est_low["point_inr"]
    assert est_high["max_inr"] >= est_low["max_inr"]
    assert est_high["net_payable_inr"] >= est_low["net_payable_inr"]

    est_added = calculate_itemised_estimate(
        ctx,
        [
            {"part_name": part, "damage_type": dmg_type, "severity": low_sev},
            {"part_name": "mirror", "damage_type": "scratch", "severity": "minor"},
        ],
    )
    assert est_added["gross_total_inr"] >= est_low["gross_total_inr"]
    assert est_added["point_inr"] >= est_low["point_inr"]
    assert est_added["max_inr"] >= est_low["max_inr"]
    assert est_added["net_payable_inr"] >= est_low["net_payable_inr"]


@settings(max_examples=60, deadline=None)
@given(
    vt=st.sampled_from(["two_wheeler", "four_wheeler"]),
    part_idx=st.integers(min_value=0, max_value=8),
    dmg_type=st.sampled_from(DAMAGE_TYPES),
    sev=st.sampled_from(SEVERITIES),
    city=st.sampled_from(CITY_TIERS),
    ws=st.sampled_from(WORKSHOPS),
    age_pair=st.tuples(st.floats(0.0, 15.0, allow_nan=False), st.floats(0.0, 15.0, allow_nan=False)).map(lambda p: (min(p), max(p))),
)
def test_property_depreciation_never_raises_net_payable(
    vt: str,
    part_idx: int,
    dmg_type: str,
    sev: str,
    city: str,
    ws: str,
    age_pair: tuple[float, float],
) -> None:
    """Enabling depreciation or increasing vehicle age NEVER raises net_payable_inr or net_band_high_inr."""
    part = PARTS_2W[part_idx % len(PARTS_2W)] if vt == "two_wheeler" else PARTS_4W[part_idx % len(PARTS_4W)]
    model = "Bajaj Pulsar 150" if vt == "two_wheeler" else "Hyundai Creta"
    young, old = age_pair
    det = [{"part_name": part, "damage_type": dmg_type, "severity": sev}]

    base_ctx = {
        "vehicle_type": vt,
        "vehicle_make_model": model,
        "variant": "top",
        "city_tier": city,
        "workshop_type": ws,
        "decision": "PASS",
    }
    est_zero_dep = calculate_itemised_estimate({**base_ctx, "vehicle_age_years": old, "zero_dep": True}, det)
    est_with_dep = calculate_itemised_estimate({**base_ctx, "vehicle_age_years": old, "zero_dep": False}, det)
    assert est_with_dep["net_payable_inr"] <= est_zero_dep["net_payable_inr"]
    assert est_with_dep["net_band_high_inr"] <= est_zero_dep["net_band_high_inr"]

    est_young = calculate_itemised_estimate({**base_ctx, "vehicle_age_years": young, "zero_dep": False}, det)
    est_old = calculate_itemised_estimate({**base_ctx, "vehicle_age_years": old, "zero_dep": False}, det)
    assert est_old["net_payable_inr"] <= est_young["net_payable_inr"]
    assert est_old["net_band_high_inr"] <= est_young["net_band_high_inr"]


def test_missing_context_widens_estimate_band_and_explains_reasons() -> None:
    damages = [{"part_name": "bumper_front", "damage_type": "dent", "severity": "severe"}]
    known = calculate_itemised_estimate(
        {
            "vehicle_type": "four_wheeler",
            "vehicle_make_model": "Tata Nexon",
            "variant": "XZ+",
            "vehicle_year": 2024,
            "city_tier": "T1",
            "workshop_type": "authorized",
            "zero_dep": False,
            "decision": "PASS",
        },
        damages,
    )
    missing = calculate_itemised_estimate(
        {
            "vehicle_type": "four_wheeler",
            "vehicle_make_model": "Tata Nexon",
            "decision": "PASS",
        },
        damages,
    )
    known_width = known["max_inr"] - known["min_inr"]
    missing_width = missing["max_inr"] - missing["min_inr"]
    assert missing_width > known_width
    assert missing["uncertainty_spread_pct"] > known["uncertainty_spread_pct"]
    assert len(missing["widening_reasons"]) >= 4


def test_s1_5_benchmark_under_50k_mape_and_100pct_traceability() -> None:
    oem_ids = set(load_oem_part_prices()["by_row_id"].keys())
    lp_ids = set(load_labour_paint_rates()["by_row_id"].keys())

    items = [json.loads(line) for line in ESTIMATE_MANIFEST.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(items) >= 10

    under_50k_apes = []
    all_apes = []
    for item in items:
        est = estimate_damage_cost(
            damages=item["detected_damages_seed"],
            decision="PASS",
            vehicle_make_model=item["vehicle_make_model"],
            claimed_vehicle_type=item["vehicle_type"],
            city_tier=item["city_tier"],
        )
        assert est["line_items"], f"No line items emitted for {item['id']}"
        for li in est["line_items"]:
            assert li["price_row_id"] in oem_ids, f"Untraceable price_row_id {li['price_row_id']}"
            assert li["rate_row_id"] in lp_ids, f"Untraceable rate_row_id {li['rate_row_id']}"
            assert li["price_source"]
            assert li["rate_version"]

        ape = abs(est["point_inr"] - item["approved_total_inr"]) / max(1, item["approved_total_inr"])
        all_apes.append(ape)
        if item["amount_band"] == "under_50000":
            under_50k_apes.append(ape)

    med_under_50k = statistics.median(under_50k_apes)
    within_25 = sum(1 for a in all_apes if a <= 0.25) / len(all_apes)
    assert med_under_50k <= 0.20, f"Expected <50k median APE <= 0.20, got {med_under_50k:.4f}"
    assert within_25 >= 0.70, f"Expected within_25pct >= 0.70, got {within_25:.4f}"


@pytest.mark.asyncio
async def test_seed_estimate_tables_to_postgres() -> None:
    dsn = os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not dsn:
        pytest.skip("No Postgres DSN configured.")
    conn = await asyncpg.connect(dsn)
    try:
        counts = await seed_estimate_tables_to_db(conn)
        assert counts["oem_part_prices"] >= 700
        assert counts["labour_paint_rates"] >= 200
        assert counts["depreciation_rules"] >= 10
        row_cnt = await conn.fetchval("SELECT COUNT(*) FROM estimate_oem_part_prices")
        assert row_cnt == counts["oem_part_prices"]
    finally:
        await conn.close()
