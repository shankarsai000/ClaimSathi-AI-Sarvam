# Model Card: Screen-Recapture & Manipulation Spoof Detector (`spoof_detector`)

- **Model ID:** `efficientnet_v2_spoof_best`
- **Model Version:** `1.0.0`
- **Weights Path:** `models/efficientnet_spoof/efficientnet_v2_spoof_best.pth`
- **Config Path:** `models/efficientnet_spoof/spoof_config.json` (`MIT`)
- **Architecture:** `torchvision.models.efficientnet_v2_s` (3-class classifier @ `384x384`)
- **Runtime & Licence:** PyTorch / TorchVision (`BSD-3-Clause`)
- **Registry Reference:** `models/MODEL_AND_DATASET_REGISTRY.yaml` (`APPROVED_COMMERCIAL` runtime; retraining scheduled post-`G0-6` MOU)

## Intended Use
Stage 4 probabilistic spoof and synthetic-media risk screening:
- Scores sanitized RGB evidence working copies across `genuine`, `screen_recapture`, and `manipulated_or_synthetic`.
- Escalates suspicious captures to human `REVIEW` (never automated hard `REJECT` solely on spoof probability).

## Out-of-Scope Uses
- Standalone rejection of a legitimate claim without human adjuster review.
- Sole forensic authentication in legal proceedings.

## Known Limitations & Roadmap
- Retraining and temperature calibration on a fully consented multi-device Indian screen-recapture & lighting corpus is scheduled once partner MOUs (`G0-6`) are signed.
- For `two_wheeler` uploads, the model currently uses the calibrated `screen_recapture` probability head to mitigate 4W geometry bias.

## Operational Governance
- SHA-256 checksum verified on load by `verify_weights_sha256_against_registry()`.
- Exact `{model_id, model_version, weights_sha256, licence}` embedded in every verification verdict and signed PDF/A-3B claim dossier.
- Designed for engineering alignment with BSA Section 63 / IRDAI surveyor workflows; legal sign-off remains pending external counsel review.
