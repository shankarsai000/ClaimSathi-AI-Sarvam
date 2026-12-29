"""Multi-Modal Fraud Binding Signals: Plate, Place, Time & Device Consistency [S3.6][G-12].

All checks are deterministic, offline-safe, and REVIEW-first: anomalies emit explicit
reason codes for human adjuster review and never trigger automated claim decline.
"""

from __future__ import annotations

import hashlib
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

# Standard Indian registration plate OCR confusable mapping (visual similarity pairs)
_OCR_CONFUSABLE_MAP = str.maketrans(
    {
        "O": "0",
        "I": "1",
        "L": "1",
        "B": "8",
        "S": "5",
        "Z": "2",
    }
)

# Offline Indian city / district / urban-locality centroid lookup (lat, lon)
_INDIA_CITY_COORDS: Dict[str, Tuple[float, float]] = {
    "bengaluru": (12.9716, 77.5946),
    "bangalore": (12.9716, 77.5946),
    "mg road": (12.9756, 77.6066),
    "koramangala": (12.9352, 77.6245),
    "whitefield": (12.9698, 77.7499),
    "indiranagar": (12.9784, 77.6408),
    "hsr": (12.9121, 77.6446),
    "electronic city": (12.8399, 77.6770),
    "jayanagar": (12.9308, 77.5838),
    "hebbal": (13.0358, 77.5970),
    "marathahalli": (12.9591, 77.6974),
    "mumbai": (19.0760, 72.8777),
    "bandra": (19.0596, 72.8295),
    "andheri": (19.1136, 72.8697),
    "dadar": (19.0178, 72.8478),
    "borivali": (19.2307, 72.8567),
    "navi mumbai": (19.0330, 73.0297),
    "thane": (19.2183, 72.9781),
    "pune": (18.5204, 73.8567),
    "hinjewadi": (18.5913, 73.7389),
    "pimpri": (18.6298, 73.7997),
    "delhi": (28.6139, 77.2090),
    "new delhi": (28.6139, 77.2090),
    "connaught place": (28.6315, 77.2167),
    "ncr": (28.5355, 77.3910),
    "gurugram": (28.4595, 77.0266),
    "gurgaon": (28.4595, 77.0266),
    "noida": (28.5355, 77.3910),
    "greater noida": (28.4744, 77.5040),
    "ghaziabad": (28.6692, 77.4538),
    "faridabad": (28.4089, 77.3178),
    "chennai": (13.0827, 80.2707),
    "t nagar": (13.0418, 80.2341),
    "velachery": (12.9815, 80.2180),
    "adyar": (13.0012, 80.2565),
    "hyderabad": (17.3850, 78.4867),
    "secunderabad": (17.4399, 78.4983),
    "gachibowli": (17.4401, 78.3489),
    "banjara hills": (17.4156, 78.4347),
    "hitech city": (17.4435, 78.3772),
    "madhapur": (17.4483, 78.3915),
    "kolkata": (22.5726, 88.3639),
    "howrah": (22.5958, 88.2636),
    "salt lake": (22.5867, 88.4170),
    "ahmedabad": (23.0225, 72.5714),
    "gandhinagar": (23.2156, 72.6369),
    "surat": (21.1702, 72.8311),
    "jaipur": (26.9124, 75.7873),
    "udaipur": (24.5854, 73.7125),
    "jodhpur": (26.2389, 73.0243),
    "kochi": (9.9312, 76.2673),
    "cochin": (9.9312, 76.2673),
    "ernakulam": (9.9816, 76.2999),
    "mysuru": (12.2958, 76.6394),
    "mysore": (12.2958, 76.6394),
    "mangaluru": (12.9141, 74.8560),
    "mangalore": (12.9141, 74.8560),
    "hubli": (15.3647, 75.1240),
    "dharwad": (15.4589, 75.0078),
    "coimbatore": (11.0168, 76.9558),
    "madurai": (9.9252, 78.1198),
    "tiruchirappalli": (10.7905, 78.7047),
    "salem": (11.6643, 78.1460),
    "visakhapatnam": (17.6868, 83.2185),
    "vizag": (17.6868, 83.2185),
    "vijayawada": (16.5062, 80.6480),
    "tirupati": (13.6288, 79.4192),
    "lucknow": (26.8467, 80.9462),
    "kanpur": (26.4499, 80.3319),
    "agra": (27.1767, 78.0081),
    "varanasi": (25.3176, 82.9739),
    "prayagraj": (25.4358, 81.8463),
    "indore": (22.7196, 75.8577),
    "bhopal": (23.2599, 77.4126),
    "nagpur": (21.1458, 79.0882),
    "nashik": (19.9975, 73.7898),
    "aurangabad": (19.8762, 75.3433),
    "vadodara": (22.3072, 73.1812),
    "rajkot": (22.3039, 70.8022),
    "chandigarh": (30.7333, 76.7794),
    "mohali": (30.7046, 76.7179),
    "ludhiana": (30.9010, 75.8573),
    "amritsar": (31.6340, 74.8723),
    "patna": (25.5941, 85.1376),
    "ranchi": (23.3441, 85.3096),
    "jamshedpur": (22.8046, 86.2029),
    "bhubaneswar": (20.2961, 85.8245),
    "cuttack": (20.4625, 85.8830),
    "guwahati": (26.1445, 91.7362),
    "thiruvananthapuram": (8.5241, 76.9366),
    "trivandrum": (8.5241, 76.9366),
    "kozhikode": (11.2588, 75.7804),
    "goa": (15.4909, 73.8278),
    "panaji": (15.4909, 73.8278),
    "dehradun": (30.3165, 78.0322),
    "raipur": (21.2514, 81.6296),
    "shimla": (31.1048, 77.1734),
    "srinagar": (34.0837, 74.7973),
}

