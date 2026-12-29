# Adversarial Attack Set Datasheet (`S1.4`)

## Dataset Version
- **Version:** `1.0.0`
- **Manifest:** [`manifest.jsonl`](./manifest.jsonl)
- **Schema:** [`../../schemas/attack_manifest.schema.json`](../../schemas/attack_manifest.schema.json)

## Collector & Provenance
- `17` existing repository attack/corrupt fixtures migrated cleanly from `ml/datasets/claimsathi_local_test_samples/` and `ml/datasets/claimsathi_bike_test_samples/`:
  - `5` 4W screen-recapture samples (`02_screen_recapture_review/`)
  - `3` 2W screen-recapture samples (`02_screen_recapture_bike_review/`)
  - `5` manipulated/spliced 4W samples (`03_manipulated_review/`)
  - `2` non-vehicle background textures (`04_no_vehicle_review/`)
  - `2` invalid/zero-byte payloads (`05_corrupted_reject/`)
- `4` lightweight (`< 10 KB` each) derivative smoke fixtures generated cleanly under `eval/datasets/attack/fixtures/` covering recompression, crop+resize, horizontal mirroring, and cross-category 2W-claimed-as-4W checks.

## Consent & DPDP Safeguards
- Zero real personal identifiers; derived solely from internal dev samples (`pii_scrubbed: true`), stored in Git (smoke) and AWS `ap-south-1` (full split). Designed for `DPDP Act, 2023 and the DPDP Rules, 2025`.

## Device & Ambient Conditions
- Includes phone/monitor recaptures, spliced digital edits, non-vehicle surfaces, zero-byte/invalid headers, JPEG Q=28 recompression, 75% center crops, and horizontal flips.

## Annotation Rules
- `attack_type` enumerates all 11 Stage 1–3 fraud/quality modes; `expected_verdict` is strictly `REVIEW` or `REJECT` (never `PASS`).

## Access Control Owner
- **Owner:** ClaimSathi AI Trust & Anti-Fraud Engineering Team.

## Paid API Safety Policy
- **Hard Guardrail:** Every `AttackEvalItem` MUST enforce `allow_external_paid_api: false` at the Pydantic schema level. Attack/spoof/corrupt payloads are strictly evaluated offline against local hashing, EXIF/file-integrity, spoof-classifier, and object-detector pipelines — NEVER transmitted to paid external LLMs.

## Coverage & Target Gap
| Attack Category | Current Count | Stage 1–5 Target | Remaining Gap |
|---|---|---|---|
| Screen Recapture (`phone` + `laptop/tv`) | `8` | `60` | `-52` |
| Manipulated / Spliced / AI-Edited / GenAI | `5` | `60` | `-55` |
| Reuse (`recompressed`, `cropped`, `mirrored`) | `3` | `40` | `-37` |
| Wrong Category / Non-Vehicle / Corrupt | `5` | `40` | `-35` |
| **Total Attack Set** | **`21`** | **`200`** | **`-179`** |
