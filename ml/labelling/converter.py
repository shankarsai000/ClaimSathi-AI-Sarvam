"""Convert Label Studio JSON & CVAT XML exports to canonical Indian 2W/4W dataset manifest [S4.2].

Enforces:
- Canonical part names from docs/LABELLING_GUIDE.md (with optional directional prefixes)
- Canonical damage_type enum: dent, scratch, crack, shatter, missing_broken
- Canonical severity enum: minor, moderate, severe
- Mandatory consent_id & PII redaction provenance validation
"""

from __future__ import annotations

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BASE_PARTS = {
    # 4W
    "bumper_front",
    "bumper_rear",
    "fender",
    "door",
    "hood",
    "headlamp",
    "tail_lamp",
    "windshield",
    "quarter_panel",
    "roof",
    "trunk_lid",
    "grille",
    "mirror",
    "wheel_rim",
    "tyre",
    # 2W
    "fuel_tank",
    "fairing",
    "fork",
    "silencer",
    "handlebar",
    "seat",
    "mudguard",
    "chassis_guard",
}

DIRECTIONAL_PREFIXES = ("front_left_", "front_right_", "rear_left_", "rear_right_", "front_", "rear_", "left_", "right_")
VALID_DAMAGE_TYPES = {"dent", "scratch", "crack", "shatter", "missing_broken"}
VALID_SEVERITIES = {"minor", "moderate", "severe"}
VALID_VEHICLE_CATEGORIES = {"two_wheeler", "four_wheeler"}


def is_valid_part_name(part_name: str) -> bool:
    norm = (part_name or "").strip().lower().replace("-", "_").replace(" ", "_")
    if norm in BASE_PARTS:
        return True
    for pfx in DIRECTIONAL_PREFIXES:
        if norm.startswith(pfx) and norm[len(pfx) :] in BASE_PARTS:
            return True
    return False


def _validate_annotation(ann: Dict[str, Any], image_id: str) -> Dict[str, Any]:
    part = str(ann.get("part_name", "")).strip().lower().replace("-", "_").replace(" ", "_")
    dmg = str(ann.get("damage_type", "")).strip().lower().replace("-", "_").replace(" ", "_")
    sev = str(ann.get("severity", "")).strip().lower()
    bbox = ann.get("bbox")

    if not is_valid_part_name(part):
        raise ValueError(f"Invalid part_name '{part}' on image '{image_id}'")
    if dmg not in VALID_DAMAGE_TYPES:
        raise ValueError(f"Invalid damage_type '{dmg}' on image '{image_id}'")
    if sev not in VALID_SEVERITIES:
        raise ValueError(f"Invalid severity '{sev}' on image '{image_id}'")
    if not isinstance(bbox, list) or len(bbox) != 4:
        raise ValueError(f"Invalid bbox {bbox} on image '{image_id}'")
    x1, y1, x2, y2 = [float(v) for v in bbox]
    if x2 <= x1 or y2 <= y1:
        raise ValueError(f"Degenerate bbox {bbox} on image '{image_id}'")

    return {
        "part_name": part,
        "damage_type": dmg,
        "severity": sev,
        "bbox": [round(x1, 2), round(y1, 2), round(x2, 2), round(y2, 2)],
    }


def _parse_ls_label_combo(raw_label: str) -> Tuple[str, str, str]:
    """Parse 'part:damage_type:severity' or 'part|damage_type|severity' Label Studio tag."""
    sep = ":" if ":" in raw_label else ("|" if "|" in raw_label else None)
    if sep:
        parts = [p.strip() for p in raw_label.split(sep)]
        if len(parts) == 3:
            return parts[0], parts[1], parts[2]
        if len(parts) == 2:
            return parts[0], parts[1], "moderate"
    return raw_label.strip(), "dent", "moderate"


