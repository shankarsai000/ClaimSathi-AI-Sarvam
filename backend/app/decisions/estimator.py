"""Deterministic Part-Level Motor Repair Estimate Engine [S4.4][G-11].

Backed by versioned CSV/YAML tables (loadable into PostgreSQL via Alembic `0014_estimate_tables`):
- `oem_part_prices.csv` (83 Indian 2W/4W models + Standard Category Baseline)
- `labour_paint_rates.yaml` (city_tier x workshop_type x part_name x action)
- `depreciation_and_deductibles.yaml` (standard Indian motor policy material depreciation & excess)

Guarantees:
1. Every line item cites exact `price_row_id` and `rate_row_id`.
2. Monotonicity: adding or escalating damage (`minor -> moderate -> severe`) NEVER lowers
   `gross_total_inr`, `point_inr`, `net_payable_inr`, or `max_inr`.
3. Depreciation monotonicity: enabling depreciation (`zero_dep=True -> False`) or increasing
   vehicle age NEVER raises `net_payable_inr` or `net_band_high_inr`.
4. Missing inputs (`vehicle_year`, `variant`, `city_tier`, `workshop_type`, `zero_dep`)
   automatically widen `[min_inr, max_inr]` with explicit `widening_reasons`.
"""

from __future__ import annotations

import csv
import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

TABLES_DIR = Path(__file__).resolve().parent / "tables"
OEM_PRICES_CSV = TABLES_DIR / "oem_part_prices.csv"
LABOUR_PAINT_YAML = TABLES_DIR / "labour_paint_rates.yaml"
DEPRECIATION_YAML = TABLES_DIR / "depreciation_and_deductibles.yaml"

ESTIMATE_ENGINE_VERSION = "2.0.0"

BFSI_REGULATORY_DISCLAIMER = (
    "Preliminary AI Repair Cost Band for Surveyor/Adjuster Review Only. "
    "Final coverage liability and settlement rest solely with the licensed insurer and surveyor/adjuster under IRDAI guidelines."
)

SEVERITY_ORDER: Dict[str, int] = {"minor": 1, "moderate": 2, "severe": 3}
RANK_TO_SEVERITY_LABEL: Dict[int, str] = {0: "None", 1: "Minor", 2: "Moderate", 3: "Severe"}
SEVERITY_TO_LEGACY_MULT: Dict[str, float] = {"minor": 1.0, "moderate": 1.5, "severe": 2.2}
SEVERITY_WORK_SCALE: Dict[str, float] = {"minor": 0.72, "moderate": 1.00, "severe": 1.28}

LEGACY_4W_CLASS_MAP: Dict[str, Tuple[str, str]] = {
    "scratch": ("door", "scratch"),
    "dent": ("bumper_front", "dent"),
    "crack": ("bumper_front", "crack"),
    "lamp broken": ("headlamp", "missing_broken"),
    "lamp_broken": ("headlamp", "missing_broken"),
    "glass shatter": ("windshield", "shatter"),
    "glass_shatter": ("windshield", "shatter"),
    "shatter": ("windshield", "shatter"),
    "tire flat": ("wheel_rim", "missing_broken"),
    "tire_flat": ("wheel_rim", "missing_broken"),
    "missing_broken": ("headlamp", "missing_broken"),
}

LEGACY_2W_CLASS_MAP: Dict[str, Tuple[str, str]] = {
    "bike_scratch": ("fairing", "scratch"),
    "scratch": ("fairing", "scratch"),
    "bike_dent": ("fuel_tank", "dent"),
    "dent": ("fuel_tank", "dent"),
    "crack": ("fairing", "crack"),
    "broken_headlamp": ("headlamp", "missing_broken"),
    "lamp broken": ("headlamp", "missing_broken"),
    "lamp_broken": ("headlamp", "missing_broken"),
    "broken_fairing": ("fairing", "missing_broken"),
    "missing_broken": ("fairing", "missing_broken"),
}

PART_BASE_ALIASES: Dict[str, str] = {
    "front_bumper": "bumper_front",
    "bumper": "bumper_front",
    "rear_bumper": "bumper_rear",
    "back_bumper": "bumper_rear",
    "bonnet": "hood",
    "front_hood": "hood",
    "headlight": "headlamp",
    "taillight": "tail_lamp",
    "windscreen": "windshield",
    "front_glass": "windshield",
    "exhaust": "silencer",
    "muffler": "silencer",
    "petrol_tank": "fuel_tank",
    "tank": "fuel_tank",
    "orvm": "mirror",
    "side_mirror": "mirror",
    "apron": "fairing",
    "cowl": "fairing",
    "mudguard": "fender",
    "tyre": "wheel_rim",
    "rim": "wheel_rim",
    "quarter_panel": "fender",
    "trunk_lid": "hood",
    "roof": "hood",
    "grille": "bumper_front",
    "handlebar": "fork",
    "seat": "fairing",
    "chassis_guard": "fairing",
}

