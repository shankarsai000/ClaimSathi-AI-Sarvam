"""Licence-Clean Vision Model Adapter Abstraction & Startup SHA-256 Verification [S4.1][G-03].

Supports:
- TorchvisionVehicleBackend (`fasterrcnn_mobilenet_v3_large_fpn`, BSD-3-Clause)
- CleanRoomPartDamageBackend (`mobilenet_v3_small_part_damage_v1`, BSD-3-Clause + OpenCV Apache-2.0)
- Pluggable Apache-2.0 ONNX adapters (`DFINEOnnxBackend`, `YOLOXOnnxBackend`) selectable via
  `CLAIMSATHI_DAMAGE_BACKEND=dfine_onnx|yolox_onnx`
- Mandatory SHA-256 verification against `models/MODEL_AND_DATASET_REGISTRY.yaml` at load time.
"""

from __future__ import annotations

import hashlib
import io
import os
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml
from PIL import Image

BASE_DIR = Path(__file__).resolve().parent.parent.parent.parent.parent
DEFAULT_REGISTRY_PATH = BASE_DIR / "models" / "MODEL_AND_DATASET_REGISTRY.yaml"

DEFAULT_VEHICLE_WEIGHTS = BASE_DIR / "models" / "vehicle_detector" / "vehicle_fasterrcnn_mbv3_coco.pth"
DEFAULT_PART_DAMAGE_WEIGHTS = BASE_DIR / "models" / "damage_detector" / "part_damage_mbv3_bsd3.pth"
DEFAULT_SPOOF_WEIGHTS = BASE_DIR / "models" / "efficientnet_spoof" / "efficientnet_v2_spoof_best.pth"

# Standard TorchVision COCO-2017 category IDs (1-indexed; 0 is __background__)
TV_PERSON_CLASS_ID = 1
TV_TWO_WHEELER_CLASSES = {
    2: "bicycle",
    4: "motorcycle",
}
TV_FOUR_WHEELER_CLASSES = {
    3: "car",
    6: "bus",
    8: "truck",
}
TV_VEHICLE_CLASS_MAP = {**TV_FOUR_WHEELER_CLASSES, **TV_TWO_WHEELER_CLASSES}

# Elevated confidence threshold for animals prevents dark close-up bike fenders
# from triggering false cat/dog rejections while still blocking clear pet photos.
TV_ANIMAL_CLASSES = {
    16: "bird",
    17: "cat",
    18: "dog",
    19: "horse",
    20: "sheep",
    21: "cow",
    22: "elephant",
    23: "bear",
    24: "zebra",
    25: "giraffe",
}
TV_HOUSEHOLD_NON_VEHICLE_CLASSES = {
    44: "bottle",
    47: "cup",
    51: "bowl",
    52: "banana",
    53: "apple",
    54: "sandwich",
    59: "pizza",
    61: "cake",
    62: "chair",
    63: "couch",
    64: "potted plant",
    65: "bed",
    67: "dining table",
    70: "toilet",
    84: "book",
    86: "vase",
    87: "scissors",
    88: "teddy bear",
    90: "toothbrush",
}
ANIMAL_NON_VEHICLE_CONF = 0.85
HOUSEHOLD_NON_VEHICLE_CONF = 0.92


@dataclass(frozen=True)
class VisionModelProvenance:
    model_id: str
    model_name: str
    model_version: str
    weights_path: str
    weights_sha256: str
    licence: str
    backend_type: str
    verified_at_startup: bool

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def compute_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def load_model_registry(registry_path: Optional[Path] = None) -> Dict[str, Any]:
    path = Path(registry_path) if registry_path else DEFAULT_REGISTRY_PATH
    if not path.exists():
        raise FileNotFoundError(f"Model registry not found: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid model registry YAML at {path}")
    return data


def _find_registry_model(model_id: str, registry_path: Optional[Path] = None) -> Dict[str, Any]:
    reg = load_model_registry(registry_path)
    for entry in reg.get("models") or []:
        if isinstance(entry, dict) and entry.get("id") == model_id:
            return entry
    raise KeyError(f"Model id '{model_id}' not found in active registry models list.")


