"""Multi-Hash (pHash/dHash/wHash orig + mirror) & pgvector 512-d Near-Duplicate Search [S3.7][G-12].

Pure Pillow + Python stdlib `math` so CI and local environments run identically with zero extra ML
dependencies. Supports native PostgreSQL `pgvector` HNSW cosine search when `vector` extension is
available and falls back transparently to `DOUBLE PRECISION[]` org-scoped cosine comparison otherwise.
"""

from __future__ import annotations

import hashlib
import io
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from PIL import Image, ImageOps

EMBEDDING_MODEL_ID = "claimsathi-mscale-rgb-grad-512-v1"
EMBEDDING_DIM = 512

# Precomputed 32x32 1D DCT basis matrix for exact 2D-DCT pHash64
_DCT_N = 32
_DCT_MATRIX: List[List[float]] = [
    [
        (math.sqrt(1.0 / _DCT_N) if u == 0 else math.sqrt(2.0 / _DCT_N))
        * math.cos(((2 * x + 1) * u * math.pi) / (2.0 * _DCT_N))
        for x in range(_DCT_N)
    ]
    for u in range(_DCT_N)
]

_VECTOR_COL_CACHE: Dict[int, bool] = {}


def _open_rgb_image(img_or_bytes: Union[Image.Image, bytes]) -> Image.Image:
    if isinstance(img_or_bytes, Image.Image):
        return ImageOps.exif_transpose(img_or_bytes).convert("RGB")
    with Image.open(io.BytesIO(img_or_bytes)) as img:
        return ImageOps.exif_transpose(img).convert("RGB").copy()


