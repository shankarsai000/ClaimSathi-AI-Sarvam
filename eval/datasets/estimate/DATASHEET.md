# Repair Estimate Benchmark Datasheet (`S1.5`)

## Dataset Version
- **Version:** `1.0.0`
- **Manifest:** [`manifest.jsonl`](./manifest.jsonl)
- **Schema:** [`../../schemas/estimate_manifest.schema.json`](../../schemas/estimate_manifest.schema.json)

## Collector & Provenance
- Current manifest seeds `10` deterministic smoke calibration cases (`is_partner_invoice: false`) paired to the `10` tracked genuine 4W/2W sample photos using baseline rates from `backend/app/evidence/cost_estimator.py`.
- Full benchmark (`50+` real past repair jobs with anonymised garage/surveyor invoices across `< INR 50,000` and `>= INR 50,000` bands) will populate as signed `S0.7` partner data-sharing batches arrive.

## Consent & DPDP Safeguards
- Real partner invoices added to this benchmark MUST strip customer names, phone numbers, policy numbers, GST customer details, and full chassis/VIN identifiers (`pii_scrubbed: true`, designed for `DPDP Act, 2023 and the DPDP Rules, 2025`).

## Device & Ambient Conditions
- Inherits vehicle photo provenance (`image_paths` + `image_sha256s`) paired with city tier (`tier_1`, `tier_2`, `tier_3`), Indian Make/Model (`Maruti Suzuki Swift`, `Hyundai Creta`, `Mahindra XUV700`, `Hero Splendor Plus`, `Honda Activa 6G`, `Bajaj Pulsar 220F`, `Royal Enfield Classic 350`), and final approved INR amount.

## Annotation Rules
- `amount_band` MUST stay strictly consistent with `approved_total_inr` (`under_50000` vs `gte_50000`, enforced by Pydantic model validator).
- `detected_damages_seed` uses canonical detector class names (`scratch`, `dent`, `crack`, `lamp broken`, `glass shatter`, `bike_scratch`, `bike_dent`, `broken_headlamp`, `broken_fairing`).

## Access Control Owner
- **Owner:** ClaimSathi AI Cost & Calibration Team (`ap-south-1` encrypted storage for real partner invoices).

## Paid API Safety Policy
- Benchmark evaluation runs locally via deterministic `estimate_damage_cost` logic (zero external API calls).

## Coverage & Target Gap
| Stratification | Current Smoke Seeds | Real Partner Invoices | Stage 1–5 Target | Remaining Gap |
|---|---|---|---|---|
| 4-Wheeler (`under_50000` + `gte_50000`) | `5` | `0` | `25` partner jobs | **`-25` real partner jobs** |
| 2-Wheeler (`under_50000` + `gte_50000`) | `5` | `0` | `25` partner jobs | **`-25` real partner jobs** |
| **Total Real Partner Benchmark** | **`10` smoke calibration seeds** | **`0`** | **`50`** | **`-50` real partner jobs** |