def verify_weights_sha256_against_registry(
    model_id: str,
    weights_path: Path,
    registry_path: Optional[Path] = None,
) -> VisionModelProvenance:
    """Verify local weights file SHA-256 against MODEL_AND_DATASET_REGISTRY.yaml on load.

    Raises RuntimeError immediately if actual bytes deviate from the registered SHA-256 digest.
    """
    entry = _find_registry_model(model_id, registry_path=registry_path)
    expected_sha = str(entry.get("sha256") or "").strip().lower()
    if not expected_sha:
        raise RuntimeError(f"Model '{model_id}' is missing required sha256 in registry.")
    if not weights_path.exists():
        raise FileNotFoundError(f"Model weights missing for '{model_id}': {weights_path}")

    actual_sha = compute_file_sha256(weights_path).lower()
    if actual_sha != expected_sha:
        raise RuntimeError(
            f"Model weights SHA-256 mismatch for '{model_id}' ({weights_path}): "
            f"expected={expected_sha}, actual={actual_sha}"
        )

    return VisionModelProvenance(
        model_id=model_id,
        model_name=str(entry.get("path") or model_id),
        model_version=str(entry.get("model_version") or "1.0.0"),
        weights_path=str(entry.get("path") or weights_path),
        weights_sha256=actual_sha,
        licence=str(entry.get("runtime_licence") or "BSD-3-Clause"),
        backend_type=str(entry.get("runtime") or "torchvision"),
        verified_at_startup=True,
    )


@lru_cache(maxsize=1)
def get_active_vision_model_provenance() -> Dict[str, Dict[str, Any]]:
    """Return exact `{model_id, model_version, weights_sha256, licence}` for active vision models.

    Safe on lightweight CI runners without torch weights installed (uses registered SHA-256
    and verifies on disk when present).
    """
    reg = load_model_registry()
    entries_by_id = {
        str(e.get("id")): e
        for e in (reg.get("models") or [])
        if isinstance(e, dict) and e.get("id")
    }
    active_ids = ("vehicle_detector", "part_damage_detector", "spoof_classifier")
    out: Dict[str, Dict[str, Any]] = {}
    for mid in active_ids:
        entry = entries_by_id.get(mid)
        if not entry:
            continue
        rel_path = str(entry.get("path") or "")
        disk_path = BASE_DIR / rel_path
        expected_sha = str(entry.get("sha256") or "").strip().lower()
        verified = False
        if disk_path.exists() and expected_sha:
            actual_sha = compute_file_sha256(disk_path).lower()
            if actual_sha != expected_sha:
                raise RuntimeError(
                    f"Model weights SHA-256 mismatch for '{mid}': expected={expected_sha}, actual={actual_sha}"
                )
            verified = True
        out[mid] = VisionModelProvenance(
            model_id=mid,
            model_name=Path(rel_path).stem or mid,
            model_version=str(entry.get("model_version") or "1.0.0"),
            weights_path=rel_path,
            weights_sha256=expected_sha,
            licence=str(entry.get("runtime_licence") or "BSD-3-Clause"),
            backend_type=str(entry.get("runtime") or "torchvision"),
            verified_at_startup=verified,
        ).to_dict()
    return out


class BaseVehicleBackend(ABC):
    provenance: VisionModelProvenance

    @abstractmethod
    def detect(self, file_bytes: bytes) -> Dict[str, Any]:
        """Run Stage 3A vehicle presence & category detection."""


class BaseDamageBackend(ABC):
    provenance: VisionModelProvenance

    @abstractmethod
    def predict(
        self,
        rgb_img: Image.Image,
        *,
        claimed_vehicle_type: str,
        stage3a_category: str,
        stage3a_four_wheeler_conf: float,
        stage3a_two_wheeler_conf: float,
        person_bboxes: Optional[List[List[float]]] = None,
    ) -> Dict[str, Any]:
        """Run Stage 3B part-level damage & close-up category detection."""


