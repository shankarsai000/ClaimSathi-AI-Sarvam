"""
Stage 1: File Integrity & Untouched Original Preservation.
Preserves the raw uploaded bytes into storage/evidence/ before any processing,
computes SHA-256 and file size, validates magic header bytes (JPEG, PNG, WEBP),
and verifies decode integrity via both Pillow and OpenCV.
"""

import hashlib
import io
import re
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from uuid import uuid4

from PIL import Image

BASE_DIR = Path(__file__).resolve().parent.parent.parent.parent.parent
DEFAULT_EVIDENCE_STORAGE = BASE_DIR / "storage" / "evidence"


def _sanitize_filename(filename: Optional[str]) -> str:
    """Sanitize client filename against path traversal while keeping safe basename."""
    raw_name = Path((filename or "upload.jpg").replace("\\", "/")).name
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", raw_name).strip("._")
    if not cleaned:
        return "upload.jpg"
    return cleaned


def _detect_magic_format(file_bytes: bytes) -> Tuple[bool, Optional[str], Optional[str]]:
    """Inspect binary magic bytes for JPEG, PNG, or WEBP."""
    if len(file_bytes) >= 3 and file_bytes[:3] == b"\xff\xd8\xff":
        return True, "JPEG", "image/jpeg"
    if len(file_bytes) >= 8 and file_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        return True, "PNG", "image/png"
    if len(file_bytes) >= 12 and file_bytes[:4] == b"RIFF" and file_bytes[8:12] == b"WEBP":
        return True, "WEBP", "image/webp"
    return False, None, None


