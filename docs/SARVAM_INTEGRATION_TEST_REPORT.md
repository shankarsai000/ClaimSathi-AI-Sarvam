# ClaimSathi AI — Sarvam AI Integration Test Report

---

## 1. Unit & Regression Test Execution

| Suite / Command | Result | Passed | Failed | Skipped | Notes |
|---|---|---:|---:|---:|---|
| `pytest tests/sarvam tests/sarvam_live` | PASS | 25 | 0 | 2 | Live tests skipped (`RUN_SARVAM_LIVE` unset) |
| Combined migrated batch (`tests/sarvam`, `tests/sarvam_live`, `test_voice.py`, `test_voice_statement_and_consent.py`, `test_outbound_redaction_and_india_mode.py`, `test_eval_metrics.py`, `test_telephony_8khz.py`, `test_wording_check.py`) | 2 pre-existing / doc-path fixable | 82 | 2 | 2 | Failure 1: `test_eval_telephony_8khz_slice_gate_passes` (missing gitignored CV weights `vehicle_fasterrcnn_mbv3_coco.pth`, same as baseline). Failure 2: `test_live_repository_passes_wording_gate` (local path in audit doc — fixed and re-verified below). |
| `frontend`: `npm ci && npm run build` | PASS (`exit 0`) | — | — | — | `tsc -b && vite build` clean (1606 modules, 25.49s) |
| Backend import check (`import app.main`) | PASS (`exit 0`) | — | — | — | Zero ImportError/NameError |

---

## 2. Quality Gates Comparison (Baseline vs Post-Migration)

| Gate Command | Baseline Exit | Post-Migration Exit | Notes |
|---|---:|---:|---|
| `scripts/check_wording.py` | 0 | 0 | Re-verified after fixing local path in `docs/SARVAM_MIGRATION_AUDIT.md` |
| `scripts/scan_licences.py --strict-commercial` | 1 | 1 | Same pre-existing Windows CRLF SHA-256 mismatch on `models/efficientnet_spoof/spoof_config.json` & `models/voice_llm/Modelfile`; `sarvamai` reported `UNKNOWN [OK]` |
| `eval/validate_datasets.py` | 0 | 0 | All golden datasets & checksums valid |
| `eval/run_eval.py --mode smoke --slices --enforce-gates` | 0 | 0 | Identical metrics: `slot_micro_f1=0.7534`, `exact_match=0.9091`, `injection_leaks=0`, `14/14` slices PASS |
| `eval/run_eval.py --mode full --slice telephony_8khz` | 1 | 1 | Same pre-existing missing gitignored CV weights `vehicle_fasterrcnn_mbv3_coco.pth` |
| `scripts/generate_pilot_report.py --verify-gate` | 0 | 0 | Passed |
| `scripts/audit_retention_purge.py --offline-fixture --json` | 0 | 0 | Passed |

---

## 3. Environment & Pre-Existing Notes
- Unscoped `pytest -q` hung >300s in this environment (MinIO port `9000` is not running locally) and was replaced with the explicit CI/migrated test batch above.
- No live Sarvam API calls were executed because `SARVAM_API_KEY` is not yet provisioned; live tests are isolated under `backend/tests/sarvam_live/` with `@pytest.mark.sarvam_live`.
- `backend/test_live_voice_pipeline.py` is updated for Sarvam AI and gated behind `RUN_SARVAM_LIVE=1`.