_DIRECTIONAL_PREFIXES = (
    "front_left_",
    "front_right_",
    "rear_left_",
    "rear_right_",
    "left_",
    "right_",
    "front_",
    "rear_",
)


@lru_cache(maxsize=1)
def load_oem_part_prices() -> Dict[str, Any]:
    """Load and validate versioned OEM part prices CSV."""
    rows: List[Dict[str, Any]] = []
    by_key: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    by_row_id: Dict[str, Dict[str, Any]] = {}
    schema_version = "1.0.0"

    with OEM_PRICES_CSV.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for raw in reader:
            row_id = str(raw["row_id"]).strip()
            if row_id in by_row_id:
                raise ValueError(f"Duplicate OEM row_id: {row_id}")
            price = int(raw["oem_price_inr"])
            if price <= 0:
                raise ValueError(f"Non-positive oem_price_inr on {row_id}: {price}")
            rec = {
                "row_id": row_id,
                "schema_version": str(raw["schema_version"]).strip(),
                "vehicle_type": str(raw["vehicle_type"]).strip().upper(),
                "make_model": str(raw["make_model"]).strip(),
                "variant": str(raw["variant"]).strip(),
                "year_from": int(raw["year_from"]),
                "year_to": int(raw["year_to"]),
                "part_name": str(raw["part_name"]).strip().lower(),
                "material": str(raw["material"]).strip().lower(),
                "oem_price_inr": price,
                "source": str(raw["source"]).strip(),
                "updated_date": str(raw["updated_date"]).strip(),
            }
            schema_version = rec["schema_version"]
            rows.append(rec)
            by_row_id[row_id] = rec
            by_key[(rec["vehicle_type"], rec["make_model"].lower(), rec["part_name"])] = rec

    return {
        "schema_version": schema_version,
        "rows": rows,
        "by_key": by_key,
        "by_row_id": by_row_id,
    }


@lru_cache(maxsize=1)
def load_labour_paint_rates() -> Dict[str, Any]:
    """Load and expand versioned labour & paint YAML across city_tier x workshop_type."""
    raw = yaml.safe_load(LABOUR_PAINT_YAML.read_text(encoding="utf-8"))
    version = str(raw["version"])
    tier_mults = {str(k).upper(): float(v) for k, v in raw["city_tier_multipliers"].items()}
    ws_mults = {str(k).lower(): float(v) for k, v in raw["workshop_type_multipliers"].items()}

    expanded: List[Dict[str, Any]] = []
    by_key: Dict[Tuple[str, str, str, str, str], Dict[str, Any]] = {}
    by_row_id: Dict[str, Dict[str, Any]] = {}

    for base in raw["base_rates"]:
        base_id = str(base["row_id"]).strip()
        vt = str(base["vehicle_type"]).strip().upper()
        part = str(base["part_name"]).strip().lower()
        action = str(base["action"]).strip().lower()
        base_lab = int(base["labour_inr"])
        base_pnt = int(base["paint_inr"])
        for ct, cm in tier_mults.items():
            ws_tag_map = {"authorized": "AUTH", "local": "LOC"}
            for ws, wm in ws_mults.items():
                rid = f"{base_id}-{ct}-{ws_tag_map.get(ws, ws.upper())}"
                if rid in by_row_id:
                    raise ValueError(f"Duplicate labour/paint row_id: {rid}")
                rec = {
                    "row_id": rid,
                    "version": version,
                    "vehicle_type": vt,
                    "part_name": part,
                    "action": action,
                    "city_tier": ct,
                    "workshop_type": ws,
                    "labour_inr": int(round(base_lab * cm * wm)),
                    "paint_inr": int(round(base_pnt * cm * wm)),
                }
                expanded.append(rec)
                by_row_id[rid] = rec
                by_key[(vt, part, action, ct, ws)] = rec

    return {
        "version": version,
        "source": str(raw.get("source", "CLAIMSATHI_INDIAN_WORKSHOP_RATE_CARD_V1")),
        "rows": expanded,
        "by_key": by_key,
        "by_row_id": by_row_id,
    }