def convert_label_studio_json(
    tasks: List[Dict[str, Any]],
    *,
    require_consent: bool = True,
    require_pii_redacted: bool = True,
) -> Dict[str, Any]:
    """Convert Label Studio JSON task export into canonical dataset manifest dict."""
    images: List[Dict[str, Any]] = []
    for task in tasks:
        data = task.get("data") or {}
        image_id = str(data.get("image_id") or task.get("id") or "").strip()
        if not image_id:
            raise ValueError("Task missing image_id / id")

        consent_id = str(data.get("consent_id") or "").strip()
        if require_consent and not consent_id:
            raise ValueError(f"Image '{image_id}' missing required consent_id")
        pii_redacted = bool(data.get("pii_redacted", False))
        if require_pii_redacted and not pii_redacted:
            raise ValueError(f"Image '{image_id}' must be pii_redacted=true before training")

        vehicle_category = str(data.get("vehicle_category") or "four_wheeler").strip().lower()
        if vehicle_category not in VALID_VEHICLE_CATEGORIES:
            raise ValueError(f"Invalid vehicle_category '{vehicle_category}' on '{image_id}'")

        annotator_sets: List[Dict[str, Any]] = []
        for ann_obj in task.get("annotations") or []:
            annotator_id = str(ann_obj.get("completed_by") or ann_obj.get("annotator_id") or "annotator_1")
            results = ann_obj.get("result") or []

            # Group choice attributes by region id
            choices_by_id: Dict[str, Dict[str, str]] = {}
            rect_items: List[Dict[str, Any]] = []
            for r in results:
                rtype = r.get("type")
                rid = str(r.get("id") or "")
                if rtype == "rectanglelabels":
                    rect_items.append(r)
                elif rtype == "choices" and rid:
                    from_name = str(r.get("from_name") or "").lower()
                    vals = (r.get("value") or {}).get("choices") or []
                    if vals:
                        choices_by_id.setdefault(rid, {})[from_name] = str(vals[0])

            parsed_boxes: List[Dict[str, Any]] = []
            for r in rect_items:
                val = r.get("value") or {}
                ow = float(r.get("original_width") or data.get("width") or 1000.0)
                oh = float(r.get("original_height") or data.get("height") or 1000.0)
                # Label Studio stores x, y, width, height in percentages (0..100)
                x1 = (float(val.get("x", 0.0)) / 100.0) * ow
                y1 = (float(val.get("y", 0.0)) / 100.0) * oh
                bw = (float(val.get("width", 0.0)) / 100.0) * ow
                bh = (float(val.get("height", 0.0)) / 100.0) * oh
                labels = val.get("rectanglelabels") or []
                raw_lbl = str(labels[0]) if labels else ""
                part, dmg, sev = _parse_ls_label_combo(raw_lbl)

                rid = str(r.get("id") or "")
                extra = choices_by_id.get(rid, {})
                dmg = extra.get("damage_type", dmg)
                sev = extra.get("severity", sev)
                part = extra.get("part_name", part)

                parsed_boxes.append(
                    _validate_annotation(
                        {"part_name": part, "damage_type": dmg, "severity": sev, "bbox": [x1, y1, x1 + bw, y1 + bh]},
                        image_id,
                    )
                )

            annotator_sets.append({"annotator_id": annotator_id, "boxes": parsed_boxes})

        primary_boxes = annotator_sets[0]["boxes"] if annotator_sets else []
        images.append(
            {
                "image_id": image_id,
                "file_path": str(data.get("image") or data.get("file_path") or f"{image_id}.jpg"),
                "vehicle_category": vehicle_category,
                "view_angle": str(data.get("view_angle") or "unknown"),
                "lighting": str(data.get("lighting") or "daylight"),
                "is_undamaged_control": bool(data.get("is_undamaged_control", False)),
                "consent_id": consent_id,
                "source": str(data.get("source") or "internal_staging"),
                "licence": str(data.get("licence") or "CLAIM_SATHI_CONSENTED_FIRST_PARTY"),
                "pii_redacted": pii_redacted,
                "annotations": primary_boxes,
                "annotator_submissions": annotator_sets,
            }
        )

    return {
        "schema_version": "1.0.0",
        "format_source": "label_studio_json",
        "total_images": len(images),
        "double_labelled_count": sum(1 for im in images if len(im["annotator_submissions"]) >= 2),
        "images": images,
    }