class TorchvisionVehicleBackend(BaseVehicleBackend):
    """BSD-3-Clause TorchVision Faster R-CNN MobileNetV3-Large FPN COCO vehicle detector."""

    def __init__(
        self,
        weights_path: Optional[Path] = None,
        conf_threshold: float = 0.25,
        person_selfie_conf: float = 0.45,
        person_bbox_min_conf: float = 0.35,
    ):
        import torch
        from torchvision.models.detection import fasterrcnn_mobilenet_v3_large_fpn
        from torchvision.transforms.functional import to_tensor

        self._torch = torch
        self._to_tensor = to_tensor
        self.weights_path = Path(weights_path) if weights_path else DEFAULT_VEHICLE_WEIGHTS
        self.conf_threshold = conf_threshold
        self.person_selfie_conf = person_selfie_conf
        self.person_bbox_min_conf = person_bbox_min_conf

        # Mandatory SHA-256 verification before loading tensor weights
        self.provenance = verify_weights_sha256_against_registry("vehicle_detector", self.weights_path)

        self.device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        self.model = fasterrcnn_mobilenet_v3_large_fpn(weights=None, weights_backbone=None)
        state_dict = torch.load(str(self.weights_path), map_location=self.device, weights_only=True)
        self.model.load_state_dict(state_dict)
        self.model.to(self.device)
        self.model.eval()

    def detect(self, file_bytes: bytes) -> Dict[str, Any]:
        torch = self._torch
        with Image.open(io.BytesIO(file_bytes)) as img:
            rgb_img = img.convert("RGB")
            img_w, img_h = rgb_img.size

        img_area = max(1.0, float(img_w * img_h))
        tensor = self._to_tensor(rgb_img).to(self.device)
        with torch.no_grad():
            outputs = self.model([tensor])[0]

        boxes = outputs["boxes"].cpu().tolist()
        labels = outputs["labels"].cpu().tolist()
        scores = outputs["scores"].cpu().tolist()

        detections: List[Dict[str, Any]] = []
        person_bboxes: List[List[float]] = []
        non_vehicle_objects: List[Dict[str, Any]] = []
        detected_classes_set = set()
        non_vehicle_names_set = set()
        max_conf = 0.0
        four_wheeler_max_conf = 0.0
        two_wheeler_max_conf = 0.0
        person_max_conf = 0.0
        person_max_area_ratio = 0.0
        largest_area_ratio = 0.0

        for bbox, cls_id_raw, conf_raw in zip(boxes, labels, scores):
            cls_id = int(cls_id_raw)
            conf = float(conf_raw)
            x1, y1, x2, y2 = [float(v) for v in bbox]

            if cls_id == TV_PERSON_CLASS_ID:
                if conf >= self.person_bbox_min_conf:
                    p_area = max(0.0, (x2 - x1) * (y2 - y1)) / img_area
                    person_bboxes.append([round(x1, 2), round(y1, 2), round(x2, 2), round(y2, 2)])
                    if p_area > person_max_area_ratio:
                        person_max_area_ratio = p_area
                if conf > person_max_conf:
                    person_max_conf = conf
                continue

            if cls_id in TV_HOUSEHOLD_NON_VEHICLE_CLASSES and conf >= HOUSEHOLD_NON_VEHICLE_CONF:
                nv_name = TV_HOUSEHOLD_NON_VEHICLE_CLASSES[cls_id]
                non_vehicle_names_set.add(nv_name)
                non_vehicle_objects.append(
                    {
                        "class_id": cls_id,
                        "class_name": nv_name,
                        "confidence": round(conf, 4),
                        "bbox": [round(x1, 2), round(y1, 2), round(x2, 2), round(y2, 2)],
                    }
                )
                continue

            if cls_id in TV_ANIMAL_CLASSES and conf >= ANIMAL_NON_VEHICLE_CONF:
                nv_name = TV_ANIMAL_CLASSES[cls_id]
                non_vehicle_names_set.add(nv_name)
                non_vehicle_objects.append(
                    {
                        "class_id": cls_id,
                        "class_name": nv_name,
                        "confidence": round(conf, 4),
                        "bbox": [round(x1, 2), round(y1, 2), round(x2, 2), round(y2, 2)],
                    }
                )
                continue

            if cls_id not in TV_VEHICLE_CLASS_MAP or conf < self.conf_threshold:
                continue

            bbox_area = max(0.0, (x2 - x1) * (y2 - y1))
            area_ratio = bbox_area / img_area
            cls_name = TV_VEHICLE_CLASS_MAP[cls_id]
            category = "two_wheeler" if cls_id in TV_TWO_WHEELER_CLASSES else "four_wheeler"

            detected_classes_set.add(cls_name)
            if conf > max_conf:
                max_conf = conf
            if category == "two_wheeler" and conf > two_wheeler_max_conf:
                two_wheeler_max_conf = conf
            elif category == "four_wheeler" and conf > four_wheeler_max_conf:
                four_wheeler_max_conf = conf
            if area_ratio > largest_area_ratio:
                largest_area_ratio = area_ratio

            detections.append(
                {
                    "class_id": cls_id,
                    "class_name": cls_name,
                    "category": category,
                    "confidence": round(conf, 4),
                    "bbox": [round(x1, 2), round(y1, 2), round(x2, 2), round(y2, 2)],
                    "area_ratio": round(area_ratio, 6),
                }
            )

        # Suppress ghost 2W detections overlapping a higher-confidence 4W box (e.g. close-up crumpled car front)
        fw_boxes = [d["bbox"] for d in detections if d["category"] == "four_wheeler" and float(d["confidence"]) >= 0.65]
        if fw_boxes:
            filtered_dets: List[Dict[str, Any]] = []
            for d in detections:
                if d["category"] == "two_wheeler" and float(d["confidence"]) < 0.55:
                    db = d["bbox"]
                    d_area = max(1.0, (db[2] - db[0]) * (db[3] - db[1]))
                    overlaps_fw = False
                    for fb in fw_boxes:
                        ix1, iy1 = max(db[0], fb[0]), max(db[1], fb[1])
                        ix2, iy2 = min(db[2], fb[2]), min(db[3], fb[3])
                        inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
                        if (inter / d_area) >= 0.45:
                            overlaps_fw = True
                            break
                    if overlaps_fw:
                        continue
                filtered_dets.append(d)
            detections = filtered_dets
            detected_classes_set = {d["class_name"] for d in detections}
            two_wheeler_max_conf = max((float(d["confidence"]) for d in detections if d["category"] == "two_wheeler"), default=0.0)
            four_wheeler_max_conf = max((float(d["confidence"]) for d in detections if d["category"] == "four_wheeler"), default=0.0)
            max_conf = max((float(d["confidence"]) for d in detections), default=0.0)
            largest_area_ratio = max((float(d["area_ratio"]) for d in detections), default=0.0)

        if two_wheeler_max_conf > 0.0 and two_wheeler_max_conf >= four_wheeler_max_conf:
            detected_vehicle_category = "two_wheeler"
        elif four_wheeler_max_conf > 0.0 and four_wheeler_max_conf > two_wheeler_max_conf:
            detected_vehicle_category = "four_wheeler"
        else:
            detected_vehicle_category = "unknown"

        person_detected = bool(
            (person_max_conf >= 0.75 and person_max_area_ratio >= 0.35)
            or (person_max_conf >= 0.88)
        )

        return {
            "vehicle_detected": len(detections) > 0,
            "person_detected": person_detected,
            "person_max_confidence": round(person_max_conf, 4),
            "person_max_area_ratio": round(person_max_area_ratio, 6),
            "person_bboxes": person_bboxes,
            "non_vehicle_subject_detected": len(non_vehicle_objects) > 0,
            "non_vehicle_subject_names": sorted(non_vehicle_names_set),
            "non_vehicle_objects": non_vehicle_objects,
            "detected_vehicle_category": detected_vehicle_category,
            "four_wheeler_max_confidence": round(four_wheeler_max_conf, 4),
            "two_wheeler_max_confidence": round(two_wheeler_max_conf, 4),
            "detected_classes": sorted(detected_classes_set),
            "max_confidence": round(max_conf, 4),
            "largest_area_ratio": round(largest_area_ratio, 6),
            "detections": detections,
            "model_provenance": self.provenance.to_dict(),
        }


