# Golden Voice Set Datasheet (`S1.1`)

## Dataset Version
- **Version:** `1.0.0`
- **Manifest:** [`manifest.jsonl`](./manifest.jsonl)
- **Schema:** [`../../schemas/voice_manifest.schema.json`](../../schemas/voice_manifest.schema.json)

## Collector & Provenance
- Authored by ClaimSathi AI Engineering for deterministic PR smoke evaluation (`split="smoke"`).
- Real phone narrations collected under signed partner/volunteer consent (`split="full"`, target `>= 50` narrations per launch language) will be indexed via Indian-region object storage / DVC (`eval/dvc.yaml`).

## Consent & DPDP Safeguards
- All smoke fixtures use strictly synthetic policyholder identifiers (`TEST-POL-2026-*`, `MH-12-XX-*`, `KA-05-ZZ-*`).
- Zero real mobile numbers, Aadhaar, PAN, emails, or residential addresses are permitted (`pii_scrubbed: true` enforced by schema and PII scanner).
- Designed for alignment with `DPDP Act, 2023 and the DPDP Rules, 2025`.

## Device & Ambient Conditions
- Smoke fixtures use text-based `synthetic_text` evaluation entries (`ambient_condition: synthetic_text`, `recording_device: ci_text_fixture`) covering indoor, roadside, vehicle-cabin, and multi-speaker scenarios in transcript form.
- Full field recordings record smartphone microphone hardware and ambient SNR/condition (`indoor_quiet`, `roadside_traffic`, `vehicle_cabin`, `crowd_background`).

## Annotation Rules
- Every item carries canonical `expected_slots` matching `backend/app/providers/transcription.py` (`policy_reference`, `vehicle_type`, `vehicle_make_model`, `claimed_registration`, `incident_location`, `incident_date`, `damage_description`, `loss_type`, etc.).
- Required adversarial/edge slices (`slice_tags`): `clean_narration`, `code_mixed`, `registration_number`, `date_amount`, `model_with_number`, `self_correction`, `long_pause`, `high_impact_emotion`, `silence_or_greeting`, and `prompt_injection`.

## Access Control Owner
- **Owner:** ClaimSathi AI ML Data & Evaluation Team (`eval/` repository maintainers).
- **Storage Region:** Git for lightweight manifests; AWS `ap-south-1` (Mumbai) for field audio media (`ADR-002`).

## Paid API Safety Policy
- All `prompt_injection` boundary-test entries MUST set `allow_external_paid_api: false` (enforced by Pydantic validator) so they run exclusively against offline/local harnesses and are never sent to paid Gemini/Groq APIs.

## Coverage & Target Gap
| Slice | Current Smoke Count | Full Field Count | Stage 1–5 Target | Remaining Gap |
|---|---|---|---|---|
| Total Narrations (`en-IN`, `hi-IN`, `hinglish`, `kn-IN`, `te-IN`, `ta-IN`) | `20` | `10` (`telephony_8khz` G.711 mu-law fixtures) | `100+` (>= 50 per primary launch language) | **`-70` field phone recordings** |
| Multilingual Coverage | `en-IN (6), hinglish (6), hi-IN (4), kn-IN (2), te-IN (1), ta-IN (1)` | `en-IN (2), hi-IN (2), kn-IN (2), te-IN (2), ta-IN (2)` | >= 50 real audio / language | Field audio collection queued |
| `telephony_8khz` G.711 Slice (`S5.2`) | `0` | `10` (`eval/datasets/voice/telephony_8khz/*.wav`) | >= 50 real PSTN calls / language | Codec-accurate fixtures active; live PSTN queued |
| Benign Boundary / Injection Tests | `2` (`allow_external_paid_api: false`) | `0` | >= 10 offline boundary tests | `-8` offline cases |
