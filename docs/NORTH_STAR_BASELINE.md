# ClaimSathi AI — Stage 1 North-Star Baseline Report (`S1.2`, `S1.6` | `G1-2`, `G1-5`)

- **Measured On:** `phase2/stage-1-measurement-first` (`commit ee90d75` · Stage 1 baseline snapshot [`eval/reports/stage1_baseline/`](../eval/reports/stage1_baseline/summary.md))
- **Generated (UTC):** `2026-12-06T13:00:16Z`
- **Evaluator Integrity Policy:** Every number below comes verbatim from `eval/run_eval.py`. Metrics requiring live multi-turn E2E browser runs or real field shadow pilots are marked `N/A — Stage 3/5 pending` and never fabricated.

---

## 1. Five North-Star Metrics & Safety Guard vs Baseline

| # | North-Star Metric | Section 1.4 Target | Stage 1 Observed Baseline | Measurement Scope & Honest Assessment |
|---|---|---|---|---|
| **1** | **Time to complete file** | `<= 6 minutes` | `N/A — Stage 3/5 pending` *(sub-step baseline: voice turn Gemini `p95 = 3.43 s`, vision per-image `p95 = 1.67 s`)* | End-to-end timed 3-step guided workflow runs after `S2.3` async pipeline & `S3.4` capture wizard. |
| **2** | **First-time-right files** | `>= 85%` | `N/A — Stage 5 pilot pending` | Requires human reviewer feedback on live shadow-pilot claims (`S5.3`). |
| **3** | **Estimate error (`< ₹50,000`)** | Median APE `<= 20%` (`70%` within `25%`) | **`41.15%` Median APE (`under_50000`)** · Overall `37.40%` · `40.0%` within `25%` (`25.0%` `< ₹50,000`) · **`-37.24%` bias (`under`)** | Measured on 10 smoke calibration seeds using `cost_estimator.py`. Confirms systematic under-estimation before `S4.4` part-level calculator. |
| **4** | **False rejects (genuine photos)** | `<= 2%` | **`0.00%` (`0 / 10` rejected, `0 / 10` flagged `REVIEW`)** | Measured on 10 v1 genuine seed photos (`5` 4W + `5` 2W); must be re-verified on `500+` night/rain/close-up field photos (`S1.3`, `S4.9`). |
| **5** | **Slot accuracy & read-back exact match** | Slot F1 `>= 0.95` · Read-back exact `>= 0.98` | **Local deterministic (`n=20`): `0.6400` Micro F1 (`0.5054` Macro F1) · `0.8182` Exact (`18/22`)** <br> **Bounded Benign Gemini (`n=5` merged): `0.6102` Micro F1 · `1.0000` Exact (`9/9`)** | Prompt-injection safety: **`0` leaks**. Exposes exact root causes (`hi-IN` deterministic `0.4348` F1; Gemini `"car"`/`"bike"` enum drift & VRN copied into `policy_reference`). |
| **Guard** | **Fast-track agreement / Attack catch** | `>= 97%` agree · `0` open flag (`>= 98%` reuse / `>= 95%` screen recall) | **Attack catch (`n=21` full vision): `100.0%` (`21/21` `REVIEW`/`REJECT`)**; `smoke` metadata/dHash baseline: `23.81%` (`5/21`) | **Critical caveat:** Full baseline `reuse_recall = 1.0` occurred indirectly via category mismatch / spoof score / no-vehicle fallback — **zero explicit perceptual-hash duplicate index** exists yet (`S3.7`). |

---

## 2. Granular Baseline Breakdowns

### 2.1 Voice & Slot Extraction by Language (`voice/manifest.jsonl`, `n=20`)
- **WER / CER note:** Smoke set uses `synthetic_text` transcripts (`WER = 0.0000` text normalization fidelity); real audio phone WER/CER begins as Stage 1–3 field recordings populate `S1.1`.
- **Language detection accuracy:** `1.0000` across smoke samples.
- **Per-language deterministic Micro F1 (`local-deterministic`):**
  - `en-IN` (`n=6`): **`0.8000`**
  - `hinglish` (`n=6`): **`0.6667`**
  - `kn-IN` (`n=2`): **`0.5882`**
  - `hi-IN` (`n=4`): **`0.4348`**
  - `ta-IN` (`n=1`): **`0.4444`**
  - `te-IN` (`n=1`): **`0.4444`**

### 2.2 Bounded Benign Gemini Comparison (`n=5` non-adversarial IDs)
Executed once strictly on non-adversarial, `allow_external_paid_api=True` entries (`VOICE-SMK-01`, `06`, `11`, `15`, `17`):
- **Provider resolved:** `gemini:gemini-flash-lite-latest` (after configured fallback from `gemini-carbon` HTTP 404).
- **Exact match (`claimed_registration`, `policy_reference`, `incident_date`):** **`1.0000` (`9 / 9`)**.
- **Slot Micro F1 (`0.6102` merged):** Dropped vs deterministic (`0.6400`) on `vehicle_type` (`0.00` F1) because the unstructured v1 LLM prompt emits `"car"` / `"bike"` instead of schema-validated `"four_wheeler"` / `"two_wheeler"`, emits `"accident"` instead of `"own_damage_accident"`, and occasionally copies a VRN into `policy_reference`. **Directly motivates Stage 2 `S2.7` Pydantic grounded slot contracts.**