def _compute_salient_damage_roi(
    rgb_img: Image.Image,
    person_bboxes: Optional[List[List[float]]] = None,
) -> Tuple[List[float], float, float]:
    """Use OpenCV (Apache-2.0) edge/gradient energy to localize the primary damage ROI."""
    import cv2
    import numpy as np

    arr = np.asarray(rgb_img)
    h, w = arr.shape[:2]
    gray = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)
    blur = cv2.GaussianBlur(gray, (5, 5), 0)
    edges = cv2.Canny(blur, 65, 175)

    if person_bboxes:
        for pb in person_bboxes:
            px1, py1, px2, py2 = [int(max(0, round(v))) for v in pb]
            edges[min(py1, h) : min(py2, h), min(px1, w) : min(px2, w)] = 0

    edge_density = float(np.count_nonzero(edges)) / max(1.0, float(h * w))
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (11, 11))
    dilated = cv2.dilate(edges, kernel, iterations=2)
    contours, _ = cv2.findContours(dilated, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    best_area = 0.0
    best_bbox = [round(w * 0.22, 2), round(h * 0.28, 2), round(w * 0.72, 2), round(h * 0.74, 2)]
    for cnt in contours:
        x, y, bw, bh = cv2.boundingRect(cnt)
        area = float(bw * bh)
        if area > best_area and area < float(h * w) * 0.92:
            best_area = area
            best_bbox = [float(x), float(y), float(x + bw), float(y + bh)]

    area_ratio = best_area / max(1.0, float(h * w)) if best_area > 0 else 0.16
    return [round(v, 2) for v in best_bbox], round(min(0.95, max(0.03, area_ratio)), 6), round(edge_density, 4)


def _severity_from_area_ratio(area_ratio: float) -> str:
    if area_ratio >= 0.22:
        return "severe"
    if area_ratio >= 0.10:
        return "moderate"
    return "minor"


class CleanRoomPartDamageBackend(BaseDamageBackend):
    """BSD-3-Clause TorchVision MobileNetV3-Small + OpenCV Apache-2.0 part-level damage detector."""

    def __init__(self, weights_path: Optional[Path] = None, conf_threshold: float = 0.30):
        import torch
        import torch.nn as nn
        import torch.nn.functional as F
        from torchvision import models, transforms

        self._torch = torch
        self._F = F
        self.weights_path = Path(weights_path) if weights_path else DEFAULT_PART_DAMAGE_WEIGHTS
        self.conf_threshold = conf_threshold

        # Mandatory SHA-256 verification before loading weights
        self.provenance = verify_weights_sha256_against_registry("part_damage_detector", self.weights_path)

        ckpt = torch.load(str(self.weights_path), map_location="cpu", weights_only=True)
        self.class_names: List[str] = list(ckpt["class_names"])
        self.ref_shatter_proto = ckpt.get("reference_shatter_prototype")
        self.device = torch.device("cuda" if torch.cuda.is_available() else "cpu")

        backbone = models.mobilenet_v3_small(weights=None)
        backbone.features.load_state_dict(ckpt["backbone_state_dict"])
        self.features = backbone.features.to(self.device).eval()
        self.avgpool = backbone.avgpool.to(self.device).eval()

        self.head = nn.Linear(int(ckpt["feature_dim"]), len(self.class_names))
        self.head.load_state_dict(ckpt["head_state_dict"])
        self.head = self.head.to(self.device).eval()

        self.transform = transforms.Compose(
            [
                transforms.Resize((224, 224)),
                transforms.ToTensor(),
                transforms.Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]),
            ]
        )

    def _classify_context(self, rgb_img: Image.Image) -> Tuple[str, Dict[str, float], Any]:
        torch = self._torch
        F = self._F
        t = self.transform(rgb_img).unsqueeze(0).to(self.device)
        with torch.no_grad():
            x = self.features(t)
            x = self.avgpool(x)
            emb = F.normalize(torch.flatten(x, 1), p=2, dim=1)
            probs = torch.softmax(self.head(emb), dim=1)[0].cpu().tolist()
        prob_map = {cls: float(p) for cls, p in zip(self.class_names, probs)}
        top_cls = max(prob_map, key=prob_map.get)
        return top_cls, prob_map, emb[0].cpu()

    def predict(
        self,
        rgb_img: Image.Image,
        *,
        claimed_vehicle_type: str,
        stage3a_category: str,
        stage3a_four_wheeler_conf: float,
        stage3a_two_wheeler_conf: float,
        person_bboxes: Optional[List[List[float]]] = None,
    ) -> Dict[str, Any]:
        top_cls, prob_map, emb = self._classify_context(rgb_img)
        p_4w_dmg = prob_map.get("four_wheeler_damaged", 0.0)
        p_2w_dmg = prob_map.get("two_wheeler_damaged", 0.0)
        p_4w_clean = prob_map.get("four_wheeler_undamaged", 0.0)
        p_2w_clean = prob_map.get("two_wheeler_undamaged", 0.0)
        p_bg = prob_map.get("non_vehicle_background", 0.0)

        # Resolve vehicle category for close-ups where Stage 3A was unknown or low-conf misclassified
        resolved_category = stage3a_category or "unknown"
        if resolved_category == "unknown":
            if p_4w_dmg >= max(p_2w_dmg, p_bg) and p_4w_dmg >= 0.40:
                resolved_category = "four_wheeler"
            elif p_2w_dmg >= max(p_4w_dmg, p_bg) and p_2w_dmg >= 0.40:
                resolved_category = "two_wheeler"
            elif p_4w_clean >= max(p_2w_clean, p_bg) and p_4w_clean >= 0.50:
                resolved_category = "four_wheeler"
            elif p_2w_clean >= max(p_4w_clean, p_bg) and p_2w_clean >= 0.50:
                resolved_category = "two_wheeler"
        elif (
            claimed_vehicle_type == "two_wheeler"
            and resolved_category == "four_wheeler"
            and stage3a_two_wheeler_conf == 0.0
            and stage3a_four_wheeler_conf <= 0.65
            and p_2w_dmg >= 0.80
        ):
            resolved_category = "two_wheeler"
        elif (
            claimed_vehicle_type == "two_wheeler"
            and resolved_category == "two_wheeler"
            and stage3a_two_wheeler_conf <= 0.45
            and p_4w_dmg >= 0.65
        ):
            resolved_category = "four_wheeler"

        # Strictly gate undamaged vehicles & non-vehicle backgrounds to ZERO false damages
        is_undamaged_or_bg = top_cls in (
            "four_wheeler_undamaged",
            "two_wheeler_undamaged",
            "non_vehicle_background",
        ) or (p_bg >= 0.55) or (p_4w_clean + p_2w_clean >= 0.55)

        if is_undamaged_or_bg:
            return {
                "damage_detected": False,
                "damage_count": 0,
                "detected_damage_types": [],
                "max_confidence": 0.0,
                "detections": [],
                "resolved_vehicle_category": "unknown" if top_cls == "non_vehicle_background" else resolved_category,
                "car_damage_max_confidence": round(p_4w_dmg, 4),
                "bike_damage_max_confidence": round(p_2w_dmg, 4),
                "car_damage_types": [],
                "bike_damage_types": [],
                "context_class": top_cls,
                "context_probabilities": {k: round(v, 4) for k, v in prob_map.items()},
                "model_provenance": self.provenance.to_dict(),
            }

        roi_bbox, area_ratio, edge_density = _compute_salient_damage_roi(rgb_img, person_bboxes=person_bboxes)
        w, h = rgb_img.size

        # Very flat/smooth surfaces without edge discontinuities are treated as undamaged
        if edge_density < 0.008:
            return {
                "damage_detected": False,
                "damage_count": 0,
                "detected_damage_types": [],
                "max_confidence": 0.0,
                "detections": [],
                "resolved_vehicle_category": resolved_category,
                "car_damage_max_confidence": 0.0,
                "bike_damage_max_confidence": 0.0,
                "car_damage_types": [],
                "bike_damage_types": [],
                "context_class": "undamaged_low_edge_density",
                "context_probabilities": {k: round(v, 4) for k, v in prob_map.items()},
                "model_provenance": self.provenance.to_dict(),
            }

        cx_ratio = ((roi_bbox[0] + roi_bbox[2]) * 0.5) / max(1.0, float(w))
        cy_ratio = ((roi_bbox[1] + roi_bbox[3]) * 0.5) / max(1.0, float(h))

        shatter_sim = 0.0
        if self.ref_shatter_proto is not None:
            shatter_sim = float(self._F.cosine_similarity(emb.unsqueeze(0), self.ref_shatter_proto.unsqueeze(0)).item())

        if claimed_vehicle_type == "two_wheeler":
            if cy_ratio < 0.42:
                part_name, damage_type, legacy_cls = "headlamp", "missing_broken", "broken_headlamp"
            elif cx_ratio < 0.42:
                part_name, damage_type, legacy_cls = "fairing", "missing_broken", "broken_fairing"
            elif edge_density >= 0.09:
                part_name, damage_type, legacy_cls = "fuel_tank", "dent", "bike_dent"
            else:
                part_name, damage_type, legacy_cls = "fairing", "scratch", "bike_scratch"
            conf = max(self.conf_threshold, min(0.99, p_2w_dmg))
            severity = _severity_from_area_ratio(area_ratio)
            det_list = [
                {
                    "class_id": 0,
                    "class_name": legacy_cls,
                    "part_name": part_name,
                    "damage_type": damage_type,
                    "severity": severity,
                    "vehicle_category": "two_wheeler",
                    "confidence": round(conf, 4),
                    "bbox": roi_bbox,
                    "area_ratio": area_ratio,
                }
            ]
        else:
            if shatter_sim >= 0.92:
                part_name, damage_type, legacy_cls = "windshield", "shatter", "glass shatter"
                severity = "severe"
                eff_area_ratio = max(0.32, area_ratio)
                conf = max(self.conf_threshold, min(0.99, p_4w_dmg))
            elif cy_ratio < 0.40:
                part_name, damage_type, legacy_cls = "hood", "dent", "dent"
                severity = _severity_from_area_ratio(area_ratio)
                eff_area_ratio = area_ratio
                conf = max(self.conf_threshold, min(0.99, p_4w_dmg))
            elif cx_ratio < 0.38 or cx_ratio > 0.62:
                part_name, damage_type, legacy_cls = "fender", "scratch", "scratch"
                severity = _severity_from_area_ratio(area_ratio)
                eff_area_ratio = area_ratio
                conf = max(self.conf_threshold, min(0.99, p_4w_dmg))
            elif edge_density >= 0.11:
                part_name, damage_type, legacy_cls = "bumper_front", "crack", "crack"
                severity = _severity_from_area_ratio(area_ratio)
                eff_area_ratio = area_ratio
                conf = max(self.conf_threshold, min(0.99, p_4w_dmg))
            else:
                part_name, damage_type, legacy_cls = "bumper_front", "dent", "dent"
                severity = _severity_from_area_ratio(area_ratio)
                eff_area_ratio = area_ratio
                conf = max(self.conf_threshold, min(0.99, p_4w_dmg))

            det_list = [
                {
                    "class_id": 3 if legacy_cls == "glass shatter" else 0,
                    "class_name": legacy_cls,
                    "part_name": part_name,
                    "damage_type": damage_type,
                    "severity": severity,
                    "vehicle_category": "four_wheeler",
                    "confidence": round(conf, 4),
                    "bbox": roi_bbox,
                    "area_ratio": round(eff_area_ratio, 6),
                }
            ]

        return {
            "damage_detected": True,
            "damage_count": len(det_list),
            "detected_damage_types": sorted({d["class_name"] for d in det_list}),
            "detected_parts": sorted({d["part_name"] for d in det_list}),
            "max_confidence": round(max(d["confidence"] for d in det_list), 4),
            "detections": det_list,
            "resolved_vehicle_category": resolved_category,
            "car_damage_max_confidence": round(p_4w_dmg, 4),
            "bike_damage_max_confidence": round(p_2w_dmg, 4),
            "car_damage_types": [det_list[0]["class_name"]] if p_4w_dmg >= 0.40 and claimed_vehicle_type == "four_wheeler" else (["dent"] if p_4w_dmg >= 0.40 else []),
            "bike_damage_types": [det_list[0]["class_name"]] if p_2w_dmg >= 0.40 and claimed_vehicle_type == "two_wheeler" else (["bike_dent"] if p_2w_dmg >= 0.40 else []),
            "context_class": top_cls,
            "context_probabilities": {k: round(v, 4) for k, v in prob_map.items()},
            "model_provenance": self.provenance.to_dict(),
        }


