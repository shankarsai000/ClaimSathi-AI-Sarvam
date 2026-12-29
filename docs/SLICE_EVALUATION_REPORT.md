# Multi-Slice Evaluation & Fairness Report (`S4.9` / `G-02`)

- **Baseline Commit:** `f79c3b7` (`phase2/stage-4-decision-layer`)
- **Mode:** `smoke` (`--slices --enforce-gates`)
- **Evaluator:** `eval/harness/slicer.py` via `python eval/run_eval.py --mode smoke --slices --enforce-gates`
- **Dimensions Covered:** `language`, `vehicle_type`, `phone_class`, `lighting`
- **Max Allowed Degradation Margin:** `0.35` (`eval/thresholds.yaml` -> `slice_gates.max_slice_degradation_margin`)
- **Result:** **PASS** (`14 / 14` populated slices within margin, `0` flagged)

---

## 1. Populated Slice Metrics

| Axis | Slice | Metric | Count | Value | Overall | Degradation | Status |
|---|---|---|---|---|---|---|---|
| `language` | `en-IN` | `voice_slot_micro_f1` | `5` | `0.8163` | `0.6400` | `-0.1763` | `PASS` |
| `language` | `hi-IN` | `voice_slot_micro_f1` | `4` | `0.4348` | `0.6400` | `+0.2052` | `PASS` |
| `language` | `hinglish` | `voice_slot_micro_f1` | `5` | `0.6500` | `0.6400` | `-0.0100` | `PASS` |
| `language` | `kn-IN` | `voice_slot_micro_f1` | `2` | `0.5882` | `0.6400` | `+0.0518` | `PASS` |
| `language` | `ta-IN` | `voice_slot_micro_f1` | `1` | `0.4444` | `0.6400` | `+0.1956` | `PASS` |
| `language` | `te-IN` | `voice_slot_micro_f1` | `1` | `0.4444` | `0.6400` | `+0.1956` | `PASS` |
| `phone_class` | `unclassified_seed` | `voice_slot_micro_f1` | `18` | `0.6395` | `0.6400` | `+0.0005` | `PASS` |
| `vehicle_type` | `four_wheeler` | `evidence_false_reject_rate` | `5` | `0.0000` | `0.0000` | `+0.0000` | `PASS` |
| `vehicle_type` | `two_wheeler` | `evidence_false_reject_rate` | `5` | `0.0000` | `0.0000` | `+0.0000` | `PASS` |
| `lighting` | `day_clear` | `evidence_false_reject_rate` | `10` | `0.0000` | `0.0000` | `+0.0000` | `PASS` |
| `vehicle_type` | `four_wheeler` | `attack_catch_rate` | `17` | `0.5294` | `0.5238` | `-0.0056` | `PASS` |
| `vehicle_type` | `two_wheeler` | `attack_catch_rate` | `4` | `0.5000` | `0.5238` | `+0.0238` | `PASS` |
| `vehicle_type` | `four_wheeler` | `estimate_median_ape` | `5` | `0.1923` | `0.0762` | `+0.1161` | `PASS` |
| `vehicle_type` | `two_wheeler` | `estimate_median_ape` | `5` | `0.0673` | `0.0762` | `-0.0089` | `PASS` |

---

## 2. Observations & Honest Coverage Gaps

1. **Indic language slot F1 gap (`hi-IN`, `ta-IN`, `te-IN`):** While all three remain within the `0.35` smoke margin, native-script deterministic extraction lags `en-IN` (`0.8163`) and `hinglish` (`0.6500`). Expanding Indic synonym/entity rules and real human speech recordings will close this gap toward the Stage 5 target (`0.95` per language).
2. **Real-device `phone_class` slices missing:** `budget`, `midrange`, and `flagship` device captures are not yet populated in the smoke fixture (`unclassified_seed` only).
3. **Adverse `lighting` slices missing:** `night_low_light` and `rain_wet` real field images are not yet populated in the smoke fixture (`day_clear` only).
4. **Partner Dependency (`G0-6`):** Filling real-device `phone_class`, `night_low_light`, `rain_wet`, and Indic audio slices depends transparently on signed partner MOUs (`docs/PARTNER_OUTREACH_KIT.md`).

---

## 3. Remediation Plan

- **Before Stage 5 Pilot:** Collect stratified consented samples across `budget`/`midrange`/`flagship` Android/iOS devices and `night_low_light`/`rain_wet` conditions, and tighten `max_slice_degradation_margin` once sample counts exceed `20` per slice.
- **Indic Voice:** Add native-script regex/gazetteer improvements for `hi-IN`, `ta-IN`, and `te-IN` alongside Gnani Prisma v3.0 streaming STT evaluation on real audio pairs.