def _phash64_from_rgb(rgb: Image.Image) -> str:
    gray = rgb.convert("L").resize((_DCT_N, _DCT_N), Image.Resampling.LANCZOS)
    pixels = gray.tobytes()
    P = [pixels[i * _DCT_N : (i + 1) * _DCT_N] for i in range(_DCT_N)]
    T = [[0.0] * _DCT_N for _ in range(8)]
    for u in range(8):
        c_u = _DCT_MATRIX[u]
        for j in range(_DCT_N):
            s = 0.0
            for x in range(_DCT_N):
                s += c_u[x] * P[x][j]
            T[u][j] = s
    dct_vals: List[float] = []
    for u in range(8):
        for v in range(8):
            c_v = _DCT_MATRIX[v]
            s = 0.0
            for j in range(_DCT_N):
                s += T[u][j] * c_v[j]
            dct_vals.append(s)
    ac_vals = dct_vals[1:]
    median = sorted(ac_vals)[len(ac_vals) // 2]
    dct_vals[0] = sum(ac_vals) / len(ac_vals)
    bits = 0
    for val in dct_vals:
        bits = (bits << 1) | (1 if val > median else 0)
    return f"{bits:016x}"


def _dhash64_from_rgb(rgb: Image.Image) -> str:
    px = rgb.convert("L").resize((9, 8), Image.Resampling.BILINEAR).tobytes()
    bits = 0
    for r in range(8):
        off = r * 9
        for c in range(8):
            bits = (bits << 1) | (1 if px[off + c] < px[off + c + 1] else 0)
    return f"{bits:016x}"


def _whash64_from_rgb(rgb: Image.Image) -> str:
    b64 = rgb.convert("L").resize((64, 64), Image.Resampling.BILINEAR).tobytes()
    ll: List[float] = []
    for by in range(8):
        for bx in range(8):
            s = 0
            for dy in range(8):
                off = (by * 8 + dy) * 64 + bx * 8
                s += sum(b64[off : off + 8])
            ll.append(s / 64.0)
    median = sorted(ll)[32]
    bits = 0
    for v in ll:
        bits = (bits << 1) | (1 if v > median else 0)
    return f"{bits:016x}"


def _center_norm(arr: Sequence[float]) -> List[float]:
    n = len(arr)
    if n == 0:
        return []
    mean = sum(arr) / n
    centered = [x - mean for x in arr]
    norm = math.sqrt(sum(x * x for x in centered)) or 1.0
    return [x / norm for x in centered]


def _soft_rgb_hist216(im: Image.Image) -> List[float]:
    px = im.resize((64, 64), Image.Resampling.BILINEAR).tobytes()
    bins = [0.0] * 216
    scale = 5.0 / 255.0
    for i in range(0, len(px), 3):
        rf = px[i] * scale
        gf = px[i + 1] * scale
        bf = px[i + 2] * scale
        r0 = min(4, int(rf))
        g0 = min(4, int(gf))
        b0 = min(4, int(bf))
        dr = rf - r0
        dg = gf - g0
        db = bf - b0
        r1, g1, b1 = r0 + 1, g0 + 1, b0 + 1
        w00 = (1.0 - dr) * (1.0 - dg)
        w01 = (1.0 - dr) * dg
        w10 = dr * (1.0 - dg)
        w11 = dr * dg
        bins[r0 * 36 + g0 * 6 + b0] += w00 * (1.0 - db)
        bins[r0 * 36 + g0 * 6 + b1] += w00 * db
        bins[r0 * 36 + g1 * 6 + b0] += w01 * (1.0 - db)
        bins[r0 * 36 + g1 * 6 + b1] += w01 * db
        bins[r1 * 36 + g0 * 6 + b0] += w10 * (1.0 - db)
        bins[r1 * 36 + g0 * 6 + b1] += w10 * db
        bins[r1 * 36 + g1 * 6 + b0] += w11 * (1.0 - db)
        bins[r1 * 36 + g1 * 6 + b1] += w11 * db
    return _center_norm([x ** 0.65 for x in bins])


def _embedding512_from_rgb(rgb: Image.Image) -> List[float]:
    """512-d unit-normalized zero-mean multi-scale RGB + gradient + opponent descriptor.

    Layout:
      [0..215]   216-d soft-binned 6x6x6 RGB histogram (full frame, power 0.65, zero-mean)
      [216..431] 216-d soft-binned 6x6x6 RGB histogram (center 70% crop, power 0.65, zero-mean)
      [432..463]  32-d mirror-invariant gradient orientation (16) + magnitude (16)
      [464..495]  32-d opponent chrominance (R-G 16 + (R+G)/2-B 16)
      [496..511]  16-d coarse 4x4 zero-mean luminance structure
    """
    w, h = rgb.size
    cx0, cy0, cx1, cy1 = int(w * 0.15), int(h * 0.15), int(w * 0.85), int(h * 0.85)
    center = rgb.crop((cx0, cy0, max(cx0 + 1, cx1), max(cy0 + 1, cy1)))
    h_full = _soft_rgb_hist216(rgb)
    h_cen = _soft_rgb_hist216(center)

    g64 = rgb.convert("L").resize((64, 64), Image.Resampling.BILINEAR).tobytes()
    ori = [0.0] * 16
    mhist = [0.0] * 16
    for y in range(1, 63):
        row = y * 64
        for x in range(1, 63):
            gx = g64[row + x + 1] - g64[row + x - 1]
            gy = g64[row + 64 + x] - g64[row - 64 + x]
            mag = math.hypot(gx, gy)
            if mag > 2.0:
                ang = math.atan2(abs(gy), abs(gx))
                ori[min(15, int(ang / (math.pi * 0.5) * 16.0))] += mag
                mhist[min(15, int(min(mag, 255.0) / 16.0))] += 1.0
    g32 = _center_norm(ori) + _center_norm(mhist)
    g32n = math.sqrt(sum(x * x for x in g32)) or 1.0
    g32 = [x / g32n for x in g32]

    px48 = rgb.resize((48, 48), Image.Resampling.BILINEAR).tobytes()
    rg_b = [0.0] * 16
    by_b = [0.0] * 16
    for i in range(0, len(px48), 3):
        r, gr, bl = px48[i], px48[i + 1], px48[i + 2]
        rg_b[min(15, max(0, int(((r - gr) + 255.0) / 510.0 * 16.0)))] += 1.0
        by_b[min(15, max(0, int((((r + gr) * 0.5 - bl) + 255.0) / 510.0 * 16.0)))] += 1.0
    opp = _center_norm([x ** 0.65 for x in rg_b]) + _center_norm([x ** 0.65 for x in by_b])
    opn = math.sqrt(sum(x * x for x in opp)) or 1.0
    opp = [x / opn for x in opp]

    g4 = rgb.convert("L").resize((4, 4), Image.Resampling.BILINEAR).tobytes()
    s16 = _center_norm(list(g4))

    vec = (
        [x * 1.5 for x in h_full]
        + [x * 1.8 for x in h_cen]
        + [x * 0.7 for x in g32]
        + [x * 0.7 for x in opp]
        + [x * 0.35 for x in s16]
    )
    vn = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [round(x / vn, 6) for x in vec]


def compute_phash64(img_or_bytes: Union[Image.Image, bytes]) -> Optional[str]:
    try:
        return _phash64_from_rgb(_open_rgb_image(img_or_bytes))
    except Exception:
        return None


def compute_dhash64(img_or_bytes: Union[Image.Image, bytes]) -> Optional[str]:
    try:
        return _dhash64_from_rgb(_open_rgb_image(img_or_bytes))
    except Exception:
        return None


def compute_whash64(img_or_bytes: Union[Image.Image, bytes]) -> Optional[str]:
    try:
        return _whash64_from_rgb(_open_rgb_image(img_or_bytes))
    except Exception:
        return None


def compute_perceptual_embedding_512(img_or_bytes: Union[Image.Image, bytes]) -> Optional[List[float]]:
    try:
        return _embedding512_from_rgb(_open_rgb_image(img_or_bytes))
    except Exception:
        return None


def compute_image_fingerprints(
    image_bytes: bytes,
    *,
    sha256_override: Optional[str] = None,
) -> Dict[str, Any]:
    """Compute SHA-256, multi-hash (pHash/dHash/wHash orig + mirror), and 512-d embeddings."""
    sha_hex = sha256_override or hashlib.sha256(image_bytes).hexdigest()
    try:
        rgb = _open_rgb_image(image_bytes)
        mir = ImageOps.mirror(rgb)
        return {
            "sha256": sha_hex,
            "phash": _phash64_from_rgb(rgb),
            "dhash": _dhash64_from_rgb(rgb),
            "whash": _whash64_from_rgb(rgb),
            "phash_mirrored": _phash64_from_rgb(mir),
            "dhash_mirrored": _dhash64_from_rgb(mir),
            "whash_mirrored": _whash64_from_rgb(mir),
            "embedding": _embedding512_from_rgb(rgb),
            "embedding_mirrored": _embedding512_from_rgb(mir),
            "embedding_model": EMBEDDING_MODEL_ID,
        }
    except Exception:
        return {
            "sha256": sha_hex,
            "phash": None,
            "dhash": None,
            "whash": None,
            "phash_mirrored": None,
            "dhash_mirrored": None,
            "whash_mirrored": None,
            "embedding": None,
            "embedding_mirrored": None,
            "embedding_model": EMBEDDING_MODEL_ID,
        }


def hamming_distance_hex(a: Optional[str], b: Optional[str]) -> Optional[int]:
    if not a or not b:
        return None
    sa = a.strip()
    sb = b.strip()
    if len(sa) != 16 or len(sb) != 16:
        return None
    try:
        return (int(sa, 16) ^ int(sb, 16)).bit_count()
    except ValueError:
        return None


def cosine_similarity(a: Optional[Sequence[float]], b: Optional[Sequence[float]]) -> Optional[float]:
    if not a or not b or len(a) != len(b):
        return None
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0.0 or nb <= 0.0:
        return None
    return dot / math.sqrt(na * nb)


def _block_cosine(a: Sequence[float], a_slice: slice, b: Sequence[float], b_slice: slice) -> float:
    sa = a[a_slice]
    sb = b[b_slice]
    return float(cosine_similarity(sa, sb) or 0.0)


def match_fingerprints_in_memory(
    query_fp: Dict[str, Any],
    candidates: Sequence[Dict[str, Any]],
    *,
    phash_max: int = 10,
    dhash_max: int = 10,
    whash_max: int = 10,
    cosine_min: float = 0.88,
    center_crop_cosine_min: float = 0.94,
    exclude_evidence_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Compare query fingerprint bundle against candidates across SHA-256, 6 hashes, and 512-d vectors."""
    q_sha = (query_fp.get("sha256") or "").strip().lower()
    q_emb = query_fp.get("embedding")
    q_emb_mir = query_fp.get("embedding_mirrored")

    best_hash_hit: Optional[Tuple[int, str, Dict[str, Any]]] = None
    best_vec_hit: Optional[Tuple[float, str, Dict[str, Any]]] = None
    best_cosine_seen = 0.0
    best_hamming_seen: Optional[int] = None

    for cand in candidates:
        cand_eid = cand.get("evidence_id")
        if exclude_evidence_id and cand_eid == exclude_evidence_id:
            continue

        c_sha = (cand.get("sha256") or cand.get("sha256_hash") or "").strip().lower()
        if q_sha and c_sha and q_sha == c_sha:
            return {
                "matched": True,
                "match_kind": "exact_sha256",
                "matched_evidence_id": cand_eid,
                "matched_claim_id": cand.get("claim_id"),
                "matched_organisation_id": cand.get("organisation_id"),
                "best_hamming": 0,
                "best_hash_type": "sha256",
                "best_cosine": 1.0,
                "reason_code": "EXACT_DUPLICATE_SHA256",
            }

        hash_checks = (
            ("phash", query_fp.get("phash"), cand.get("phash") or cand.get("perceptual_hash"), phash_max),
            ("phash_mirrored", query_fp.get("phash"), cand.get("phash_mirrored"), phash_max),
            ("dhash", query_fp.get("dhash"), cand.get("dhash"), dhash_max),
            ("dhash_mirrored", query_fp.get("dhash"), cand.get("dhash_mirrored"), dhash_max),
            ("whash", query_fp.get("whash"), cand.get("whash"), whash_max),
            ("whash_mirrored", query_fp.get("whash"), cand.get("whash_mirrored"), whash_max),
        )
        for h_type, qh, ch, limit in hash_checks:
            dist = hamming_distance_hex(qh, ch)
            if dist is None:
                continue
            if best_hamming_seen is None or dist < best_hamming_seen:
                best_hamming_seen = dist
            if dist <= limit:
                if best_hash_hit is None or dist < best_hash_hit[0]:
                    best_hash_hit = (dist, h_type, cand)

        c_emb = cand.get("embedding")
        c_emb_mir = cand.get("embedding_mirrored")
        for v_kind, qv, cv in (
            ("embedding", q_emb, c_emb),
            ("embedding_mirrored", q_emb, c_emb_mir),
            ("embedding_mirrored_q", q_emb_mir, c_emb),
        ):
            sim = cosine_similarity(qv, cv)
            if sim is None:
                continue
            if sim > best_cosine_seen:
                best_cosine_seen = sim
            crop_cross_hit = False
            if sim >= (cosine_min - 0.04) and qv and cv and len(qv) == EMBEDDING_DIM and len(cv) == EMBEDDING_DIM:
                # Heavy center-crop invariance check: cropped query full-hist vs original center-crop hist
                c_cross = max(
                    _block_cosine(qv, slice(0, 216), cv, slice(216, 432)),
                    _block_cosine(qv, slice(216, 432), cv, slice(0, 216)),
                )
                if c_cross >= center_crop_cosine_min:
                    crop_cross_hit = True
            if sim >= cosine_min or crop_cross_hit:
                if best_vec_hit is None or sim > best_vec_hit[0]:
                    best_vec_hit = (sim, v_kind, cand)

    if best_hash_hit is not None:
        dist, h_type, cand = best_hash_hit
        return {
            "matched": True,
            "match_kind": "multi_hash",
            "matched_evidence_id": cand.get("evidence_id"),
            "matched_claim_id": cand.get("claim_id"),
            "matched_organisation_id": cand.get("organisation_id"),
            "best_hamming": dist,
            "best_hash_type": h_type,
            "best_cosine": round(best_cosine_seen, 4),
            "reason_code": f"MULTI_HASH_NEAR_DUPLICATE_{h_type.upper()}",
        }

    if best_vec_hit is not None:
        sim, v_kind, cand = best_vec_hit
        return {
            "matched": True,
            "match_kind": "embedding_vector",
            "matched_evidence_id": cand.get("evidence_id"),
            "matched_claim_id": cand.get("claim_id"),
            "matched_organisation_id": cand.get("organisation_id"),
            "best_hamming": best_hamming_seen,
            "best_hash_type": v_kind,
            "best_cosine": round(sim, 4),
            "reason_code": "EMBEDDING_NEAR_DUPLICATE",
        }

    return {
        "matched": False,
        "match_kind": None,
        "matched_evidence_id": None,
        "matched_claim_id": None,
        "matched_organisation_id": None,
        "best_hamming": best_hamming_seen,
        "best_hash_type": None,
        "best_cosine": round(best_cosine_seen, 4),
        "reason_code": None,
    }


def _to_pgvector_literal(vec: Optional[Sequence[float]]) -> Optional[str]:
    if not vec:
        return None
    return "[" + ",".join(f"{float(x):.6f}" for x in vec) + "]"


def _parse_vector_col(raw: Any) -> Optional[List[float]]:
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)):
        return [float(x) for x in raw]
    if isinstance(raw, str):
        s = raw.strip().strip("[]")
        if not s:
            return None
        try:
            return [float(p) for p in s.split(",")]
        except ValueError:
            return None
    return None


async def _is_pgvector_column(conn: Any) -> bool:
    key = id(conn.get_settings) if hasattr(conn, "get_settings") else 0
    # Cache per DSN via information_schema (fast single lookup)
    from ..database import get_database_url

    cache_key = hash(get_database_url())
    if cache_key in _VECTOR_COL_CACHE:
        return _VECTOR_COL_CACHE[cache_key]
    udt_name = await conn.fetchval(
        """
        SELECT udt_name
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'evidence_fingerprints'
          AND column_name = 'embedding'
        """
    )
    is_vec = str(udt_name or "").lower() == "vector"
    _VECTOR_COL_CACHE[cache_key] = is_vec
    return is_vec


async def is_org_cross_sharing_enabled(organisation_id: str) -> bool:
    from ..database import get_db_tx

    async with get_db_tx() as conn:
        val = await conn.fetchval(
            "SELECT cross_org_duplicate_sharing_enabled FROM organisations WHERE id = $1",
            organisation_id,
        )
        return bool(val)


async def set_org_cross_sharing_enabled(organisation_id: str, enabled: bool) -> None:
    from ..database import get_db_tx

    async with get_db_tx() as conn:
        await conn.execute(
            "UPDATE organisations SET cross_org_duplicate_sharing_enabled = $2 WHERE id = $1",
            organisation_id,
            bool(enabled),
        )


async def store_evidence_fingerprint(
    *,
    evidence_id: str,
    organisation_id: str,
    claim_id: Optional[str],
    fp_bundle: Dict[str, Any],
    device_fp: Optional[Dict[str, Any]] = None,
) -> None:
    """Persist multi-hash + 512-d embeddings + device fingerprint into `evidence_fingerprints`."""
    from ..database import get_db_tx

    dev = device_fp or {}
    emb = fp_bundle.get("embedding")
    emb_mir = fp_bundle.get("embedding_mirrored")

    async with get_db_tx() as conn:
        use_pgvec = await _is_pgvector_column(conn)
        if use_pgvec:
            await conn.execute(
                """
                INSERT INTO evidence_fingerprints (
                    evidence_id, organisation_id, claim_id, sha256,
                    phash, dhash, whash, phash_mirrored, dhash_mirrored, whash_mirrored,
                    embedding, embedding_mirrored, embedding_model,
                    device_fingerprint_hash, device_make, device_model, device_user_agent
                ) VALUES (
                    $1, $2, $3, $4,
                    $5, $6, $7, $8, $9, $10,
                    $11::vector, $12::vector, $13,
                    $14, $15, $16, $17
                )
                ON CONFLICT (evidence_id) DO UPDATE SET
                    sha256 = EXCLUDED.sha256,
                    phash = EXCLUDED.phash,
                    dhash = EXCLUDED.dhash,
                    whash = EXCLUDED.whash,
                    phash_mirrored = EXCLUDED.phash_mirrored,
                    dhash_mirrored = EXCLUDED.dhash_mirrored,
                    whash_mirrored = EXCLUDED.whash_mirrored,
                    embedding = EXCLUDED.embedding,
                    embedding_mirrored = EXCLUDED.embedding_mirrored,
                    device_fingerprint_hash = EXCLUDED.device_fingerprint_hash,
                    device_make = EXCLUDED.device_make,
                    device_model = EXCLUDED.device_model,
                    device_user_agent = EXCLUDED.device_user_agent
                """,
                evidence_id,
                organisation_id,
                claim_id,
                str(fp_bundle.get("sha256") or ""),
                fp_bundle.get("phash"),
                fp_bundle.get("dhash"),
                fp_bundle.get("whash"),
                fp_bundle.get("phash_mirrored"),
                fp_bundle.get("dhash_mirrored"),
                fp_bundle.get("whash_mirrored"),
                _to_pgvector_literal(emb),
                _to_pgvector_literal(emb_mir),
                str(fp_bundle.get("embedding_model") or EMBEDDING_MODEL_ID),
                dev.get("device_fingerprint_hash"),
                dev.get("device_make"),
                dev.get("device_model"),
                dev.get("device_user_agent"),
            )
        else:
            await conn.execute(
                """
                INSERT INTO evidence_fingerprints (
                    evidence_id, organisation_id, claim_id, sha256,
                    phash, dhash, whash, phash_mirrored, dhash_mirrored, whash_mirrored,
                    embedding, embedding_mirrored, embedding_model,
                    device_fingerprint_hash, device_make, device_model, device_user_agent
                ) VALUES (
                    $1, $2, $3, $4,
                    $5, $6, $7, $8, $9, $10,
                    $11::double precision[], $12::double precision[], $13,
                    $14, $15, $16, $17
                )
                ON CONFLICT (evidence_id) DO UPDATE SET
                    sha256 = EXCLUDED.sha256,
                    phash = EXCLUDED.phash,
                    dhash = EXCLUDED.dhash,
                    whash = EXCLUDED.whash,
                    phash_mirrored = EXCLUDED.phash_mirrored,
                    dhash_mirrored = EXCLUDED.dhash_mirrored,
                    whash_mirrored = EXCLUDED.whash_mirrored,
                    embedding = EXCLUDED.embedding,
                    embedding_mirrored = EXCLUDED.embedding_mirrored,
                    device_fingerprint_hash = EXCLUDED.device_fingerprint_hash,
                    device_make = EXCLUDED.device_make,
                    device_model = EXCLUDED.device_model,
                    device_user_agent = EXCLUDED.device_user_agent
                """,
                evidence_id,
                organisation_id,
                claim_id,
                str(fp_bundle.get("sha256") or ""),
                fp_bundle.get("phash"),
                fp_bundle.get("dhash"),
                fp_bundle.get("whash"),
                fp_bundle.get("phash_mirrored"),
                fp_bundle.get("dhash_mirrored"),
                fp_bundle.get("whash_mirrored"),
                [float(x) for x in emb] if emb else None,
                [float(x) for x in emb_mir] if emb_mir else None,
                str(fp_bundle.get("embedding_model") or EMBEDDING_MODEL_ID),
                dev.get("device_fingerprint_hash"),
                dev.get("device_make"),
                dev.get("device_model"),
                dev.get("device_user_agent"),
            )


async def get_claim_device_fingerprints(
    organisation_id: str,
    claim_id: Optional[str],
) -> List[Dict[str, Any]]:
    if not claim_id:
        return []
    from ..database import get_db_tx

    async with get_db_tx() as conn:
        rows = await conn.fetch(
            """
            SELECT evidence_id, device_fingerprint_hash, device_make, device_model, device_user_agent
            FROM evidence_fingerprints
            WHERE organisation_id = $1 AND claim_id = $2
            ORDER BY created_at ASC
            """,
            organisation_id,
            claim_id,
        )
        return [dict(r) for r in rows]


async def find_near_duplicates(
    *,
    organisation_id: str,
    query_fp: Dict[str, Any],
    exclude_evidence_id: Optional[str] = None,
    phash_max: Optional[int] = None,
    dhash_max: Optional[int] = None,
    whash_max: Optional[int] = None,
    cosine_min: Optional[float] = None,
    center_crop_cosine_min: Optional[float] = None,
) -> Dict[str, Any]:
    """Search `evidence_fingerprints` scoped strictly to `organisation_id` unless cross-org opt-in is enabled."""
    from ..config import get_settings
    from ..database import get_db_tx

    settings = get_settings()
    p_lim = int(phash_max if phash_max is not None else settings.dup_phash_max_hamming)
    d_lim = int(dhash_max if dhash_max is not None else settings.dup_dhash_max_hamming)
    w_lim = int(whash_max if whash_max is not None else settings.dup_whash_max_hamming)
    c_min = float(cosine_min if cosine_min is not None else settings.dup_embedding_cosine_threshold)
    cc_min = float(
        center_crop_cosine_min if center_crop_cosine_min is not None else settings.dup_center_crop_cosine_threshold
    )

    async with get_db_tx() as conn:
        caller_shares = bool(
            await conn.fetchval(
                "SELECT cross_org_duplicate_sharing_enabled FROM organisations WHERE id = $1",
                organisation_id,
            )
        )
        use_pgvec = await _is_pgvector_column(conn)
        if caller_shares:
            scope_sql = """
                (
                    f.organisation_id = $1
                    OR EXISTS (
                        SELECT 1 FROM organisations o
                        WHERE o.id = f.organisation_id
                          AND o.cross_org_duplicate_sharing_enabled = TRUE
                    )
                )
            """
        else:
            scope_sql = "f.organisation_id = $1"

        rows = await conn.fetch(
            f"""
            SELECT f.evidence_id, f.organisation_id, f.claim_id, f.sha256,
                   f.phash, f.dhash, f.whash, f.phash_mirrored, f.dhash_mirrored, f.whash_mirrored,
                   f.embedding, f.embedding_mirrored
            FROM evidence_fingerprints f
            WHERE {scope_sql}
            ORDER BY f.created_at ASC
            """,
            organisation_id,
        )

    candidates: List[Dict[str, Any]] = []
    for r in rows:
        candidates.append(
            {
                "evidence_id": r["evidence_id"],
                "organisation_id": r["organisation_id"],
                "claim_id": r["claim_id"],
                "sha256": str(r["sha256"] or "").strip(),
                "phash": str(r["phash"]).strip() if r["phash"] else None,
                "dhash": str(r["dhash"]).strip() if r["dhash"] else None,
                "whash": str(r["whash"]).strip() if r["whash"] else None,
                "phash_mirrored": str(r["phash_mirrored"]).strip() if r["phash_mirrored"] else None,
                "dhash_mirrored": str(r["dhash_mirrored"]).strip() if r["dhash_mirrored"] else None,
                "whash_mirrored": str(r["whash_mirrored"]).strip() if r["whash_mirrored"] else None,
                "embedding": _parse_vector_col(r["embedding"]),
                "embedding_mirrored": _parse_vector_col(r["embedding_mirrored"]),
            }
        )

    result = match_fingerprints_in_memory(
        query_fp,
        candidates,
        phash_max=p_lim,
        dhash_max=d_lim,
        whash_max=w_lim,
        cosine_min=c_min,
        center_crop_cosine_min=cc_min,
        exclude_evidence_id=exclude_evidence_id,
    )
    result["vector_backend"] = "pgvector_hnsw" if use_pgvec else "double_precision_array"
    result["cross_org_sharing_active"] = caller_shares
    result["candidates_checked"] = len(candidates)
    return result
