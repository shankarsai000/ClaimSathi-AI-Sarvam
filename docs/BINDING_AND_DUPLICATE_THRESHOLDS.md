# Binding Signals & Near-Duplicate Threshold Calibration (`S3.6`, `S3.7`, `G-12`)

> Engineering guidance & empirical calibration note for Stage 3 Trust Layer.
> All binding anomalies and near-duplicate hits route to **`REVIEW`** with explicit reason codes and **never** trigger automated claim decline.

---

## 1. Multi-Modal Fraud Binding Thresholds (`backend/app/evidence/binding_signals.py`)

| Signal | Rule / Formula | Threshold | Outcome on Anomaly | False-Positive Guard |
|---|---|---|---|---|
| **Plate (ANPR vs Claimed)** | Levenshtein distance on alphanumeric uppercase + Indian OCR confusable map (`O↔0`, `I/L↔1`, `B↔8`, `S↔5`, `Z↔2`) | `raw == 0` → `MATCH`<br>`confusable == 0 & raw <= 2` → `FUZZY_MATCH_PASS`<br>`raw == 1` or `confusable == 1` → `REVIEW_1CHAR_DIFF`<br>`>= 2` non-confusable → `PLATE_MISMATCH_REVIEW` | `REVIEW` (`PLATE_1CHAR_DIFF_REVIEW`, `PLATE_MISMATCH_REVIEW`, or `PLATE_UNREADABLE_REVIEW` on wide shots) | Linked `close_up` shots and generic frames without `wide_with_plate` role are exempt from `PLATE_UNREADABLE_REVIEW`. |
| **Place (GPS vs Stated Location)** | Haversine great-circle distance vs offline Indian city/locality centroid catalog (80+ hubs) | `max_location_radius_km = 50.0` km | `REVIEW` (`PLACE_MISMATCH_REVIEW`) | Missing GPS coordinates or unrecognized locality returns `PLACE_UNAVAILABLE` (no false flag). |
| **Time (Capture vs Incident Date)** | UTC delta from stated `incident_date` + upload delay check (`max_fast_track_upload_delay_sec = 300`) | `max_capture_before_incident_hours = 12` h<br>`max_capture_after_incident_days = 30` d | `REVIEW` (`TIME_MISMATCH_REVIEW` / `TIME_DELAYED_UPLOAD_REVIEW`) | Missing EXIF/client timestamp returns `TIME_UNAVAILABLE` (no false flag). |
| **Device Consistency** | Normalized EXIF `(Make, Model)` comparison across frames in the same claim session | Incompatible hardware make or model between two frames | `REVIEW` (`DEVICE_MISMATCH_REVIEW`) | Frames with stripped EXIF (e.g., PWA canvas snapshots) return `DEVICE_METADATA_ABSENT` (no false flag). |

All thresholds are configurable via `backend/app/config.py` (`Settings`).

---

## 2. Multi-Hash + 512-d Vector Near-Duplicate Architecture (`backend/app/evidence/duplicate_search.py`)

### Fingerprint Stored per Evidence Image (`evidence_fingerprints`, Alembic `0013`)
- **Exact:** `sha256` (`CHAR(64)`)
- **Multi-hash (6 × 64-bit):** `pHash`, `dHash`, `wHash` (3-level Haar LL) on **both** original and horizontally mirrored orientations
- **512-d unit-normalized visual descriptor (`claimsathi-mscale-rgb-grad-512-v1`):**
  - `[0..215]`: 216-d trilinear soft-binned `6×6×6` RGB histogram (full frame, power `0.65`, zero-mean, weight `1.5`)
  - `[216..431]`: 216-d trilinear soft-binned `6×6×6` RGB histogram (center 70% crop, power `0.65`, zero-mean, weight `1.8`)
  - `[432..463]`: 32-d mirror-invariant gradient orientation (`16` bins `atan2(|gy|,|gx|)`) + magnitude (`16` bins) (weight `0.7`)
  - `[464..495]`: 32-d zero-mean opponent chrominance (`R-G` + `(R+G)/2-B`) (weight `0.7`)
  - `[496..511]`: 16-d coarse `4×4` zero-mean luminance structure (weight `0.35`)
