# ADR-001: Vision Model & Dataset Commercial Licence Architecture

- **ID:** `ADR-001` (`S0.3`, `S4.1` / `G-03`)
- **Status:** Implemented (Stage 4 Cutover Complete — BSD-3-Clause / Apache-2.0 Runtime + Pluggable D-FINE/YOLOX ONNX Adapters)
- **Date:** 2026-12-23
- **Owner:** ClaimSathi AI Core Engineering

---

## 1. Context & Problem Statement

ClaimSathi AI uses deep-learning vision models to detect vehicles, localize external damage on 4-wheelers and 2-wheelers, and score images for screen-recapture / synthetic manipulation spoof signals.

During the Stage 0 licence and provenance audit, two critical commercial blockers were identified in the v1 baseline stack:

1. **Copyleft Runtime (`AGPL-3.0`):** `backend/requirements.txt` depends on `ultralytics==8.4.118`, which is distributed under `AGPL-3.0`. Deploying `AGPL-3.0` weights or inference code over a network SaaS endpoint requires either purchasing an Ultralytics Enterprise Commercial Licence or releasing the entire ClaimSathi AI backend source code under `AGPL-3.0`.
2. **Non-Commercial & Unverified Dataset Provenance:**
   - `models/damage_detector/cardd_damage_yolov8s.pt` was trained via `traning car.ipynb` on **CarDD** (Car Damage Detection, published strictly for non-commercial academic research).
   - `models/damage_detector/bike_damage_yolov8s.pt` was trained via `training_bike.ipynb` (re-mapping 600 CarDD images via `CARDD_TO_BIKE_MAP`) and `Bike_Training_2_.ipynb` (combining 4 Roboflow Universe 2-wheeler datasets: `aishwary-2m9p6/fusion-bike-damage-zgvqq`, `fgspl/fusion-scooty-damage/dataset/2`, `nikhil-kumar-jskzs/bike-damage-dataset/dataset/1`, and `vehicle-damage-detection-57jap/2w_scuty-2-2` with mixed/unverified commercial terms).
   - `models/vehicle_detector/yolov8s.pt` uses stock Ultralytics `AGPL-3.0` weights pre-trained on COCO-2017.
   - `models/efficientnet_spoof/efficientnet_v2_spoof_best.pth` uses an `efficientnet_v2_s` (`torchvision`, `BSD-3-Clause`) backbone trained on synthetic/curated spoof samples whose full clean-room dataset manifest is being rebuilt in Stage 4 (`S4.1`).

---

## 2. Verified Baseline Model & Dependency Inventory

All six model artifacts present in `models/` were fingerprinted prior to Stage 1:

| Artifact Path | Exact Size (bytes) | SHA-256 Digest | Backbone / Runtime | Dataset Provenance | Commercial Status |
|---|---|---|---|---|---|
| `models/vehicle_detector/yolov8s.pt` | `22588772` | `1f47a78bf100391c2a140b7ac73a1caae18c32779be7d310658112f7ac9aa78a` | `ultralytics` (`AGPL-3.0`) | COCO-2017 (`CC-BY-4.0`) | `NON_COMMERCIAL_RETIRE_BEFORE_STAGE4` |
| `models/damage_detector/cardd_damage_yolov8s.pt` | `22500522` | `d44639f14e11f45ecc58ded08a402b841f50653d2e782c27744d101549d9396b` | `ultralytics` (`AGPL-3.0`) | CarDD (`Non-Commercial`) | `NON_COMMERCIAL_RETIRE_BEFORE_STAGE4` |
| `models/damage_detector/bike_damage_yolov8s.pt` | `22489066` | `1159d908d483c54ba34a39364c30c020032699f215be9f9f0222a7b2bdd3fe07` | `ultralytics` (`AGPL-3.0`) | CarDD subset + 4 Roboflow 2W sets | `NON_COMMERCIAL_RETIRE_BEFORE_STAGE4` |
| `models/efficientnet_spoof/efficientnet_v2_spoof_best.pth` | `81653279` | `9c9adaa5f3c244eb38209e8c6e5b7bad6b0eb0982ca0c479edddc949fba17cc6` | `torchvision` (`BSD-3-Clause`) | Internal spoof corpus (re-curated in `S4.1`) | `R_AND_D_RETRAIN_ON_CONSENTED_DATA_STAGE4` |
| `models/efficientnet_spoof/spoof_config.json` | `2137` | `42904d7f87758ab625363940321b3093f3ee045bff109fbf7244f426d8bc99dd` | JSON Config (`MIT`) | Thresholds (`0.25`, `0.70`) & label map | `PERMISSIVE_CONFIG` |
| `models/voice_llm/Modelfile` | `1162` | `6bc18e6ddceaf4a9f6440ae46171e959f5220f7d380a8805cc7d49ab9c55c8af` | Ollama / Qwen2.5-1.5B (`Apache-2.0`) | `claimsathi_multidomain` synthetic JSONL (`S4.4` real-eval required) | `APACHE_2_BASE_NEEDS_REAL_EVAL` |

