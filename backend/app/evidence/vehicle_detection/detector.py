"""
Stage 3A: General Vehicle Presence & Category Detection (TorchVision Faster R-CNN MobileNetV3-Large FPN, BSD-3-Clause).
Detects both Four-Wheelers (car, bus, truck) and Two-Wheelers (bicycle, motorcycle)
with confidence threshold >= 0.25, determining detected_vehicle_category:
'two_wheeler', 'four_wheeler', or 'unknown'.
"""

from pathlib import Path
from typing import Any, Dict, Optional

from ..damage_detection.backends import (
    DEFAULT_VEHICLE_WEIGHTS,
    TorchvisionVehicleBackend,
)

VEHICLE_CONF_THRESHOLD = 0.25
PERSON_SELFIE_CONF_THRESHOLD = 0.45
PERSON_BBOX_MIN_CONF = 0.35


def normalize_vehicle_type(claimed_vehicle_type: Optional[str]) -> str:
    """Normalize user-supplied vehicle category string into 'two_wheeler' or 'four_wheeler'."""
    raw = (claimed_vehicle_type or "four_wheeler").strip().lower().replace("-", "_").replace(" ", "_")
    if raw in ("bike", "motorcycle", "two_wheeler", "twowheeler", "2w", "scooter", "moped"):
        return "two_wheeler"
    return "four_wheeler"


class VehicleDetector:
    """Cached BSD-3-Clause TorchVision vehicle detector supporting 2-wheelers and 4-wheelers."""

    def __init__(self, weights_path: Optional[Path] = None, conf_threshold: float = VEHICLE_CONF_THRESHOLD):
        self.weights_path = Path(weights_path) if weights_path else DEFAULT_VEHICLE_WEIGHTS
        self.conf_threshold = conf_threshold
        self.backend = TorchvisionVehicleBackend(
            weights_path=self.weights_path,
            conf_threshold=self.conf_threshold,
            person_selfie_conf=PERSON_SELFIE_CONF_THRESHOLD,
            person_bbox_min_conf=PERSON_BBOX_MIN_CONF,
        )
        self.provenance = self.backend.provenance

    def detect(self, file_bytes: bytes) -> Dict[str, Any]:
        """Run general vehicle detection on RGB image bytes and classify 2W vs 4W category."""
        return self.backend.detect(file_bytes)


_vehicle_detector_instance: Optional[VehicleDetector] = None


def get_vehicle_detector() -> VehicleDetector:
    global _vehicle_detector_instance
    if _vehicle_detector_instance is None:
        _vehicle_detector_instance = VehicleDetector()
    return _vehicle_detector_instance


def run_stage3a_vehicle_detection(file_bytes: bytes) -> Dict[str, Any]:
    """Run Stage 3A General Vehicle Presence & Category Detection."""
    return get_vehicle_detector().detect(file_bytes)
