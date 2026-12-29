"""
Stage 3B: Licence-Clean Part-Level Vehicle Damage Detection [S4.1][S4.3].
Uses BSD-3-Clause TorchVision MobileNetV3-Small + OpenCV (Apache-2.0) by default,
with pluggable Apache-2.0 D-FINE / YOLOX ONNX adapters in `backends.py`.
Predicts structured `(part_name, damage_type, severity)` regions, resolves close-up
vehicle category when Stage 3A is `unknown`, masks person bounding boxes, and
short-circuits non-vehicle / undamaged images to zero damages.
"""

import io
from pathlib import Path
from typing import Any, Dict, List, Optional

from PIL import Image

from ..vehicle_detection.detector import normalize_vehicle_type
from .backends import DEFAULT_PART_DAMAGE_WEIGHTS, create_damage_backend

DAMAGE_CONF_THRESHOLD = 0.30
PERSON_OVERLAP_REJECT_RATIO = 0.35


def _box_overlap_ratio(inner_bbox: List[float], outer_bbox: List[float]) -> float:
    """Compute fraction of `inner_bbox` area covered by `outer_bbox`."""
    ix1 = max(inner_bbox[0], outer_bbox[0])
    iy1 = max(inner_bbox[1], outer_bbox[1])
    ix2 = min(inner_bbox[2], outer_bbox[2])
    iy2 = min(inner_bbox[3], outer_bbox[3])
    inter_area = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    inner_area = max(1.0, max(0.0, inner_bbox[2] - inner_bbox[0]) * max(0.0, inner_bbox[3] - inner_bbox[1]))
    return inter_area / inner_area


def _filter_detections_against_persons(
    res_dict: Dict[str, Any],
    person_bboxes: Optional[List[List[float]]],
    vehicle_bboxes: Optional[List[List[float]]] = None,
) -> Dict[str, Any]:
    """
    Drop any damage box that falls predominantly on a detected person rather than a vehicle.
    Prevents human faces/clothing from ever receiving hallucinated dent/scratch overlays.
    """
    if not person_bboxes or not res_dict.get("detections"):
        return res_dict

    v_boxes = vehicle_bboxes or []
    kept: List[Dict[str, Any]] = []
    for det in res_dict["detections"]:
        db = det.get("bbox")
        if not db or len(db) != 4:
            continue
        max_p_overlap = max((_box_overlap_ratio(db, pb) for pb in person_bboxes), default=0.0)
        max_v_overlap = max((_box_overlap_ratio(db, vb) for vb in v_boxes), default=0.0)
        if max_p_overlap >= PERSON_OVERLAP_REJECT_RATIO and max_p_overlap > max_v_overlap:
            continue
        kept.append(det)

    damage_types_set = {d["class_name"] for d in kept}
    max_conf = max((float(d["confidence"]) for d in kept), default=0.0)
    return {
        **res_dict,
        "damage_detected": len(kept) > 0,
        "damage_count": len(kept),
        "detected_damage_types": sorted(damage_types_set),
        "max_confidence": round(max_conf, 4),
        "detections": kept,
    }


class DamageDetector:
    """Cached licence-clean part-level vehicle damage detector."""

    def __init__(
        self,
        weights_path: Optional[Path] = None,
        conf_threshold: float = DAMAGE_CONF_THRESHOLD,
    ):
        self.weights_path = Path(weights_path) if weights_path else DEFAULT_PART_DAMAGE_WEIGHTS
        self.conf_threshold = conf_threshold
        self.backend = create_damage_backend(
            weights_path=self.weights_path,
            conf_threshold=self.conf_threshold,
        )
        self.provenance = self.backend.provenance

    def detect(
        self,
        file_bytes: bytes,
        claimed_vehicle_type: str = "four_wheeler",
        stage3a_category: str = "unknown",
        stage3a_four_wheeler_conf: float = 0.0,
        stage3a_two_wheeler_conf: float = 0.0,
        stage3a_vehicle_detected: bool = False,
        stage3a_person_detected: bool = False,
        stage3a_non_vehicle_subject_detected: bool = False,
        stage3a_person_bboxes: Optional[List[List[float]]] = None,
        stage3a_vehicle_bboxes: Optional[List[List[float]]] = None,
    ) -> Dict[str, Any]:
        """Run part-level damage detection with person/non-vehicle short-circuit and spatial masking."""
        normalized_claimed = normalize_vehicle_type(claimed_vehicle_type)

        if not stage3a_vehicle_detected and (stage3a_person_detected or stage3a_non_vehicle_subject_detected):
            return {
                "damage_detected": False,
                "damage_count": 0,
                "detected_damage_types": [],
                "detected_parts": [],
                "max_confidence": 0.0,
                "detections": [],
                "resolved_vehicle_category": "unknown",
                "car_damage_max_confidence": 0.0,
                "bike_damage_max_confidence": 0.0,
                "car_damage_types": [],
                "bike_damage_types": [],
                "model_provenance": self.provenance.to_dict(),
            }

        with Image.open(io.BytesIO(file_bytes)) as img:
            rgb_img = img.convert("RGB")

        raw_res = self.backend.predict(
            rgb_img,
            claimed_vehicle_type=normalized_claimed,
            stage3a_category=stage3a_category,
            stage3a_four_wheeler_conf=stage3a_four_wheeler_conf,
            stage3a_two_wheeler_conf=stage3a_two_wheeler_conf,
            person_bboxes=stage3a_person_bboxes,
        )
        return _filter_detections_against_persons(raw_res, stage3a_person_bboxes, stage3a_vehicle_bboxes)


_damage_detector_instance: Optional[DamageDetector] = None


def get_damage_detector() -> DamageDetector:
    global _damage_detector_instance
    if _damage_detector_instance is None:
        _damage_detector_instance = DamageDetector()
    return _damage_detector_instance


def run_stage3b_damage_detection(
    file_bytes: bytes,
    claimed_vehicle_type: str = "four_wheeler",
    stage3a_category: str = "unknown",
    stage3a_four_wheeler_conf: float = 0.0,
    stage3a_two_wheeler_conf: float = 0.0,
    stage3a_vehicle_detected: bool = False,
    stage3a_person_detected: bool = False,
    stage3a_non_vehicle_subject_detected: bool = False,
    stage3a_person_bboxes: Optional[List[List[float]]] = None,
    stage3a_vehicle_bboxes: Optional[List[List[float]]] = None,
) -> Dict[str, Any]:
    """Run Stage 3B Part-Level Vehicle Damage Detection."""
    return get_damage_detector().detect(
        file_bytes=file_bytes,
        claimed_vehicle_type=claimed_vehicle_type,
        stage3a_category=stage3a_category,
        stage3a_four_wheeler_conf=stage3a_four_wheeler_conf,
        stage3a_two_wheeler_conf=stage3a_two_wheeler_conf,
        stage3a_vehicle_detected=stage3a_vehicle_detected,
        stage3a_person_detected=stage3a_person_detected,
        stage3a_non_vehicle_subject_detected=stage3a_non_vehicle_subject_detected,
        stage3a_person_bboxes=stage3a_person_bboxes,
        stage3a_vehicle_bboxes=stage3a_vehicle_bboxes,
    )
