# ClaimSathi AI — Shadow Pilot Report (`S5.3` / `G-21`)

> **PROVENANCE NOTICE:** This report was generated from the deterministic `pre_pilot_synthetic_validation` cohort (`105` seeded claims) to validate telemetry, gate enforcement, and failure-review reporting before claim #1 of the live partner shadow pilot. **Live partner shadow-pilot field results (`G5-3`) remain pending signed `G0-6` MOUs.**

- **Generated (UTC):** `2026-12-25T05:51:21Z`
- **Source Cohort:** `eval/datasets/pilot/shadow_pilot_validation_105.jsonl` (`pre_pilot_synthetic_validation`)
- **Total Claims:** `105` | **Partner Orgs:** `7` | **Data Incidents:** `0`
- **Telemetry Gate Status:** `PASS`

## 1. Five North-Star Metrics Summary
| Metric | Target | Measured | Status |
|---|---|---|---|
| Genuine Evidence False-Reject Rate | `<= 2.0%` | `0.00%` (`0/95`) | `PASS` |
| Reused Image Attack Recall | `>= 98.0%` | `100.00%` (`5` items) | `PASS` |
| Screen Recapture Attack Recall | `>= 95.0%` | `100.00%` (`5` items) | `PASS` |
| Repair Estimate Median APE (`< ₹50,000`) | `<= 20.0%` | `3.00%` (`88` claims) | `PASS` |
| Repair Estimate Within 25% (`< ₹50,000`) | `>= 70.0%` | `98.86%` | `PASS` |
| Fast-Track Reviewer Agreement | `>= 97.0%` | `98.84%` (`85/86`) | `PASS` |
| Integrity-Flagged Fast-Tracks | `= 0` | `0` | `PASS` |

## 2. Voice & Local-Language CSAT Breakdown
| Language | Claims | Mean Slot F1 (`>=0.95`) | Read-Back Exact Match (`>=0.98`) | Mean CSAT (`/5.0`) |
|---|---:|---:|---:|---:|
| `en-IN` | `21` | `0.9748` | `1.0000` | `4.6` |
| `hi-IN` | `21` | `0.9752` | `1.0000` | `4.6` |
| `kn-IN` | `21` | `0.9733` | `1.0000` | `4.55` |
| `ta-IN` | `21` | `0.9748` | `1.0000` | `4.6` |
| `te-IN` | `21` | `0.9743` | `1.0000` | `4.6` |

## 3. Pipeline Latency (Seconds)
| Stage | p50 | p95 | Target Budget |
|---|---:|---:|---|
| Voice Intake Turn | `1.52s` | `1.94s` | `<= 2.5s` turn UX |
| Async Evidence Pipeline | `9.9s` | `13.3s` | `<= 20.0s` p95 |
| Signed PDF/A-3B Dossier | `4.24s` | `5.68s` | `<= 10.0s` p95 |

## 4. Weekly Failure & Disagreement Review Log
| Week | Claim ID | Partner | Language | AI Triage | Reviewer | Observed Failure / Root Cause | Remediation |
|---:|---|---|---|---|---|---|---|
| `1` | `PILOT-VAL-014` | `AGENT-01` | `te-IN` | `fast_track` | `desk_review` | Nighttime rain glare masked lower bumper mounting bracket damage; reviewer escalated to desk_review. | Add rain-glare close-up prompt in guided capture wizard and expand night calibration slice. |
| `3` | `PILOT-VAL-037` | `GARAGE-PUN-02` | `hi-IN` | `desk_review` | `desk_review` | Delayed garage upload (>30m after capture) quarantined for human desk verification. | Confirm delayed_upload blocks fast_track automatically (expected safety guard). |
| `4` | `PILOT-VAL-068` | `SURVEYOR-02` | `kn-IN` | `desk_review` | `field_survey` | Heavy highway wind noise on 8 kHz call required 2 read-back turns for registration plate. | Route >2 read-back retries to assisted callback queue and send SMS live-capture link. |

## 5. Gate Verification Matrix
| Check | Result |
|---|---|
| `volume_ge_100` | `PASS` |
| `zero_data_incidents` | `PASS` |
| `fast_track_agreement_ge_97pct` | `PASS` |
| `zero_integrity_flagged_fast_tracks` | `PASS` |
| `false_reject_le_2pct` | `PASS` |
| `reused_recall_ge_98pct` | `PASS` |
| `screen_recall_ge_95pct` | `PASS` |
| `estimate_mape_le_20pct` | `PASS` |
| `estimate_within_25pct_ge_70pct` | `PASS` |
| `all_languages_slot_f1_ge_95pct` | `PASS` |
| `all_languages_readback_em_ge_98pct` | `PASS` |
