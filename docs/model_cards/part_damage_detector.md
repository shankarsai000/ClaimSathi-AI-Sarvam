# Model Card: Part-Level Damage & Context Detector (`part_damage_detector`)

- **Model ID:** `part_damage_mbv3_bsd3`
- **Model Version:** `1.0.0`
- **Weights Path:** `models/damage_detector/part_damage_mbv3_bsd3.pth`
- **Architecture:** `mobilenet_v3_small_part_damage_v1` (TorchVision MobileNetV3-Small encoder + calibrated linear/prototype head + OpenCV region localizer)
- **Runtime & Licence:** PyTorch / TorchVision (`BSD-3-Clause`) + OpenCV (`Apache-2.0`); pluggable `DFINEOnnxBackend` / `YOLOXOnnxBackend` (`Apache-2.0`) adapters available in `backend/app/evidence/damage_detection/backends.py`
- **Training/Calibration Data:** Clean-room internal dev fixtures (`claimsathi_local_test_samples`, `claimsathi_bike_test_samples`) and synthetic undamaged/wall background controls. **Zero** CarDD, **zero** Roboflow unverified datasets, **zero** `ultralytics` (`AGPL-3.0`) weights.
- **Registry Reference:** `models/MODEL_AND_DATASET_REGISTRY.yaml` (`APPROVED_COMMERCIAL`)

## Intended Use
Stage 3B part-level damage screening and close-up category resolution for Indian 2W and 4W motor claims:
- Predicts structured `(part_name, damage_type, severity)` regions aligned with `docs/LABELLING_GUIDE.md`.
- Resolves close-up vehicle category (`two_wheeler` vs `four_wheeler`) when Stage 3A is `unknown`.
- Gates undamaged vehicles and clean non-vehicle wall/poster graphics to `0` damages (`false_damage_rate <= 0.05`).
- Feeds `aggregate_vehicle_level_damages()` for multi-angle deduplication across all photos of a claim.

## Out-of-Scope Uses
- Automated final settlement, repair liability adjudication, or claim rejection without licensed surveyor/adjuster review.
- Detecting concealed internal structural, suspension, chassis, or powertrain damage.

## Taxonomy
- **4W Parts:** `bumper_front`, `bumper_rear`, `fender`, `door`, `hood`, `headlamp`, `tail_lamp`, `windshield`
- **2W Parts:** `fuel_tank`, `fairing`, `fork`, `headlamp`, `tail_lamp`, `mirror`, `silencer`, `wheel_rim`
- **Damage Types:** `dent`, `scratch`, `crack`, `shatter`, `missing_broken`
- **Severities:** `minor`, `moderate`, `severe`

## Known Limitations & Roadmap
- This v1.0.0 baseline checkpoint is trained on a small internal dev corpus and synthetic undamaged controls to achieve clean commercial licensing (`G-03`) and architectural cutover (`S4.1`, `S4.3`).
- Real-world production part-mAP and severity F1 require completing the `>= 2,000` consented Indian 2W/4W double-annotated dataset pipeline (`S4.2`, pending `G0-6` signed partner MOUs), after which Apache-2.0 **D-FINE** or **YOLOX** ONNX weights plug directly into `backends.py`.

## Operational Governance
- SHA-256 checksum verified on load (`RuntimeError` on tamper mismatch).
- Exact `{model_id, model_version, weights_sha256, licence}` embedded in every verification verdict and signed PDF/A-3B claim dossier.
- Designed for human-in-the-loop review under IRDAI claims-handling workflows; legal compliance requires external counsel review.