# Longer keys matched first so e.g. "navi mumbai" wins over "mumbai", "new delhi" over "delhi"
_SORTED_CITY_KEYS: List[Tuple[str, Tuple[float, float]]] = sorted(
    _INDIA_CITY_COORDS.items(),
    key=lambda kv: len(kv[0]),
    reverse=True,
)


def _levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        curr = [i]
        for j, cb in enumerate(b, start=1):
            cost = 0 if ca == cb else 1
            curr.append(min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def _normalize_plate_alnum(plate: Optional[str]) -> str:
    if not plate:
        return ""
    return re.sub(r"[^A-Z0-9]", "", str(plate).upper())


def ocr_normalized_plate_distance(
    ocr_plate: Optional[str],
    claimed_plate: Optional[str],
) -> Dict[str, Any]:
    """Compare OCR plate against claimed registration tolerating Indian OCR confusables.

    Confusable pairs mapped symmetrically: O<->0, I/L<->1, B<->8, S<->5, Z<->2.
    """
    norm_ocr = _normalize_plate_alnum(ocr_plate)
    norm_claimed = _normalize_plate_alnum(claimed_plate)
    conf_ocr = norm_ocr.translate(_OCR_CONFUSABLE_MAP)
    conf_claimed = norm_claimed.translate(_OCR_CONFUSABLE_MAP)
    return {
        "normalized_ocr": norm_ocr,
        "normalized_claimed": norm_claimed,
        "confusable_normalized_ocr": conf_ocr,
        "confusable_normalized_claimed": conf_claimed,
        "raw_distance": _levenshtein(norm_ocr, norm_claimed),
        "confusable_distance": _levenshtein(conf_ocr, conf_claimed),
    }


def evaluate_plate_binding(
    ocr_plate: Optional[str],
    claimed_plate: Optional[str],
    *,
    shot_role: Optional[str] = None,
) -> Dict[str, Any]:
    """Evaluate plate binding and emit REVIEW reason codes (never auto-decline)."""
    norm_claimed = _normalize_plate_alnum(claimed_plate)
    norm_ocr = _normalize_plate_alnum(ocr_plate)
    if not norm_claimed:
        return {
            "status": "PLATE_NOT_CLAIMED",
            "requires_review": False,
            "reason_code": None,
            "raw_distance": None,
            "confusable_distance": None,
            "ocr_plate": norm_ocr or None,
            "claimed_plate": None,
        }

    if not norm_ocr:
        if (shot_role or "").strip().lower() == "close_up":
            return {
                "status": "PLATE_EXEMPT_CLOSEUP",
                "requires_review": False,
                "reason_code": None,
                "raw_distance": None,
                "confusable_distance": None,
                "ocr_plate": None,
                "claimed_plate": norm_claimed,
            }
        return {
            "status": "PLATE_UNREADABLE_REVIEW",
            "requires_review": True,
            "reason_code": "PLATE_UNREADABLE_REVIEW",
            "raw_distance": None,
            "confusable_distance": None,
            "ocr_plate": None,
            "claimed_plate": norm_claimed,
        }

    dist = ocr_normalized_plate_distance(norm_ocr, norm_claimed)
    raw_d = int(dist["raw_distance"])
    conf_d = int(dist["confusable_distance"])

    if raw_d == 0:
        status, req_rev, code = "MATCH", False, None
    elif conf_d == 0 and raw_d <= 2:
        status, req_rev, code = "FUZZY_MATCH_PASS", False, None
    elif raw_d == 1 or conf_d == 1:
        status, req_rev, code = "REVIEW_1CHAR_DIFF", True, "PLATE_1CHAR_DIFF_REVIEW"
    else:
        status, req_rev, code = "PLATE_MISMATCH_REVIEW", True, "PLATE_MISMATCH_REVIEW"

    return {
        "status": status,
        "requires_review": req_rev,
        "reason_code": code,
        "raw_distance": raw_d,
        "confusable_distance": conf_d,
        "ocr_plate": norm_ocr,
        "claimed_plate": norm_claimed,
    }


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    earth_r_km = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi * 0.5) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam * 0.5) ** 2
    return 2.0 * earth_r_km * math.asin(min(1.0, math.sqrt(a)))