### 2.3 Evidence & Attack Confusion Matrix (`full` 5-stage local vision pipeline, `n=31`)

| Gold \ Predicted | `PASS` | `REVIEW` | `REJECT` |
|---|---|---|---|
| `PASS` (`10` genuine seeds) | **10** | 0 | 0 |
| `REVIEW` (`17` screen / manip / reuse / mismatch) | 0 | **15** | 2 |
| `REJECT` (`4` non-vehicle / corrupt) | 0 | 0 | **4** |

- **Smoke mode (lightweight CPU/no-PyTorch PR baseline):** `genuine_false_reject = 0.0000`, `attack_catch_rate = 0.2381` (`reuse_recall = 0.6667` via Pillow `dHash`, corrupt files caught `2/2`, `screen_recapture = 0.0` when neural net weights are absent in CI).

### 2.4 Repair Estimate Accuracy (`estimate/manifest.jsonl`, `n=10` smoke calibration seeds)

| Slice | Count | Median APE | Share Within 25% | Mean Signed Bias | Direction |
|---|---|---|---|---|---|
| **Overall** | `10` | **`0.3740` (`37.40%`)** | `0.4000` | `-0.3724` | `under` |
| `four_wheeler` | `5` | `0.3608` | `0.4000` | `-0.4242` | `under` |
| `two_wheeler` | `5` | `0.3871` | `0.4000` | `-0.3206` | `under` |
| `under_50000` (Regulated lane) | `8` | **`0.4115` (`41.15%`)** | `0.2500` | `-0.4122` | `under` |
| `gte_50000` | `2` | `0.2132` | `1.0000` | `-0.2132` | `under` |

### 2.5 Latency Percentiles & Estimated Unit Cost (`S1.6`)

| Stage / Component | Samples | `p50` (ms) | `p95` (ms) | Cost Impact (`1 USD = ₹85`) |
|---|---|---|---|---|
| `voice_local` (deterministic slots) | `20` | `2.95 ms` | `7.01 ms` | `₹0.0000` |
| `voice_gemini` (5 benign calls) | `5` | `3,309.73 ms` | `3,426.37 ms` | ~`₹0.028` / LLM turn (flash-lite pricing) |
| `evidence_and_attack` (5-stage local CPU) | `31` | `1,327.90 ms` | `1,670.04 ms` | `~₹0.2125` / image (`local-vision-cpu` compute proxy) |
| `estimate` (`cost_estimator.py`) | `10` | `0.05 ms` | `0.08 ms` | `₹0.0000` |
| **Run Total (`56` usage events)** | — | — | — | **`$0.079173` (`₹6.7297` total · `₹0.1202` avg event)** |

---

## 3. Section 1.4 Targets Confirmation (`G1-5`)

Following Stage 1 baseline measurement, ClaimSathi AI **formally confirms** all five Section 1.4 North-Star targets and the Fast-Track Safety Guard as **unchanged Stage 4–5 release gates**, with zero relaxation:

1. **Time to complete file `<= 6 minutes`:** **CONFIRMED.** Gemini single-turn `p95` (`3.43 s`) + async multi-image vision (`S2.3`) keeps an 8-turn, 8-photo guided claim well inside 6 minutes once streaming STT (`S3.9`) replaces 30s batch uploads.
2. **First-time-right files `>= 85%`:** **CONFIRMED.** Monitored starting in Stage 5 shadow pilot (`S5.3`).
3. **Estimate error `<= 20%` Median APE (`< ₹50,000`):** **CONFIRMED.** Current `41.15%` under-estimation demonstrates that bbox-area multipliers are insufficient and validates building the Stage 4 Top-50 OEM part/labour/paint calculator (`S4.4`) on real partner invoices (`S1.5`).
4. **False rejects `<= 2%` on genuine photos:** **CONFIRMED.** Baseline sits at `0.00%` on clean seeds and will be tested against real lighting/rain/close-up field captures under `S3.5` `REVIEW`-over-`REJECT` policy.
5. **Core slot F1 `>= 0.95` & read-back exact match `>= 0.98`:** **CONFIRMED.** Baseline local (`0.6400`) and unstructured Gemini (`0.6102`) gaps are directly addressed by `S2.7` strict schema contracts, `S3.8` mandatory voice read-back confirmation, and per-language launch gating.
6. **Safety Guard (`>= 97%` fast-track agreement, `0` open integrity flags):** **CONFIRMED.**