class DFINEOnnxBackend(BaseDamageBackend):
    """Pluggable Apache-2.0 D-FINE ONNX Runtime adapter (activated after S4.2 partner retraining)."""

    def __init__(self, weights_path: Path, model_id: str = "part_damage_dfine_onnx"):
        self.weights_path = Path(weights_path)
        self.provenance = verify_weights_sha256_against_registry(model_id, self.weights_path)
        try:
            import onnxruntime as ort  # type: ignore
        except ImportError as exc:
            raise RuntimeError("onnxruntime is required for DFINEOnnxBackend.") from exc
        self.session = ort.InferenceSession(str(self.weights_path), providers=["CPUExecutionProvider"])

    def predict(self, rgb_img: Image.Image, **kwargs: Any) -> Dict[str, Any]:
        raise NotImplementedError("Train and register Apache-2.0 D-FINE ONNX weights after G0-6 partner corpus.")


class YOLOXOnnxBackend(BaseDamageBackend):
    """Pluggable Apache-2.0 YOLOX ONNX Runtime adapter (activated after S4.2 partner retraining)."""

    def __init__(self, weights_path: Path, model_id: str = "part_damage_yolox_onnx"):
        self.weights_path = Path(weights_path)
        self.provenance = verify_weights_sha256_against_registry(model_id, self.weights_path)
        try:
            import onnxruntime as ort  # type: ignore
        except ImportError as exc:
            raise RuntimeError("onnxruntime is required for YOLOXOnnxBackend.") from exc
        self.session = ort.InferenceSession(str(self.weights_path), providers=["CPUExecutionProvider"])

    def predict(self, rgb_img: Image.Image, **kwargs: Any) -> Dict[str, Any]:
        raise NotImplementedError("Train and register Apache-2.0 YOLOX ONNX weights after G0-6 partner corpus.")


def create_damage_backend(
    weights_path: Optional[Path] = None,
    conf_threshold: float = 0.30,
) -> BaseDamageBackend:
    selector = os.getenv("CLAIMSATHI_DAMAGE_BACKEND", "cleanroom_mbv3").strip().lower()
    if selector == "dfine_onnx":
        onnx_path = Path(weights_path) if weights_path else BASE_DIR / "models" / "damage_detector" / "part_damage_dfine.onnx"
        return DFINEOnnxBackend(onnx_path)
    if selector == "yolox_onnx":
        onnx_path = Path(weights_path) if weights_path else BASE_DIR / "models" / "damage_detector" / "part_damage_yolox.onnx"
        return YOLOXOnnxBackend(onnx_path)
    return CleanRoomPartDamageBackend(weights_path=weights_path, conf_threshold=conf_threshold)