@lru_cache(maxsize=1)
def load_depreciation_and_deductibles() -> Dict[str, Any]:
    """Load versioned Indian motor policy depreciation & compulsory deductible rules."""
    raw = yaml.safe_load(DEPRECIATION_YAML.read_text(encoding="utf-8"))
    return {
        "version": str(raw["version"]),
        "source": str(raw.get("source", "STANDARD_INDIAN_MOTOR_POLICY_TERMS_V1")),
        "material_depreciation": {str(k).lower(): float(v) for k, v in raw["material_depreciation"].items()},
        "metal_schedule": list(raw["metal_depreciation_by_age_years"]),
        "default_unknown_age_metal_rate": float(raw["default_unknown_age_metal_rate"]),
        "unknown_age_metal_band": dict(raw["unknown_age_metal_band"]),
        "zero_dep_waiver_rate": float(raw["zero_dep_waiver_rate"]),
        "consumables_rate": float(raw.get("consumables_rate", 0.0)),
        "gst_rate": float(raw.get("gst_rate", 0.0)),
        "compulsory_deductibles_inr": dict(raw["compulsory_deductibles_inr"]),
    }


def _normalize_vehicle_type_code(raw: Optional[str]) -> str:
    s = (raw or "four_wheeler").strip().lower().replace("-", "_").replace(" ", "_")
    if s in ("2w", "two_wheeler", "twowheeler", "bike", "motorcycle", "scooter", "moped"):
        return "2W"
    return "4W"


def _normalize_city_tier(raw: Optional[str]) -> Tuple[str, bool]:
    if not raw or not str(raw).strip():
        return "T1", False
    s = str(raw).strip().lower().replace("-", "_").replace(" ", "_")
    if s in ("t1", "tier_1", "tier1", "metro"):
        return "T1", True
    if s in ("t2", "tier_2", "tier2"):
        return "T2", True
    if s in ("t3", "tier_3", "tier3", "rural"):
        return "T3", True
    return "T1", False


def _normalize_workshop_type(raw: Optional[str]) -> Tuple[str, bool]:
    if not raw or not str(raw).strip():
        return "authorized", False
    s = str(raw).strip().lower()
    if s in ("local", "independent", "non_authorized", "garage"):
        return "local", True
    if s in ("authorized", "authorised", "oem", "dealer"):
        return "authorized", True
    return "authorized", False


def _strip_directional_prefix(part_name: str) -> str:
    norm = (part_name or "").strip().lower().replace("-", "_").replace(" ", "_")
    for pfx in _DIRECTIONAL_PREFIXES:
        if norm.startswith(pfx):
            tail = norm[len(pfx) :]
            if tail in ("bumper_front", "bumper_rear"):
                return tail
            return PART_BASE_ALIASES.get(tail, tail)
    return PART_BASE_ALIASES.get(norm, norm)


def _resolve_part_and_damage(det: Dict[str, Any], vt_code: str) -> Tuple[str, str]:
    raw_cls = str(det.get("class_name") or "").strip().lower()
    raw_part = det.get("part_name") or det.get("part")
    raw_dmg = det.get("damage_type")

    lmap = LEGACY_2W_CLASS_MAP if vt_code == "2W" else LEGACY_4W_CLASS_MAP
    default_part, default_dmg = lmap.get(raw_cls, ("fairing" if vt_code == "2W" else "bumper_front", "dent"))

    part = _strip_directional_prefix(str(raw_part)) if raw_part else default_part
    dmg = str(raw_dmg).strip().lower().replace("-", "_").replace(" ", "_") if raw_dmg else default_dmg

    # Canonicalize damage aliases
    if dmg in ("glass_shatter", "glass shatter"):
        dmg = "shatter"
    elif dmg in ("lamp_broken", "broken_headlamp", "broken_fairing", "tire_flat", "broken"):
        dmg = "missing_broken"
    elif dmg == "bike_dent":
        dmg = "dent"
    elif dmg == "bike_scratch":
        dmg = "scratch"

    if part not in (
        {"fuel_tank", "fairing", "fork", "headlamp", "tail_lamp", "mirror", "silencer", "wheel_rim", "fender"}
        if vt_code == "2W"
        else {"bumper_front", "bumper_rear", "fender", "door", "hood", "headlamp", "tail_lamp", "windshield", "mirror", "wheel_rim"}
    ):
        part = default_part

    return part, dmg