def convert_cvat_xml(
    xml_text: str,
    *,
    default_consent_id: Optional[str] = None,
    require_consent: bool = True,
    require_pii_redacted: bool = True,
) -> Dict[str, Any]:
    """Convert CVAT XML export string into canonical dataset manifest dict."""
    # Parse strictly with standard ElementTree (disallow external entity expansion)
    if "<!ENTITY" in xml_text.upper() or "<!DOCTYPE" in xml_text.upper():
        raise ValueError("Unsafe XML DOCTYPE/ENTITY declarations are rejected.")
    root = ET.fromstring(xml_text)

    images: List[Dict[str, Any]] = []
    for img_el in root.findall("image"):
        image_id = str(img_el.attrib.get("id") or img_el.attrib.get("name") or "").strip()
        file_path = str(img_el.attrib.get("name") or f"{image_id}.jpg")
        vehicle_category = str(img_el.attrib.get("vehicle_category") or "four_wheeler").strip().lower()
        consent_id = str(img_el.attrib.get("consent_id") or default_consent_id or "").strip()
        pii_attr = img_el.attrib.get("pii_redacted")
        pii_redacted = str(pii_attr).lower() in ("true", "1", "yes") if pii_attr is not None else False

        if require_consent and not consent_id:
            raise ValueError(f"CVAT image '{image_id}' missing required consent_id")
        if require_pii_redacted and not pii_redacted:
            raise ValueError(f"CVAT image '{image_id}' must be pii_redacted=true before training")
        if vehicle_category not in VALID_VEHICLE_CATEGORIES:
            raise ValueError(f"Invalid vehicle_category '{vehicle_category}' on '{image_id}'")

        boxes_by_annotator: Dict[str, List[Dict[str, Any]]] = {}
        for box_el in img_el.findall("box"):
            attrs = {
                str(a.attrib.get("name") or "").strip().lower(): (a.text or "").strip()
                for a in box_el.findall("attribute")
            }
            part = str(box_el.attrib.get("label") or attrs.get("part_name") or "").strip()
            dmg = attrs.get("damage_type") or "dent"
            sev = attrs.get("severity") or "moderate"
            ann_id = attrs.get("annotator_id") or "annotator_1"
            bbox = [
                float(box_el.attrib["xtl"]),
                float(box_el.attrib["ytl"]),
                float(box_el.attrib["xbr"]),
                float(box_el.attrib["ybr"]),
            ]
            validated = _validate_annotation(
                {"part_name": part, "damage_type": dmg, "severity": sev, "bbox": bbox},
                image_id,
            )
            boxes_by_annotator.setdefault(ann_id, []).append(validated)

        annotator_sets = [
            {"annotator_id": aid, "boxes": blist}
            for aid, blist in sorted(boxes_by_annotator.items())
        ]
        primary_boxes = annotator_sets[0]["boxes"] if annotator_sets else []
        images.append(
            {
                "image_id": image_id,
                "file_path": file_path,
                "vehicle_category": vehicle_category,
                "view_angle": str(img_el.attrib.get("view_angle") or "unknown"),
                "lighting": str(img_el.attrib.get("lighting") or "daylight"),
                "is_undamaged_control": str(img_el.attrib.get("is_undamaged_control", "false")).lower() in ("true", "1"),
                "consent_id": consent_id,
                "source": str(img_el.attrib.get("source") or "internal_staging"),
                "licence": str(img_el.attrib.get("licence") or "CLAIM_SATHI_CONSENTED_FIRST_PARTY"),
                "pii_redacted": pii_redacted,
                "annotations": primary_boxes,
                "annotator_submissions": annotator_sets,
            }
        )

    return {
        "schema_version": "1.0.0",
        "format_source": "cvat_xml",
        "total_images": len(images),
        "double_labelled_count": sum(1 for im in images if len(im["annotator_submissions"]) >= 2),
        "images": images,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Convert Label Studio JSON or CVAT XML to canonical manifest.")
    parser.add_argument("--format", choices=["label_studio", "cvat_xml"], required=True)
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--default-consent-id", default=None)
    args = parser.parse_args(argv)

    if args.format == "label_studio":
        raw = json.loads(args.input.read_text(encoding="utf-8"))
        manifest = convert_label_studio_json(raw)
    else:
        raw_xml = args.input.read_text(encoding="utf-8")
        manifest = convert_cvat_xml(raw_xml, default_consent_id=args.default_consent_id)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"Converted {manifest['total_images']} images ({manifest['double_labelled_count']} double-labelled) -> {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
