# Triage Decision Table Sign-Off Record (`S4.6` / `G4-4`)

- **Table File:** `backend/app/decisions/triage_table_v1.yaml`
- **Table Version:** `1.0.0`
- **Effective Date:** `2026-12-23`
- **Engine Module:** `backend/app/decisions/triage_engine.py`
- **Engineering Verification Status:** `VERIFIED` (exhaustive rule test + Hypothesis zero-auto-decline property test passed)
- **External Licensed Claims Advisor Sign-Off:** `PENDING_EXTERNAL_CLAIMS_ADVISOR` (Gate `G4-4` remains transparently open until signed off by a licensed motor claims specialist / IRDAI-licensed surveyor advisor)

## 1. Hard Architectural Invariant — Zero Automated Decline
- Permitted automated triage outcomes are strictly:
  - `fast_track`
  - `desk_review`
  - `field_survey`
- Both the Python type contract (`Literal["fast_track", "desk_review", "field_survey"]`) and runtime YAML/output validators reject any rule or outcome attempting to emit `declined` or `rejected`.
- Only an authorized human adjuster or org admin may decline a claim via the state machine (`closed_declined_human`) with a recorded mandatory reason.

## 2. Threshold Configuration
- **Statutory Surveyor Threshold:** `INR 50,000` (claims with upper estimate band `>= INR 50,000` route to `field_survey`).
- **Fast-Track Safety Ceiling:** `INR 45,000` (`INR 5,000` safety margin below statutory threshold; claims in `INR 45,000–49,999` route to `desk_review`).
- **High Spoof Risk Threshold:** `0.70` (routes to `field_survey` for human investigation).

## 3. Rule Matrix (`R01`–`R10`)
| Rule ID | Outcome | Trigger Summary | Reason Code |
|---|---|---|---|
| `R01_ESTIMATE_AT_OR_ABOVE_STATUTORY_LIMIT` | `field_survey` | `estimate_band_high_inr >= 50000` | `ESTIMATE_EXCEEDS_STATUTORY_SURVEYOR_THRESHOLD` |
| `R02_THIRD_PARTY_OR_INJURY_OR_THEFT_FIRE` | `field_survey` | Injury, third-party, theft, fire/calamity, structural/total-loss cue | `HIGH_COMPLEXITY_LOSS_TYPE` |
| `R03_HIGH_FRAUD_DUPLICATE_OR_SPOOF_RISK` | `field_survey` | Duplicate hit or `max_spoof_risk >= 0.70` | `HIGH_INTEGRITY_OR_DUPLICATE_RISK` |
| `R04_ESTIMATE_IN_SAFETY_MARGIN_BAND` | `desk_review` | `45000 <= estimate_band_high_inr < 50000` | `ESTIMATE_WITHIN_SURVEYOR_SAFETY_MARGIN` |
| `R05_STORY_DAMAGE_INCONSISTENT` | `desk_review` | `story_consistency == 'inconsistent'` | `STORY_DAMAGE_INCONSISTENT_REVIEW` |
| `R06_BINDING_OR_PLATE_MISMATCH` | `desk_review` | Plate mismatch or binding review flag | `VEHICLE_BINDING_OR_PLATE_MISMATCH` |
| `R07_OPEN_INTEGRITY_FLAG_OR_QUARANTINE` | `desk_review` | Open integrity flag or quarantined file | `OPEN_INTEGRITY_FLAG_OR_QUARANTINE` |
| `R08_GALLERY_OR_DELAYED_CAPTURE` | `desk_review` | Gallery upload or delayed upload present | `NON_LIVE_OR_DELAYED_EVIDENCE_CAPTURE` |
| `R09_MISSING_COMPULSORY_ITEMS_OR_UNCLEAR_STORY` | `desk_review` | Missing Group B/C items, zero evidence, or unclear story | `INCOMPLETE_FILE_OR_UNCLEAR_STORY` |
| `R10_CLEAN_LIVE_FAST_TRACK` | `fast_track` | All checks clean & estimate below `INR 45,000` | `CLEAN_LIVE_FAST_TRACK_ELIGIBLE` |

## 4. Sign-Off Block (Pending External Review)
- **Reviewer Name / Licence No.:** `_______________________`
- **Role:** `Licensed Motor Claims Advisor / Surveyor`
- **Signature / Date:** `_______________________`
- **Scope:** Engineering guidance only; legal & regulatory review remains pending external counsel sign-off.