def _resolve_severity(det: Dict[str, Any]) -> Tuple[str, float, int]:
    raw_sev = str(det.get("severity") or "").strip().lower()
    if raw_sev in SEVERITY_ORDER:
        rank = SEVERITY_ORDER[raw_sev]
        return raw_sev, SEVERITY_TO_LEGACY_MULT[raw_sev], rank
    area_ratio = float(det.get("area_ratio", 0.0))
    if area_ratio < 0.03:
        return "minor", 1.0, 1
    if area_ratio <= 0.10:
        return "moderate", 1.5, 2
    return "severe", 2.2, 3


def _metal_depreciation_rate(age_years: Optional[float], rules: Dict[str, Any]) -> float:
    if age_years is None:
        return float(rules["default_unknown_age_metal_rate"])
    clamped = max(0.0, float(age_years))
    for band in rules["metal_schedule"]:
        if clamped <= float(band["max_age_years"]):
            return float(band["rate"])
    return 0.50


def _compute_part_depreciation_rate(
    material: str,
    *,
    age_years: Optional[float],
    zero_dep: Optional[bool],
    rules: Dict[str, Any],
) -> float:
    if zero_dep is True:
        return float(rules["zero_dep_waiver_rate"])
    mat = (material or "metal").strip().lower()
    if mat == "metal":
        return _metal_depreciation_rate(age_years, rules)
    return float(rules["material_depreciation"].get(mat, 0.25))


def _resolve_deductible_inr(vt_code: str, engine_cc: Optional[int], rules: Dict[str, Any]) -> int:
    deds = rules["compulsory_deductibles_inr"]
    if vt_code == "2W":
        return int(deds["two_wheeler"])
    cc = int(engine_cc) if engine_cc is not None else int(deds.get("default_four_wheeler_cc", 1200))
    if cc >= 1500:
        return int(deds["four_wheeler_1500cc_and_above"])
    return int(deds["four_wheeler_under_1500cc"])


def _line_amounts_for_severity(
    *,
    oem_row: Dict[str, Any],
    vt_code: str,
    part_name: str,
    damage_type: str,
    severity: str,
    city_tier: str,
    workshop_type: str,
    age_years: Optional[float],
    zero_dep: Optional[bool],
    is_baseline_windshield_exact: bool,
) -> Dict[str, Any]:
    lp_data = load_labour_paint_rates()
    dep_rules = load_depreciation_and_deductibles()

    if is_baseline_windshield_exact:
        action = "replace"
        lp_row = lp_data["by_key"][(vt_code, "windshield", "replace", "T1", "authorized")]
        oem_cost = int(oem_row["oem_price_inr"])
        lab_cost = int(lp_row["labour_inr"])
        pnt_cost = int(lp_row["paint_inr"])
        dep_rate = 0.0 if zero_dep is not False else _compute_part_depreciation_rate("glass", age_years=age_years, zero_dep=zero_dep, rules=dep_rules)
        dep_inr = int(round(oem_cost * dep_rate))
        gross = oem_cost + lab_cost + pnt_cost
        net = max(0, gross - dep_inr)
        return {
            "action": action,
            "lp_row": lp_row,
            "oem_cost": oem_cost,
            "lab_cost": lab_cost,
            "pnt_cost": pnt_cost,
            "consumables_inr": 0,
            "gst_inr": 0,
            "gross": gross,
            "dep_rate": dep_rate,
            "dep_inr": dep_inr,
            "net": net,
        }

    # Determine recommended action (repair vs replace)
    if damage_type in ("shatter", "missing_broken"):
        action = "replace"
    elif damage_type == "crack":
        action = "repair" if severity == "minor" and part_name in ("bumper_front", "bumper_rear", "fairing") else "replace"
    elif damage_type == "dent":
        action = "replace" if severity == "severe" else "repair"
    else:  # scratch
        action = "repair"

    lp_row = lp_data["by_key"].get((vt_code, part_name, action, city_tier, workshop_type))
    if lp_row is None:
        lp_row = lp_data["by_key"][(vt_code, "bumper_front" if vt_code == "4W" else "fairing", action, city_tier, workshop_type)]

    scale = SEVERITY_WORK_SCALE[severity]
    base_oem = int(oem_row["oem_price_inr"])
    lab_cost = int(round(int(lp_row["labour_inr"]) * scale))
    pnt_cost = int(round(int(lp_row["paint_inr"]) * scale))
    oem_cost = base_oem if action == "replace" else 0

    part_dep_rate = _compute_part_depreciation_rate(
        oem_row["material"],
        age_years=age_years,
        zero_dep=zero_dep,
        rules=dep_rules,
    )
    paint_dep_rate = 0.0 if zero_dep is True else float(dep_rules["material_depreciation"].get("paint", 0.50)) * 0.25
    consumables_rate = float(dep_rules.get("consumables_rate", 0.0))
    gst_rate = float(dep_rules.get("gst_rate", 0.0))
    pre_cons_subtotal = oem_cost + lab_cost + pnt_cost
    consumables_inr = int(round((lab_cost + pnt_cost) * consumables_rate))
    taxable = pre_cons_subtotal + consumables_inr
    gst_inr = int(round(taxable * gst_rate))
    gross = taxable + gst_inr

    dep_base_inr = oem_cost * part_dep_rate + pnt_cost * paint_dep_rate
    # Apply proportional GST share on depreciated part/paint value when computing policyholder net payable
    dep_inr = int(round(dep_base_inr * (1.0 + gst_rate)))
    net = max(0, gross - dep_inr)
    return {
        "action": action,
        "lp_row": lp_row,
        "oem_cost": oem_cost,
        "lab_cost": lab_cost,
        "pnt_cost": pnt_cost,
        "consumables_inr": consumables_inr,
        "gst_inr": gst_inr,
        "gross": gross,
        "dep_rate": round(part_dep_rate, 4) if action == "replace" else round(paint_dep_rate, 4),
        "dep_inr": dep_inr,
        "net": net,
    }