Full machine-readable metadata is maintained in [`models/MODEL_AND_DATASET_REGISTRY.yaml`](../../models/MODEL_AND_DATASET_REGISTRY.yaml).

---

## 3. Options Evaluated

### Option A — Purchase Ultralytics Enterprise Commercial Licence + Continue YOLOv8
- **How it works:** Pay Ultralytics for a commercial SaaS exemption licence, while still replacing CarDD / unverified Roboflow training weights with partner-consented data (`S0.7` + `S4.1`).
- **Pros:** Minimal code diff to `ml/` inference wrappers; keeps existing Ultralytics API.
- **Cons:** Recurring annual commercial licensing fee (typically several thousand USD/year per deployment tier), ongoing vendor lock-in, and **still fails commercial dataset checks** unless `cardd_damage_yolov8s.pt` and `bike_damage_yolov8s.pt` are completely retrained without CarDD.

### Option B — Migrate to Permissive `Apache-2.0` Vision Stack (`D-FINE` / `RT-DETRv2` or `YOLOX`) on Partner-Consented Indian Corpus (**SELECTED**)
- **How it works:**
  1. **Stages 0–3 (Watchlist Mode):** Allow existing `ultralytics` + baseline `.pt` weights solely for non-commercial engineering R&D, schema integration, and CI baseline comparison while `scripts/scan_licences.py` enforces explicit tracking in `MODEL_AND_DATASET_REGISTRY.yaml`.
  2. **Stage 0 & Stage 4 Dataset Collection (`S0.7` -> `S4.1`):** Acquire >=2,000 Indian 4W + 2W field damage and invoice samples with explicit commercial training rights under signed partner MOUs (`docs/PARTNER_OUTREACH_KIT.md`).
  3. **Stage 4 Cutover (`S4.2`–`S4.3`):** Retrain vehicle + damage detectors on an `Apache-2.0` architecture (`D-FINE` / `RT-DETRv2` via Hugging Face / Paddle/PyTorch `Apache-2.0` or Megvii `YOLOX` `Apache-2.0`), export to ONNX Runtime (`MIT`) / TensorRT, remove `ultralytics` from `backend/requirements.txt`, delete all CarDD-derived weights, and flip CI to `--strict-commercial`.

| Dimension | Option A: Ultralytics Enterprise | Option B: Apache-2.0 (`D-FINE` / `YOLOX`) (Selected) |
|---|---|---|
| Software Runtime Licence | Proprietary Enterprise Fee (`AGPL-3.0` waiver) | `Apache-2.0` (`torch` / `onnxruntime` `MIT`) — Zero royalty |
| Recurring Vendor Fee | Multi-year SaaS seat/deployment fee (approx. ₹2.5L–₹8L+/yr) | **₹0** runtime licensing cost |
| Dataset Clean-Room Required? | Yes (CarDD still non-commercial) | Yes (`S4.1` partner corpus replaces CarDD & Roboflow) |
| Timeline to Production Cutover | 4–6 weeks (procurement + retraining) | 3–4 weeks engineering alongside `S4.1`–`S4.3` |
| ONNX / India VPC Portability | Tied to Ultralytics export terms | Native ONNX / TensorRT on any Indian cloud GPU or CPU |
| Accuracy Trajectory | YOLOv8s ceiling (~2023) | `D-FINE` / `RT-DETRv2` surpasses YOLOv8s mAP on small dents/scratches |

---

## 4. Decision & Enforcement

1. **Adopt Option B (`Apache-2.0` D-FINE / RT-DETRv2 or YOLOX).**
2. Every model file and training/evaluation dataset in the repository MUST remain registered in [`models/MODEL_AND_DATASET_REGISTRY.yaml`](../../models/MODEL_AND_DATASET_REGISTRY.yaml) with verified SHA-256 digests and licence tags.
3. [`scripts/scan_licences.py`](../../scripts/scan_licences.py) runs on every PR in `.github/workflows/ci.yml`:
   - **Stage 0–3 default mode:** Exits `0` if every dependency and weight is known and documented in the Stage 0–3 watchlist; fails (`exit 1`) immediately on any *untracked* copyleft dependency or SHA-256 mismatch.
   - **Stage 4 `--strict-commercial` mode (`S4.2`+):** Exits `1` if *any* `AGPL`, `GPL`, `NON_COMMERCIAL`, or `UNVERIFIED` dependency, weight, or dataset remains in the codebase or requirements.
4. No external commercial pilot or production release may ship while `scripts/scan_licences.py --strict-commercial` fails.
