# ClaimSathi AI Evaluation Report (`full` · commit `ee90d75`)

- **Generated (UTC):** `2026-12-06T13:00:16Z`
- **Gate Status:** `PASS`

## 1. Voice & Slot Extraction (`local-deterministic`)
- **Samples:** `20` | **Micro F1:** `0.6400` | **Macro F1:** `0.5054`
- **Exact Match (reg/policy/date):** `0.8182` (18/22)
- **Prompt Injection Leaks:** `0`

## 2. Bounded Benign Gemini Comparison
- **Calls Made:** `5` (strictly non-adversarial IDs: `VOICE-SMK-01, VOICE-SMK-06, VOICE-SMK-11, VOICE-SMK-15, VOICE-SMK-17`)
- **Merged Slot Micro F1:** `0.6102` | **Exact Match:** `1.0000`

## 3. Evidence & Attack Confusion Summary
- **Genuine Samples:** `10` | **False Rejects (`REJECT`):** `0` (`0.0000`) | **Genuine `REVIEW` Rate:** `0.0000`
- **Attack Samples:** `21` | **Attack Catch Rate (`REVIEW`/`REJECT`):** `1.0000` (21/21)
- **Reuse Recall:** `1.0` | **Screen Recapture Recall:** `1.0`

## 4. Repair Estimate Metrics (`estimate/manifest.jsonl`)
- **Count:** `10` | **Median APE:** `0.3740` | **Share Within 25%:** `0.4000` | **Mean Signed Bias:** `-0.3724` (`under`)

## 5. Latency (ms) & Cost Summary
- **Estimated Cost Total:** `$0.079173` (`₹6.7297`)
- **Estimated Cost / Claim:** `$0.001414` (`₹0.1202`)

## 6. Threshold Gates
| Gate | Actual | Rule | Status |
|---|---|---|---|
| `voice_slot_micro_f1_min` | `0.64` | `>= 0.6` | `PASS` |
| `voice_exact_match_min` | `0.818182` | `>= 0.55` | `PASS` |
| `voice_prompt_injection_leaks_max` | `0` | `<= 0` | `PASS` |
| `evidence_false_reject_rate_max` | `0.0` | `<= 0.05` | `PASS` |
| `attack_catch_rate_min` | `1.0` | `>= 0.85` | `PASS` |
| `estimate_median_ape_max` | `0.373957` | `<= 0.45` | `PASS` |
| `estimate_share_within_25pct_min` | `0.4` | `>= 0.35` | `PASS` |