def lookup_india_location_coords(location_text: Optional[str]) -> Optional[Tuple[str, Tuple[float, float]]]:
    """Match an Indian city/district/locality name inside free text to approximate centroid coords."""
    text = (location_text or "").strip().lower()
    if not text:
        return None
    normalized = re.sub(r"[^a-z0-9\s]", " ", text)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    for city_key, coords in _SORTED_CITY_KEYS:
        if re.search(rf"\b{re.escape(city_key)}\b", normalized):
            return city_key, coords
    return None


def evaluate_place_binding(
    incident_location: Optional[str],
    capture_lat: Optional[float],
    capture_lon: Optional[float],
    *,
    max_radius_km: float = 50.0,
) -> Dict[str, Any]:
    """Compare capture GPS coordinates against stated Indian incident location."""
    if capture_lat is None or capture_lon is None:
        return {
            "status": "PLACE_UNAVAILABLE",
            "requires_review": False,
            "reason_code": None,
            "distance_km": None,
            "max_radius_km": float(max_radius_km),
            "matched_city": None,
        }
    try:
        lat = float(capture_lat)
        lon = float(capture_lon)
    except (TypeError, ValueError):
        return {
            "status": "PLACE_UNAVAILABLE",
            "requires_review": False,
            "reason_code": None,
            "distance_km": None,
            "max_radius_km": float(max_radius_km),
            "matched_city": None,
        }

    hit = lookup_india_location_coords(incident_location)
    if hit is None:
        return {
            "status": "PLACE_UNAVAILABLE",
            "requires_review": False,
            "reason_code": None,
            "distance_km": None,
            "max_radius_km": float(max_radius_km),
            "matched_city": None,
        }

    city_key, (ref_lat, ref_lon) = hit
    dist_km = round(_haversine_km(lat, lon, ref_lat, ref_lon), 2)
    if dist_km > float(max_radius_km):
        return {
            "status": "PLACE_MISMATCH_REVIEW",
            "requires_review": True,
            "reason_code": "PLACE_MISMATCH_REVIEW",
            "distance_km": dist_km,
            "max_radius_km": float(max_radius_km),
            "matched_city": city_key,
        }
    return {
        "status": "PLACE_MATCH",
        "requires_review": False,
        "reason_code": None,
        "distance_km": dist_km,
        "max_radius_km": float(max_radius_km),
        "matched_city": city_key,
    }


