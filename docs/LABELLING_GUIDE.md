# ClaimSathi AI — Indian 2W & 4W Damage Dataset Labelling Guide (`S4.2`)

- **Document Version:** `1.0.0`
- **Effective Date:** `2026-12-23`
- **Scope:** Consented Indian two-wheeler (`2W`) and four-wheeler (`4W`) motor insurance damage photos
- **Target Corpus:** `>= 2,000` unique consented images (stratified across Indian 2W commuters/scooters/EVs and 4W hatchbacks/sedans/SUVs, daytime/night/monsoon lighting, and undamaged controls)
- **Dependency Note:** Live partner image acquisition is transparently gated on signed partner MOUs (`G0-6`, see [`docs/PARTNER_OUTREACH_KIT.md`](./PARTNER_OUTREACH_KIT.md)).

---

## 1. Privacy, Consent & Provenance Prerequisites

Before ANY image enters Label Studio or CVAT:
1. **Consent Record (`consent_id`):** Every image must carry a non-empty `consent_id` linked to a signed partner MOU or claimant training consent record (`commercial_use: true`, `licence: CLAIM_SATHI_CONSENTED_FIRST_PARTY`).
2. **Source Tagging (`source`):** Record capture source (`live_surveyor`, `partner_workshop`, `internal_staging`, `synthetic_control`).
3. **Mandatory PII Pre-Redaction (`pii_redacted: true`):** Blur human faces and vehicle registration plates prior to exposing images to external annotators.
4. **Zero Unconsented Web Scraping:** Public non-commercial datasets (e.g., CarDD) and unverified Roboflow Universe mirrors are strictly prohibited.

---

## 2. Canonical Indian Part Taxonomy

Use exact lowercase `snake_case` labels. Include directional qualifiers whenever visible (`front_left_`, `front_right_`, `rear_left_`, `rear_right_`, `left_`, `right_`).

### 2.1 Four-Wheeler (`four_wheeler`) Parts
| Canonical Part | Description / Examples | Side-Qualifiable |
|---|---|---|
| `bumper_front` | Front plastic/painted bumper cover & lower valance | No (front implicit) |
| `bumper_rear` | Rear bumper cover & diffuser | No (rear implicit) |
| `fender` | Front/rear wheel-arch quarter panel (`front_left_fender`, `front_right_fender`) | Yes |
| `door` | Passenger/driver side doors (`front_left_door`, `rear_right_door`) | Yes |
| `hood` | Engine bonnet / front hood | No |
| `headlamp` | Front headlight cluster / DRL housing | Yes |
| `tail_lamp` | Rear brake/indicator lamp cluster | Yes |
| `windshield` | Front laminated glass windshield | No |
| `mirror` | Side ORVM housing/glass (`left_mirror`, `right_mirror`) | Yes |
| `wheel_rim` | Alloy/steel wheel rim | Yes |

### 2.2 Two-Wheeler (`two_wheeler`) Parts
| Canonical Part | Description / Examples | Side-Qualifiable |
|---|---|---|
| `fuel_tank` | Metal/covered petrol tank (motorcycles) | Optional |
| `fairing` | Front apron, side cowl, visor, scooter body panel | Yes |
| `fork` | Front telescopic suspension fork / stanchion | Yes |
| `headlamp` | Front headlight assembly & bezel | No |
| `tail_lamp` | Rear brake/tail lamp cluster | No |
| `mirror` | Handlebar rear-view mirror (`left_mirror`, `right_mirror`) | Yes |
| `silencer` | Exhaust muffler & heat shield | Yes |
| `wheel_rim` | Front/rear alloy or spoke wheel rim | Yes |
| `fender` | Front/rear mudguard | Optional |

---

## 3. Damage Types & Severity Rubric

### 3.1 Damage Types (Exact Enum)
| `damage_type` | Annotation Rule |
|---|---|
| `dent` | Metal or plastic panel deformation, crease, or push-in without full rupture |
| `scratch` | Surface paint/clear-coat abrasion, scuff, or scrape line |
| `crack` | Visible fracture line in plastic fairing, bumper, lamp lens, or glass |
| `shatter` | Multiple radiating fractures / spider-web break in windshield or lamp glass |
| `missing_broken` | Detached, shattered-away, hanging, or structurally broken-off part |

### 3.2 Severity Levels (Exact Enum)
| `severity` | Physical Criteria | Typical Repair Action |
|---|---|---|
| `minor` | Localized surface blemish (`< 10%` of visible part, shallow scuff/ding) | Polish / spot touch-up / minor PDR |
| `moderate` | Clear panel dent, deep scratch through primer, or partial crack (`10–30%` of visible part) | Denting-painting / partial repair |
| `severe` | Large deformation, shattered glass, structural crack, or broken/missing part (`> 30%` of visible part) | Full part replacement |

---

## 4. Bounding-Box & Edge-Case Rules

1. **Tight Enclosing Box:** Draw the tightest axis-aligned box around the **visible damaged region** (not the whole car), preserving enough margin (`2–4 px`) to show the damage boundary.
2. **One Damage Per Box:** If a `door` has both a `scratch` and a `dent` in distinct areas, draw two separate boxes. If identical damage spans one continuous impact, draw one box.
3. **Reflections & Dirt:** Do **not** annotate water droplets, mud splashes, shadow edges, or sky reflections on glossy paint as `scratch` or `dent`.
4. **Undamaged Controls:** Leave undamaged vehicles with `annotations: []` and set `is_undamaged_control: true`. These images are critical to bounding false-damage hallucination.
5. **View Angle Metadata:** Tag each photo with `view_angle` (`front_wide`, `rear_wide`, `left_side`, `right_side`, `front_left_45`, `front_right_45`, `rear_left_45`, `rear_right_45`, `closeup`) and `lighting` (`daylight`, `overcast`, `night`, `monsoon_rain`, `indoor_workshop`).

---

## 5. Double-Labelling & Inter-Annotator Agreement (IAA) Protocol

- **Double-Labelled Sample:** Randomly assign **`>= 10%`** of every batch to two independent annotators (blind to each other's labels).
- **Acceptance Gates (enforced by `ml/labelling/iaa_checker.py`):**
  - `double_labelled_ratio >= 0.10` (`>= 10%` of dataset images)
  - `mean_iou >= 0.70` across matched damage boxes
  - `part_name` Cohen's kappa `>= 0.75`
  - `damage_type` Cohen's kappa `>= 0.75`
  - `severity` Cohen's kappa `>= 0.70`
- **Adjudication:** Any box pair with IoU `< 0.50` or disagreeing `part_name`/`damage_type` is escalated to a senior motor claims specialist for tie-break adjudication before training release.

---

## 6. Tooling Quickstart (`ml/labelling/`)

```powershell
# Convert Label Studio JSON export -> canonical ClaimSathi manifest
python ml/labelling/converter.py `
  --format label_studio --input path/to/ls_export.json --output path/to/canonical.json

# Convert CVAT XML export -> canonical ClaimSathi manifest
python ml/labelling/converter.py `
  --format cvat_xml --input path/to/cvat_export.xml --output path/to/canonical.json

# Run IAA check on >=10% double-labelled QA export
python ml/labelling/iaa_checker.py `
  --input ml/labelling/sample_double_labelled_qa.json
```