def run_stage1_file_integrity(
    file_bytes: bytes,
    filename: Optional[str],
    storage_dir: Optional[Path] = None,
    organisation_id: str = "ORG-DEFAULT",
    claim_id: str = "intake",
    evidence_id: Optional[str] = None,
    existing_storage_ref: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Execute Stage 1 File Integrity check:
    1. Preserve untouched original bytes to WORM S3 object storage (unless already stored via presigned PUT or unit-test storage_dir).
    2. Compute server-side SHA-256 hex digest from persisted bytes and record exact file size.
    3. Verify non-zero size, JPEG/PNG/WEBP magic bytes, Pillow verify, and OpenCV imdecode.
    Any failure marks stage1_passed=False and short-circuits pipeline to REJECT.
    """
    safe_name = _sanitize_filename(filename)
    magic_ok, detected_format, detected_mime = _detect_magic_format(file_bytes)
    ev_id = evidence_id or f"EVD-{uuid4().hex[:8].upper()}"

    storage_bucket: Optional[str] = None
    storage_key: Optional[str] = None
    object_version_id: Optional[str] = None
    object_lock_mode: Optional[str] = None
    object_lock_retain_until: Optional[str] = None

    if existing_storage_ref is not None and existing_storage_ref.get("storage_bucket") and existing_storage_ref.get("storage_key"):
        storage_bucket = str(existing_storage_ref["storage_bucket"])
        storage_key = str(existing_storage_ref["storage_key"])
        object_version_id = existing_storage_ref.get("object_version_id")
        object_lock_mode = existing_storage_ref.get("object_lock_mode")
        object_lock_retain_until = existing_storage_ref.get("object_lock_retain_until")
        saved_path_str = f"s3://{storage_bucket}/{storage_key}"
        sha256_hex = str(existing_storage_ref.get("sha256") or hashlib.sha256(file_bytes).hexdigest())
    elif storage_dir is not None:
        target_dir = Path(storage_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        saved_path = target_dir / f"{uuid4().hex[:8]}_{safe_name}"
        saved_path.write_bytes(file_bytes)
        saved_path_str = str(saved_path)
        sha256_hex = hashlib.sha256(file_bytes).hexdigest()
    else:
        import os

        try:
            from ...storage import get_storage_service

            storage = get_storage_service()
            ref = storage.put_original_evidence_sync(
                org_id=organisation_id,
                claim_id=claim_id,
                evidence_id=ev_id,
                filename=safe_name,
                data_bytes=file_bytes,
                content_type=detected_mime or "application/octet-stream",
            )
            saved_path_str = ref.s3_uri
            sha256_hex = ref.sha256
            storage_bucket = ref.bucket
            storage_key = ref.key
            object_version_id = ref.version_id
            object_lock_mode = ref.object_lock_mode
            object_lock_retain_until = ref.object_lock_retain_until
        except Exception:
            if os.getenv("CLAIMSATHI_ALLOW_LOCAL_EVIDENCE_STORAGE", "").strip().lower() != "true":
                raise
            DEFAULT_EVIDENCE_STORAGE.mkdir(parents=True, exist_ok=True)
            saved_path = DEFAULT_EVIDENCE_STORAGE / f"{ev_id}_{safe_name}"
            saved_path.write_bytes(file_bytes)
            saved_path_str = str(saved_path)
            sha256_hex = hashlib.sha256(file_bytes).hexdigest()
            storage_bucket = "local-demo-fallback"
            storage_key = f"{organisation_id}/{claim_id}/{ev_id}_{safe_name}"

    file_size = len(file_bytes)
    storage_meta = {
        "storage_bucket": storage_bucket,
        "storage_key": storage_key,
        "object_version_id": object_version_id,
        "object_lock_mode": object_lock_mode,
        "object_lock_retain_until": object_lock_retain_until,
    }

    if file_size == 0:
        return {
            "stage1_passed": False,
            "sha256": sha256_hex,
            "file_size_bytes": 0,
            "detected_format": None,
            "detected_mime": "application/octet-stream",
            "width": None,
            "height": None,
            "saved_path": saved_path_str,
            "error_code": "EMPTY_FILE",
            "error_reason": "Zero-byte upload",
            **storage_meta,
        }

    if not magic_ok:
        return {
            "stage1_passed": False,
            "sha256": sha256_hex,
            "file_size_bytes": file_size,
            "detected_format": None,
            "detected_mime": "application/octet-stream",
            "width": None,
            "height": None,
            "saved_path": saved_path_str,
            "error_code": "INVALID_MAGIC_BYTES",
            "error_reason": "Invalid MIME/header signature (only JPEG, PNG, WEBP images supported)",
            **storage_meta,
        }

    try:
        import cv2
        import numpy as np
        from .image_sanitizer import ImageSecurityError, inspect_image_dimensions_safely
        from ...config import get_settings

        settings = get_settings()
        try:
            inspect_image_dimensions_safely(
                file_bytes,
                max_pixels=int(settings.max_image_pixels),
                max_dimension=int(settings.max_image_dimension),
            )
        except ImageSecurityError as sec_exc:
            return {
                "stage1_passed": False,
                "sha256": sha256_hex,
                "file_size_bytes": file_size,
                "detected_format": detected_format,
                "detected_mime": detected_mime,
                "width": None,
                "height": None,
                "saved_path": saved_path_str,
                "error_code": sec_exc.code,
                "error_reason": str(sec_exc),
                **storage_meta,
            }

        with Image.open(io.BytesIO(file_bytes)) as verify_img:
            verify_img.verify()
        with Image.open(io.BytesIO(file_bytes)) as img:
            rgb_img = img.convert("RGB")
            width, height = rgb_img.size

        arr = np.frombuffer(file_bytes, dtype=np.uint8)
        bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if bgr is None or bgr.size == 0:
            raise ValueError("OpenCV imdecode returned empty array")
    except Exception as exc:
        return {
            "stage1_passed": False,
            "sha256": sha256_hex,
            "file_size_bytes": file_size,
            "detected_format": detected_format,
            "detected_mime": detected_mime,
            "width": None,
            "height": None,
            "saved_path": saved_path_str,
            "error_code": "DECODE_FAILURE",
            "error_reason": f"Corrupted image bytes failed decoding: {exc}",
            **storage_meta,
        }

    return {
        "stage1_passed": True,
        "sha256": sha256_hex,
        "file_size_bytes": file_size,
        "detected_format": detected_format,
        "detected_mime": detected_mime,
        "width": int(width),
        "height": int(height),
        "saved_path": saved_path_str,
        "error_code": None,
        "error_reason": None,
        **storage_meta,
    }