- **Vector backend:** Native PostgreSQL `pgvector` `vector(512)` with `HNSW (vector_cosine_ops)` indexes on CI (`pgvector/pgvector:pg16`) and production, with automatic `DOUBLE PRECISION[]` fallback for local Windows PostgreSQL installations lacking the `pgvector` binary extension.
- **Tenant isolation:** Queries are strictly scoped to `organisation_id` (`FORCE ROW LEVEL SECURITY` on `claimsathi_app`). Cross-organisation matching is disabled by default (`organisations.cross_org_duplicate_sharing_enabled = FALSE`) and only activates when **both** organisations explicitly opt in under contract.

### Active Thresholds
| Check | Setting | Value |
|---|---|---|
| `pHash` (orig & mirror) Hamming distance | `dup_phash_max_hamming` | `<= 10` / 64 bits |
| `dHash` (orig & mirror) Hamming distance | `dup_dhash_max_hamming` | `<= 10` / 64 bits |
| `wHash` (orig & mirror) Hamming distance | `dup_whash_max_hamming` | `<= 10` / 64 bits |
| 512-d embedding cosine similarity | `dup_embedding_cosine_threshold` | `>= 0.88` |
| Cross-scale center-crop guard (when cosine `>= 0.84`) | `dup_center_crop_cosine_threshold` | `>= 0.94` |

---

## 3. Empirical Calibration Results (Stage 1 Golden Evidence Set vs Attack & Stress Sets)

Evaluated locally with `backend/app/evidence/duplicate_search.py` (exact production code path, zero external API calls):

### Genuine Distinct-Pair Baseline (10 Golden Images, 45 Distinct Pairs)
- **False matches:** `0 / 10` images (`0 / 45` distinct pairs, **0.0% FPR**)
- **Minimum Hamming distance across all 6 hashes:** `18 / 64` (8-bit safety margin above `<= 10`)
- **Maximum 512-d cosine similarity across distinct genuine pairs:** `0.8534` (below `0.88` threshold)

### Stage 1 Attack Set Reuse Fixtures (`eval/datasets/attack/manifest.jsonl`)
| Attack ID | Transform | Matched | Detection Layer | Target | Best Hamming | Best Cosine |
|---|---|---|---|---|---|---|
| `ATK-REUSE-01` | JPEG Q=28 recompression | Yes | `multi_hash` | `EVID-CAR-01` | `0` | `0.9991` |
| `ATK-REUSE-02` | 75% crop + 320px resize | Yes | `embedding_vector` | `EVID-CAR-01` | `14` | `0.9752` |
| `ATK-REUSE-03` | Horizontal mirror | Yes | `multi_hash` | `EVID-BIKE-01` | `0` | `0.9995` |

**Stage 1 reuse recall:** `3 / 3` (**100.0%**, target `>= 98%`).

### 60-Variant Stress Sweep (All 10 Golden Images × 6 Transforms)
| Stress Transform | Recall | Minimum Cosine Similarity |
|---|---|---|
| Heavy JPEG recompression (`Q=20`) | `10 / 10` (100%) | `0.9928` |
| Center 75% crop + resize (`320×240`) | `10 / 10` (100%) | `0.8792` |
| Corner 70% crop + resize (`320×240`) | `10 / 10` (100%) | `0.9007` |
| Downscale (`240×180`) | `10 / 10` (100%) | `0.9993` |
| Horizontal mirror | `10 / 10` (100%) | `0.9998` |
| Mirror + 75% crop + `Q=30` | `10 / 10` (100%) | `0.8785` |
| **Overall Stress Suite** | **`60 / 60` (100.0%)** | — |

### Known Limitations & Stage 4/5 Follow-Up
- Current dataset size is the Stage 1 seed (`10` genuine, `21` attack images). As `S0.7`/`S4.2` partner datasets arrive (2,000+ annotated Indian vehicle images), thresholds MUST be re-swept to quantify ROC/PR curves on real-world same-model-same-color distinct vehicles.
- In production with `pgvector`, replacing the current Python-side cosine post-filter with SQL `ORDER BY embedding <=> $1::vector LIMIT 25` is already supported by the HNSW index created in migration `0013`.
