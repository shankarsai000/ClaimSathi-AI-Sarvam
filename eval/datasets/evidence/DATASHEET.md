# Golden Evidence Set Datasheet (`S1.3`)

## Dataset Version
- **Version:** `1.0.0`
- **Manifest:** [`manifest.jsonl`](./manifest.jsonl)
- **Schema:** [`../../schemas/evidence_manifest.schema.json`](../../schemas/evidence_manifest.schema.json)

## Collector & Provenance
- Initial `10` smoke items (`5` 4-wheeler + `5` 2-wheeler) migrated from existing repository test fixtures in `ml/datasets/claimsathi_local_test_samples/01_genuine_pass/` and `ml/datasets/claimsathi_bike_test_samples/01_genuine_bike_pass/`.
- Full field evidence additions (`split="full"`, target `>= 500` genuine Indian 2W/4W workshop photos) will be ingested via partner consent MOUs (`docs/PARTNER_OUTREACH_KIT.md`).

## Consent & DPDP Safeguards
- Smoke seed entries carry `source_type: existing_v1_dev_sample` and `commercial_training_cleared: false` (restricted strictly to non-commercial evaluation per `ADR-001`).
- Number plates, faces, and GPS EXIF are scrubbed prior to storage (`pii_scrubbed: true`); designed for `DPDP Act, 2023 and the DPDP Rules, 2025`.

## Device & Ambient Conditions
- Covers `wide`, `mid`, and `close_up` framing and `day_clear`, `indoor_garage`, `night_low_light`, and `rain_wet` strata as full partner batches arrive.

## Annotation Rules
- Each entry records `vehicle_type` (`two_wheeler` / `four_wheeler`), `shot_framing`, `lighting_weather`, `scene_tags`, affected `part`, canonical `damage_type`, and `expected_verdict` (`PASS`, `REVIEW`, `REJECT`).

## Access Control Owner
- **Owner:** ClaimSathi AI Vision & Evidence Evaluation Team (`ap-south-1` encrypted S3 for full split).

## Paid API Safety Policy
- Only genuine non-adversarial inspection items from partner-cleared sets may be routed to consented evaluation runners; all local SHA-256 checks run offline with zero API calls.

## Coverage & Target Gap
| Slice | Current Count | Stage 1–5 Target | Remaining Gap |
|---|---|---|---|
| Genuine 4-Wheeler Photos (`PASS`) | `5` (v1 dev seed) | `250` | **`-245` partner field photos** |
| Genuine 2-Wheeler Photos (`PASS`) | `5` (v1 dev seed) | `250` | **`-245` partner field photos** |
| **Total Golden Evidence Set** | **`10`** | **`500`** | **`-490`** |
