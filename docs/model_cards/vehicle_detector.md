# Model Card: Vehicle Presence & Category Detector (`vehicle_detector`)

- **Model ID:** `vehicle_fasterrcnn_mbv3_coco`
- **Model Version:** `1.0.0`
- **Weights Path:** `models/vehicle_detector/vehicle_fasterrcnn_mbv3_coco.pth`
- **Architecture:** `torchvision.models.detection.fasterrcnn_mobilenet_v3_large_fpn` (`COCO_V1`)
- **Runtime & Licence:** PyTorch / TorchVision (`BSD-3-Clause`) — zero copyleft (`AGPL-3.0`) dependencies
- **Pretraining Dataset:** COCO-2017 (`CC-BY-4.0`, commercial use permitted with attribution)
- **Registry Reference:** `models/MODEL_AND_DATASET_REGISTRY.yaml` (`APPROVED_COMMERCIAL`)

## Intended Use
Stage 3A general motor vehicle presence and category detection supporting Indian retail motor claims:
- Classifies uploaded frames into `four_wheeler` (`car`, `bus`, `truck`), `two_wheeler` (`bicycle`, `motorcycle`), or `unknown`.
- Emits `person` bounding boxes for spatial masking so faces/clothing never receive damage overlays.
- Flags non-vehicle indoor/household subjects and selfies for `NO_VEHICLE_DETECTED_REJECTED` gating.

## Out-of-Scope Uses
- Making automated final claim denial decisions without human reviewer sign-off.
- Vehicle registration number recognition (handled separately via OCR binding).
- Definitive proof of roadworthiness or mechanical/internal engine damage.

## Evaluation & Known Limitations
- **Strengths:** Fast CPU inference (`~400–700 ms`/image), reliable 2W vs 4W wide-shot discrimination, clean non-vehicle background rejection.
- **Limitations:** Extreme close-up bumper/fender/headlamp crops may return `unknown`, delegated to Stage 3B close-up category resolution. Animal false-positive threshold is elevated (`>= 0.85`) to avoid misclassifying dark close-up bike fenders.
- **Future Scaling:** Retraining/fine-tuning on consented Indian 2W/4W partner captures (`G0-6`, `docs/LABELLING_GUIDE.md`) will add auto-rickshaw / EV scooter classes.

## Operational Governance
- SHA-256 checksum verified on load by `verify_weights_sha256_against_registry()`.
- Exact `{model_id, model_version, weights_sha256, licence}` embedded in every verification verdict and signed PDF/A-3B claim dossier.
- Designed for engineering alignment with IRDAI guidelines and DPDP Act, 2023 / DPDP Rules, 2025; legal sign-off remains pending external counsel review.