def _parse_datetime_utc(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    for fmt in (
        "%Y:%m:%d %H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
        "%d-%m-%Y",
        "%d/%m/%Y",
    ):
        try:
            return datetime.strptime(s[:19] if ":" in fmt else s[:10], fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(s)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        return None


def evaluate_time_binding(
    incident_date: Optional[str],
    capture_timestamp: Optional[str],
    *,
    delayed_upload: bool = False,
    upload_delay_seconds: Optional[int] = None,
    max_before_hours: int = 12,
    max_after_days: int = 30,
) -> Dict[str, Any]:
    """Check capture timestamp consistency against stated incident date and upload delay."""
    inc_dt = _parse_datetime_utc(incident_date)
    cap_dt = _parse_datetime_utc(capture_timestamp)

    if inc_dt is not None and cap_dt is not None:
        inc_start = inc_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        inc_end = inc_dt.replace(hour=23, minute=59, second=59, microsecond=0)
        delta_hours = round((cap_dt - inc_start).total_seconds() / 3600.0, 2)
        if cap_dt < (inc_start - timedelta(hours=int(max_before_hours))):
            return {
                "status": "TIME_BEFORE_INCIDENT_REVIEW",
                "requires_review": True,
                "reason_code": "TIME_MISMATCH_REVIEW",
                "delta_hours_from_incident": delta_hours,
                "delayed_upload": bool(delayed_upload),
                "upload_delay_seconds": upload_delay_seconds,
            }
        if cap_dt > (inc_end + timedelta(days=int(max_after_days))):
            return {
                "status": "TIME_STALE_AFTER_INCIDENT_REVIEW",
                "requires_review": True,
                "reason_code": "TIME_MISMATCH_REVIEW",
                "delta_hours_from_incident": delta_hours,
                "delayed_upload": bool(delayed_upload),
                "upload_delay_seconds": upload_delay_seconds,
            }

    if delayed_upload:
        return {
            "status": "TIME_DELAYED_UPLOAD_REVIEW",
            "requires_review": True,
            "reason_code": "TIME_DELAYED_UPLOAD_REVIEW",
            "delta_hours_from_incident": (
                round((cap_dt - inc_dt).total_seconds() / 3600.0, 2) if (inc_dt and cap_dt) else None
            ),
            "delayed_upload": True,
            "upload_delay_seconds": upload_delay_seconds,
        }

    if inc_dt is None or cap_dt is None:
        return {
            "status": "TIME_UNAVAILABLE",
            "requires_review": False,
            "reason_code": None,
            "delta_hours_from_incident": None,
            "delayed_upload": False,
            "upload_delay_seconds": upload_delay_seconds,
        }

    return {
        "status": "TIME_MATCH",
        "requires_review": False,
        "reason_code": None,
        "delta_hours_from_incident": round((cap_dt - inc_dt).total_seconds() / 3600.0, 2),
        "delayed_upload": False,
        "upload_delay_seconds": upload_delay_seconds,
    }


def _normalize_device_token(val: Optional[str]) -> str:
    if not val:
        return ""
    return re.sub(r"\s+", " ", str(val).strip()).lower()


def compute_device_fingerprint(
    exif_metadata: Optional[Dict[str, Any]] = None,
    user_agent: Optional[str] = None,
) -> Dict[str, Any]:
    """Build deterministic device fingerprint hash from EXIF Make/Model and optional User-Agent."""
    meta = exif_metadata or {}
    raw_make = meta.get("Make") or meta.get("make") or meta.get("camera_make") or ""
    raw_model = meta.get("Model") or meta.get("model") or meta.get("camera_model") or ""
    # Nested metadata_provenance format may store make/model under exif_tags
    if not raw_make and isinstance(meta.get("exif_tags"), dict):
        raw_make = meta["exif_tags"].get("Make") or ""
    if not raw_model and isinstance(meta.get("exif_tags"), dict):
        raw_model = meta["exif_tags"].get("Model") or ""

    norm_make = _normalize_device_token(raw_make)[:80]
    norm_model = _normalize_device_token(raw_model)[:100]
    norm_ua = _normalize_device_token(user_agent)[:200]

    fp_hash: Optional[str] = None
    if norm_make or norm_model or norm_ua:
        material = f"{norm_make}|{norm_model}|{norm_ua}".encode("utf-8")
        fp_hash = hashlib.sha256(material).hexdigest()

    return {
        "device_make": norm_make or None,
        "device_model": norm_model or None,
        "device_user_agent": norm_ua or None,
        "device_fingerprint_hash": fp_hash,
    }


def evaluate_device_binding(
    current_device: Dict[str, Any],
    session_devices: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Detect incompatible camera make/model swaps across frames of the same claim session."""
    cur_make = _normalize_device_token(current_device.get("device_make"))
    cur_model = _normalize_device_token(current_device.get("device_model"))
    if not (cur_make or cur_model):
        return {
            "status": "DEVICE_METADATA_ABSENT",
            "requires_review": False,
            "reason_code": None,
            "current_device": current_device,
            "conflicts": [],
        }

    conflicts: List[Dict[str, Any]] = []
    seen_any_prior_hw = False
    for prior in session_devices or ():
        p_make = _normalize_device_token(prior.get("device_make"))
        p_model = _normalize_device_token(prior.get("device_model"))
        if not (p_make or p_model):
            continue
        seen_any_prior_hw = True
        make_mismatch = bool(cur_make and p_make and cur_make != p_make)
        model_mismatch = bool(cur_model and p_model and cur_model != p_model)
        if make_mismatch or model_mismatch:
            conflicts.append(
                {
                    "prior_evidence_id": prior.get("evidence_id"),
                    "prior_make": p_make or None,
                    "prior_model": p_model or None,
                    "current_make": cur_make or None,
                    "current_model": cur_model or None,
                }
            )

    if conflicts:
        return {
            "status": "DEVICE_MISMATCH_REVIEW",
            "requires_review": True,
            "reason_code": "DEVICE_MISMATCH_REVIEW",
            "current_device": current_device,
            "conflicts": conflicts,
        }

    return {
        "status": "DEVICE_CONSISTENT" if seen_any_prior_hw else "DEVICE_SINGLE_FRAME",
        "requires_review": False,
        "reason_code": None,
        "current_device": current_device,
        "conflicts": [],
    }


def evaluate_binding_signals(
    *,
    ocr_plate: Optional[str] = None,
    claimed_plate: Optional[str] = None,
    shot_role: Optional[str] = None,
    require_plate_anpr: bool = False,
    incident_location: Optional[str] = None,
    capture_lat: Optional[float] = None,
    capture_lon: Optional[float] = None,
    max_location_radius_km: float = 50.0,
    incident_date: Optional[str] = None,
    capture_timestamp: Optional[str] = None,
    delayed_upload: bool = False,
    upload_delay_seconds: Optional[int] = None,
    max_before_hours: int = 12,
    max_after_days: int = 30,
    exif_metadata: Optional[Dict[str, Any]] = None,
    user_agent: Optional[str] = None,
    session_devices: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Run all four fraud binding checks and return structured REVIEW-first verdict signals."""
    eff_shot_role = shot_role
    if not require_plate_anpr and not ocr_plate and (shot_role or "").strip().lower() != "wide_with_plate":
        # Avoid flagging unreadable plate on generic/close-up frames where plate isn't expected
        eff_shot_role = "close_up"

    plate_res = evaluate_plate_binding(ocr_plate, claimed_plate, shot_role=eff_shot_role)
    place_res = evaluate_place_binding(
        incident_location,
        capture_lat,
        capture_lon,
        max_radius_km=max_location_radius_km,
    )
    time_res = evaluate_time_binding(
        incident_date,
        capture_timestamp,
        delayed_upload=delayed_upload,
        upload_delay_seconds=upload_delay_seconds,
        max_before_hours=max_before_hours,
        max_after_days=max_after_days,
    )
    cur_device = compute_device_fingerprint(exif_metadata=exif_metadata, user_agent=user_agent)
    device_res = evaluate_device_binding(cur_device, session_devices=session_devices)

    review_reasons: List[str] = []
    for sub in (plate_res, place_res, time_res, device_res):
        if sub.get("requires_review") and sub.get("reason_code"):
            code = str(sub["reason_code"])
            if code not in review_reasons:
                review_reasons.append(code)

    return {
        "binding_passed": len(review_reasons) == 0,
        "requires_human_review": len(review_reasons) > 0,
        "review_reasons": review_reasons,
        "plate": plate_res,
        "place": place_res,
        "time": time_res,
        "device": device_res,
    }