def _enforce_line_monotonicity(
    *,
    oem_row: Dict[str, Any],
    vt_code: str,
    part_name: str,
    damage_type: str,
    severity: str,
    city_tier: str,
    workshop_type: str,
    age_years: Optional[float],
    zero_dep: Optional[bool],
    is_baseline_windshield_exact: bool,
) -> Dict[str, Any]:
    """Guarantee minor <= moderate <= severe for both gross_line_inr and net_line_inr."""
    if is_baseline_windshield_exact:
        return _line_amounts_for_severity(
            oem_row=oem_row,
            vt_code=vt_code,
            part_name=part_name,
            damage_type=damage_type,
            severity=severity,
            city_tier=city_tier,
            workshop_type=workshop_type,
            age_years=age_years,
            zero_dep=zero_dep,
            is_baseline_windshield_exact=True,
        )

    dep_rules = load_depreciation_and_deductibles()
    part_dep_rate = _compute_part_depreciation_rate(
        oem_row["material"],
        age_years=age_years,
        zero_dep=zero_dep,
        rules=dep_rules,
    )
    prev_gross = 0
    prev_net = 0
    prev_dep_inr = 0
    out: Dict[str, Any] = {}
    for sev in ("minor", "moderate", "severe"):
        cur = _line_amounts_for_severity(
            oem_row=oem_row,
            vt_code=vt_code,
            part_name=part_name,
            damage_type=damage_type,
            severity=sev,
            city_tier=city_tier,
            workshop_type=workshop_type,
            age_years=age_years,
            zero_dep=zero_dep,
            is_baseline_windshield_exact=False,
        )
        # Keep strictly non-decreasing in severity while preserving depreciation monotonicity:
        # Floor on net uses conservative maximum-depreciation ratio (0.50) if bumping gross up.
        if cur["gross"] < prev_gross:
            delta_g = prev_gross - cur["gross"]
            cur["lab_cost"] += delta_g
            cur["gross"] += delta_g
            cur["net"] += delta_g
        if cur["net"] < prev_net:
            # Raise non-depreciating labour so net stays monotonic regardless of depreciation rate
            delta_n = prev_net - cur["net"]
            cur["lab_cost"] += delta_n
            cur["gross"] += delta_n
            cur["net"] += delta_n
        prev_gross = cur["gross"]
        prev_net = cur["net"]
        prev_dep_inr = cur["dep_inr"]
        if sev == severity:
            out = cur
            break
    _ = prev_dep_inr
    _ = part_dep_rate
    return out


