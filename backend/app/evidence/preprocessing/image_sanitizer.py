"""Upload Bomb Protection & Clean RGB Working-Copy Re-Encoder [S2.9][G-19].

Inspects header dimensions BEFORE full pixel decode to block decompression bombs
(> 40 MP or > 8192px side) and oversized payloads (> 15 MB), validates strict filenames
against path traversal, and emits a stripped lossless RGB PNG working copy for ML
inference while preserving the untouched original in WORM object storage.
"""

from __future__ import annotations

import io
import struct
from typing import Optional, Tuple

from PIL import Image

MAX_IMAGE_BYTES = 15 * 1024 * 1024  # 15 MB
MAX_IMAGE_PIXELS = 40_000_000  # 40 MP
MAX_IMAGE_DIMENSION = 8192  # 8192 px per side


class ImageSecurityError(ValueError):
    """Structured security rejection error for unsafe image uploads."""

    def __init__(self, message: str, *, code: str, http_status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status


def validate_strict_filename(filename: Optional[str]) -> str:
    """Reject filenames containing path traversal or directory separators."""
    raw = (filename or "upload.jpg").strip()
    if not raw:
        return "upload.jpg"
    if "\x00" in raw or ".." in raw or "/" in raw or "\\" in raw:
        raise ImageSecurityError(
            "Invalid filename: path traversal or directory separators are not allowed.",
            code="PATH_TRAVERSAL_FILENAME",
            http_status=400,
        )
    return raw


def _peek_png_dimensions(data: bytes) -> Optional[Tuple[int, int]]:
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        width, height = struct.unpack(">II", data[16:24])
        return int(width), int(height)
    return None


def _peek_jpeg_dimensions(data: bytes) -> Optional[Tuple[int, int]]:
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None
    idx = 2
    n = len(data)
    sof_markers = {
        0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
        0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
    }
    while idx < n - 1:
        if data[idx] != 0xFF:
            idx += 1
            continue
        while idx < n and data[idx] == 0xFF:
            idx += 1
        if idx >= n:
            break
        marker = data[idx]
        idx += 1
        if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
            continue
        if idx + 2 > n:
            break
        seg_len = struct.unpack(">H", data[idx : idx + 2])[0]
        if seg_len < 2 or idx + seg_len > n:
            break
        if marker in sof_markers and seg_len >= 7:
            height, width = struct.unpack(">HH", data[idx + 3 : idx + 7])
            return int(width), int(height)
        idx += seg_len
    return None


def _peek_webp_dimensions(data: bytes) -> Optional[Tuple[int, int]]:
    if len(data) < 30 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    chunk_type = data[12:16]
    if chunk_type == b"VP8X" and len(data) >= 30:
        width = 1 + int.from_bytes(data[24:27], "little")
        height = 1 + int.from_bytes(data[27:30], "little")
        return width, height
    if chunk_type == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
        b0, b1, b2, b3 = data[21], data[22], data[23], data[24]
        width = 1 + (((b1 & 0x3F) << 8) | b0)
        height = 1 + (((b3 & 0x0F) << 10) | (b2 << 2) | ((b1 & 0xC0) >> 6))
        return width, height
    if chunk_type == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
        width = struct.unpack("<H", data[26:28])[0] & 0x3FFF
        height = struct.unpack("<H", data[28:30])[0] & 0x3FFF
        return int(width), int(height)
    return None


def _peek_header_dimensions(file_bytes: bytes) -> Optional[Tuple[int, int, str]]:
    dims = _peek_png_dimensions(file_bytes)
    if dims:
        return dims[0], dims[1], "PNG"
    dims = _peek_jpeg_dimensions(file_bytes)
    if dims:
        return dims[0], dims[1], "JPEG"
    dims = _peek_webp_dimensions(file_bytes)
    if dims:
        return dims[0], dims[1], "WEBP"
    return None


def _assert_dimension_bounds(
    width: int,
    height: int,
    *,
    max_pixels: int,
    max_dimension: int,
) -> None:
    if width <= 0 or height <= 0:
        raise ImageSecurityError(
            "Invalid image dimensions (width and height must be positive).",
            code="INVALID_DIMENSIONS",
            http_status=422,
        )
    if width > max_dimension or height > max_dimension:
        raise ImageSecurityError(
            f"Image dimensions ({width}x{height}) exceed maximum allowed edge length ({max_dimension}px).",
            code="DIMENSION_LIMIT_EXCEEDED",
            http_status=422,
        )
    if width * height > max_pixels:
        raise ImageSecurityError(
            f"Image pixel count ({width * height:,}) exceeds decompression-bomb limit ({max_pixels:,} pixels).",
            code="DECOMPRESSION_BOMB_PIXELS",
            http_status=422,
        )


def inspect_image_dimensions_safely(
    file_bytes: bytes,
    *,
    max_bytes: int = MAX_IMAGE_BYTES,
    max_pixels: int = MAX_IMAGE_PIXELS,
    max_dimension: int = MAX_IMAGE_DIMENSION,
) -> Tuple[int, int, str]:
    """
    Validate byte cap and header dimensions BEFORE full pixel decompression.
    Raises `ImageSecurityError` (`413` size, `422` bomb/dimensions, `400` invalid header).
    """
    if len(file_bytes) > max_bytes:
        raise ImageSecurityError(
            f"Uploaded image ({len(file_bytes)} bytes) exceeds maximum allowed limit of {max_bytes // (1024 * 1024)} MB.",
            code="IMAGE_TOO_LARGE",
            http_status=413,
        )

    peeked = _peek_header_dimensions(file_bytes)
    if peeked is not None:
        w, h, fmt = peeked
        _assert_dimension_bounds(w, h, max_pixels=max_pixels, max_dimension=max_dimension)

    prev_max = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = max_pixels
    try:
        with Image.open(io.BytesIO(file_bytes)) as img:
            w, h = img.size
            fmt = (img.format or (peeked[2] if peeked else "UNKNOWN")).upper()
            _assert_dimension_bounds(w, h, max_pixels=max_pixels, max_dimension=max_dimension)
            return int(w), int(h), fmt
    except ImageSecurityError:
        raise
    except Image.DecompressionBombError as exc:
        raise ImageSecurityError(
            f"Decompression bomb rejected: {exc}",
            code="DECOMPRESSION_BOMB_PIXELS",
            http_status=422,
        ) from exc
    except Exception as exc:
        raise ImageSecurityError(
            f"Unable to safely inspect image header: {exc}",
            code="INVALID_IMAGE_HEADER",
            http_status=400,
        ) from exc
    finally:
        Image.MAX_IMAGE_PIXELS = prev_max


def reencode_clean_rgb_working_copy(
    file_bytes: bytes,
    *,
    max_bytes: int = MAX_IMAGE_BYTES,
    max_pixels: int = MAX_IMAGE_PIXELS,
    max_dimension: int = MAX_IMAGE_DIMENSION,
) -> Tuple[bytes, int, int]:
    """
    Decode a validated image and re-encode strictly from raw RGB pixel bytes into a clean
    lossless PNG with ZERO EXIF, XMP, ICC profiles, comments, or trailing container bytes.
    """
    width, height, _ = inspect_image_dimensions_safely(
        file_bytes,
        max_bytes=max_bytes,
        max_pixels=max_pixels,
        max_dimension=max_dimension,
    )

    prev_max = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = max_pixels
    try:
        with Image.open(io.BytesIO(file_bytes)) as img:
            rgb = img.convert("RGB")
            clean_img = Image.frombytes("RGB", rgb.size, rgb.tobytes())
        out = io.BytesIO()
        clean_img.save(out, format="PNG", optimize=False)
        return out.getvalue(), width, height
    except Image.DecompressionBombError as exc:
        raise ImageSecurityError(
            f"Decompression bomb rejected during decode: {exc}",
            code="DECOMPRESSION_BOMB_PIXELS",
            http_status=422,
        ) from exc
    finally:
        Image.MAX_IMAGE_PIXELS = prev_max