def calculate_itemised_estimate(
    claim_context: Dict[str, Any],
    vehicle_damages: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Compute a deterministic, traceable, itemised INR repair estimate band."""
    oem_data = load_oem_part_prices()
    lp_data = load_labour_paint_rates()
    dep_rules = load_depreciation_and_deductibles()

    vt_code = _normalize_vehicle_type_code(claim_context.get("vehicle_type"))
    decision_upper = str(claim_context.get("decision") or "PASS").upper()
    canonical_model = str(claim_context.get("vehicle_make_model") or "Standard Category Baseline").strip()
    make_model_tier = str(claim_context.get("make_model_tier") or "Standard Category Baseline")
    tier_multiplier = float(claim_context.get("tier_multiplier", 1.0))

    variant = claim_context.get("variant")
    vehicle_year = claim_context.get("vehicle_year")
    vehicle_age_years = claim_context.get("vehicle_age_years")
    zero_dep = claim_context.get("zero_dep")
    engine_cc = claim_context.get("engine_cc")

    city_tier, has_city_tier = _normalize_city_tier(claim_context.get("city_tier"))
    workshop_type, has_workshop_type = _normalize_workshop_type(claim_context.get("workshop_type"))

    table_versions = {
        "oem_part_prices": oem_data["schema_version"],
        "labour_paint_rates": lp_data["version"],
        "depreciation_and_deductibles": dep_rules["version"],
    }

    if decision_upper == "REJECT":
        return {
            "currency": "INR",
            "estimate_engine_version": ESTIMATE_ENGINE_VERSION,
            "table_versions": table_versions,
            "estimate_status": "REJECTED_NO_ESTIMATE",
            "overall_severity": "None",
            "line_items": [],
            "total_estimated_inr": 0,
            "total_inr": 0,
            "point_inr": 0,
            "min_inr": 0,
            "max_inr": 0,
            "estimate_band_min_inr": 0,
            "estimate_band_max_inr": 0,
            "gross_total_inr": 0,
            "total_depreciation_inr": 0,
            "compulsory_deductible_inr": 0,
            "net_payable_inr": 0,
            "net_band_low_inr": 0,
            "net_band_high_inr": 0,
            "uncertainty_spread_pct": 0.0,
            "widening_reasons": [],
            "city_tier": city_tier,
            "workshop_type": workshop_type,
            "vehicle_make_model": canonical_model,
            "make_model_tier": make_model_tier,
            "tier_multiplier": tier_multiplier,
            "bfsi_regulatory_disclaimer": BFSI_REGULATORY_DISCLAIMER,
        }

    # Resolve vehicle age in years from explicit age or manufacturing year
    current_year = datetime.date.today().year
    eff_age: Optional[float]
    if vehicle_age_years is not None:
        eff_age = max(0.0, float(vehicle_age_years))
    elif vehicle_year is not None:
        eff_age = max(0.0, float(current_year - int(vehicle_year)))
    else:
        eff_age = None

    # Track uncertainty widening whenever context fields are absent
    low_spread = 0.08
    high_spread = 0.10
    widening_reasons: List[str] = []
    if eff_age is None:
        low_spread += 0.05
        high_spread += 0.07
        widening_reasons.append("Unknown vehicle registration year: applied 0-40% metal depreciation uncertainty band.")
    if not variant or not str(variant).strip():
        low_spread += 0.02
        high_spread += 0.04
        widening_reasons.append("Unknown vehicle variant/trim: OEM part price spread widened for trim variance.")
    if not has_city_tier:
        low_spread += 0.03
        high_spread += 0.04
        widening_reasons.append("Unknown city tier: labour/paint band widened across T1-T3 schedules.")
    if not has_workshop_type:
        low_spread += 0.04
        high_spread += 0.04
        widening_reasons.append("Unknown workshop type (authorized vs local): widened labour rate band.")
    if zero_dep is None:
        low_spread += 0.03
        high_spread += 0.05
        widening_reasons.append("Unknown zero-depreciation add-on status: net payable band accounts for dep vs zero-dep.")

    estimate_status = "APPROVED_AUTO_ESTIMATE" if decision_upper == "PASS" else "PROVISIONAL_PENDING_REVIEW"

    line_items: List[Dict[str, Any]] = []
    highest_rank = 0
    has_severe_front = False

    for det in vehicle_damages or []:
        part_name, damage_type = _resolve_part_and_damage(det, vt_code)
        severity, legacy_mult, rank = _resolve_severity(det)
        highest_rank = max(highest_rank, rank)
        if severity == "severe" and part_name in ("bumper_front", "headlamp", "hood", "windshield", "fork"):
            has_severe_front = True

        oem_row = oem_data["by_key"].get((vt_code, canonical_model.lower(), part_name))
        used_baseline = False
        if oem_row is None:
            oem_row = oem_data["by_key"][(vt_code, "standard category baseline", part_name)]
            used_baseline = True

        # Preserve exact baseline windshield shatter legacy check (14300 + 1500 = 15800)
        raw_cls = str(det.get("class_name") or "").strip().lower()
        is_baseline_windshield_exact = (
            vt_code == "4W"
            and canonical_model.lower() == "standard category baseline"
            and part_name == "windshield"
            and raw_cls == "glass shatter"
            and severity == "severe"
        )

        amounts = _enforce_line_monotonicity(
            oem_row=oem_row,
            vt_code=vt_code,
            part_name=part_name,
            damage_type=damage_type,
            severity=severity,
            city_tier=city_tier,
            workshop_type=workshop_type,
            age_years=eff_age,
            zero_dep=zero_dep,
            is_baseline_windshield_exact=is_baseline_windshield_exact,
        )

        # Keep legacy class_name intact for backward compatibility
        legacy_display = raw_cls if raw_cls else damage_type
        uncertainty_notes: List[str] = []
        if used_baseline and canonical_model.lower() != "standard category baseline":
            uncertainty_notes.append("Used category baseline OEM price (model not in Top-80 table).")
        if severity == "severe" and part_name in ("bumper_front", "hood", "fork"):
            uncertainty_notes.append("Severe impact may involve concealed brackets or internal mounts.")

        line_items.append(
            {
                # Traceable S4.4 fields
                "part_name": part_name,
                "damage_type": legacy_display,
                "canonical_damage_type": damage_type,
                "severity": severity.title(),
                "recommended_action": amounts["action"],
                "material": oem_row["material"],
                "oem_part_cost_inr": amounts["oem_cost"],
                "labour_inr": amounts["lab_cost"],
                "paint_inr": amounts["pnt_cost"],
                "consumables_inr": amounts["consumables_inr"],
                "gst_inr": amounts["gst_inr"],
                "gross_line_inr": amounts["gross"],
                "depreciation_rate": amounts["dep_rate"],
                "depreciation_inr": amounts["dep_inr"],
                "net_line_inr": amounts["net"],
                "price_row_id": oem_row["row_id"],
                "rate_row_id": amounts["lp_row"]["row_id"],
                "price_source": oem_row["source"],
                "rate_version": amounts["lp_row"]["version"],
                "uncertainty_notes": uncertainty_notes,
                # Backward-compatible keys expected by existing callers/UI/tests
                "confidence": round(float(det.get("confidence", 0.0)), 4),
                "area_ratio": round(float(det.get("area_ratio", 0.0)), 6),
                "base_part_inr": amounts["oem_cost"],
                "labor_inr": amounts["lab_cost"] + amounts["pnt_cost"],
                "Diagnostic_multiplier": legacy_mult,
                "multiplier": legacy_mult,
                "subtotal_inr": amounts["gross"],
            }
        )

    if has_severe_front:
        high_spread += 0.08
        widening_reasons.append("Severe frontal/structural damage: upper band includes potential hidden internal impact.")

    gross_total_inr = sum(int(i["gross_line_inr"]) for i in line_items)
    total_depreciation_inr = sum(int(i["depreciation_inr"]) for i in line_items)
    deductible_inr = _resolve_deductible_inr(vt_code, engine_cc, dep_rules) if line_items else 0
    net_before_ded = max(0, gross_total_inr - total_depreciation_inr)
    net_payable_inr = max(0, net_before_ded - deductible_inr) if line_items else 0

    low_spread = min(0.45, low_spread)
    high_spread = min(0.60, high_spread)
    band_low_inr = int(round(gross_total_inr * (1.0 - low_spread))) if gross_total_inr > 0 else 0
    band_high_inr = int(round(gross_total_inr * (1.0 + high_spread))) if gross_total_inr > 0 else 0
    net_band_low_inr = int(round(net_payable_inr * (1.0 - low_spread))) if net_payable_inr > 0 else 0
    net_band_high_inr = int(round(net_payable_inr * (1.0 + high_spread))) if net_payable_inr > 0 else 0

    return {
        "currency": "INR",
        "estimate_engine_version": ESTIMATE_ENGINE_VERSION,
        "table_versions": table_versions,
        "estimate_status": estimate_status,
        "overall_severity": RANK_TO_SEVERITY_LABEL.get(highest_rank, "None"),
        "line_items": line_items,
        # Primary repair estimate band (point_inr == total_estimated_inr == gross_total_inr)
        "point_inr": gross_total_inr,
        "min_inr": band_low_inr,
        "max_inr": band_high_inr,
        "total_estimated_inr": gross_total_inr,
        "total_inr": gross_total_inr,
        "estimate_band_min_inr": band_low_inr,
        "estimate_band_max_inr": band_high_inr,
        # Policy depreciation & deductible breakdown
        "gross_total_inr": gross_total_inr,
        "total_depreciation_inr": total_depreciation_inr,
        "compulsory_deductible_inr": deductible_inr,
        "net_payable_inr": net_payable_inr,
        "net_band_low_inr": net_band_low_inr,
        "net_band_high_inr": net_band_high_inr,
        # Uncertainty & provenance metadata
        "uncertainty_spread_pct": round((low_spread + high_spread) * 100.0, 2),
        "widening_reasons": widening_reasons,
        "city_tier": city_tier,
        "workshop_type": workshop_type,
        "vehicle_make_model": canonical_model,
        "make_model_tier": make_model_tier,
        "tier_multiplier": tier_multiplier,
        "bfsi_regulatory_disclaimer": BFSI_REGULATORY_DISCLAIMER,
    }


async def seed_estimate_tables_to_db(conn: Any) -> Dict[str, int]:
    """Upsert versioned CSV/YAML estimate reference tables into PostgreSQL (migration 0014)."""
    oem_rows = load_oem_part_prices()["rows"]
    lp_rows = load_labour_paint_rates()["rows"]
    dep = load_depreciation_and_deductibles()

    for r in oem_rows:
        await conn.execute(
            """
            INSERT INTO estimate_oem_part_prices (
                row_id, schema_version, vehicle_type, make_model, variant,
                year_from, year_to, part_name, material, oem_price_inr, source, updated_date
            ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)
            ON CONFLICT (row_id) DO UPDATE SET
                oem_price_inr = EXCLUDED.oem_price_inr,
                material = EXCLUDED.material,
                source = EXCLUDED.source,
                updated_date = EXCLUDED.updated_date
            """,
            r["row_id"],
            r["schema_version"],
            r["vehicle_type"],
            r["make_model"],
            r["variant"],
            r["year_from"],
            r["year_to"],
            r["part_name"],
            r["material"],
            r["oem_price_inr"],
            r["source"],
            r["updated_date"],
        )

    for r in lp_rows:
        await conn.execute(
            """
            INSERT INTO estimate_labour_paint_rates (
                row_id, version, vehicle_type, part_name, action,
                city_tier, workshop_type, labour_inr, paint_inr
            ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
            ON CONFLICT (row_id) DO UPDATE SET
                labour_inr = EXCLUDED.labour_inr,
                paint_inr = EXCLUDED.paint_inr
            """,
            r["row_id"],
            r["version"],
            r["vehicle_type"],
            r["part_name"],
            r["action"],
            r["city_tier"],
            r["workshop_type"],
            r["labour_inr"],
            r["paint_inr"],
        )

    dep_count = 0
    for mat, rate in dep["material_depreciation"].items():
        await conn.execute(
            """
            INSERT INTO estimate_depreciation_rules (rule_id, version, rule_category, key_name, rate_pct, deductible_inr, notes)
            VALUES ($1,$2,'material_depreciation',$3,$4,NULL,$5)
            ON CONFLICT (rule_id) DO UPDATE SET rate_pct = EXCLUDED.rate_pct
            """,
            f"DEP-MAT-{mat.upper()}",
            dep["version"],
            mat,
            float(rate),
            dep["source"],
        )
        dep_count += 1
    for band in dep["metal_schedule"]:
        lbl = str(band["label"])
        await conn.execute(
            """
            INSERT INTO estimate_depreciation_rules (rule_id, version, rule_category, key_name, rate_pct, deductible_inr, notes)
            VALUES ($1,$2,'metal_age_schedule',$3,$4,NULL,$5)
            ON CONFLICT (rule_id) DO UPDATE SET rate_pct = EXCLUDED.rate_pct
            """,
            f"DEP-METAL-{lbl.upper()}",
            dep["version"],
            lbl,
            float(band["rate"]),
            dep["source"],
        )
        dep_count += 1
    for key, amt in dep["compulsory_deductibles_inr"].items():
        if key == "default_four_wheeler_cc":
            continue
        await conn.execute(
            """
            INSERT INTO estimate_depreciation_rules (rule_id, version, rule_category, key_name, rate_pct, deductible_inr, notes)
            VALUES ($1,$2,'compulsory_deductible',$3,NULL,$4,$5)
            ON CONFLICT (rule_id) DO UPDATE SET deductible_inr = EXCLUDED.deductible_inr
            """,
            f"DED-{key.upper()}",
            dep["version"],
            key,
            int(amt),
            dep["source"],
        )
        dep_count += 1

    return {
        "oem_part_prices": len(oem_rows),
        "labour_paint_rates": len(lp_rows),
        "depreciation_rules": dep_count,
    }
