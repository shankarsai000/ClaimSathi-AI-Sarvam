# ClaimSathi AI — `v1-baseline` Measurement Report (`S0.2` / `G-02`)

> **Git Baseline Tag:** `v1-baseline` -> commit `13f3db10c16517383cc9f6532462e450bc4cae16`  
> **Reproducible Script:** [`scripts/measure_v1_baseline.py`](../scripts/measure_v1_baseline.py) (`python scripts/measure_v1_baseline.py`)  
> **Phase 2 Context:** Records baseline tests, frontend bundle build output, and per-endpoint latencies prior to Stage 2 Postgres & worker architecture refactoring.

---

## 1. Automated Test & Build Baseline

| Suite / Artifact | Observed Result | Scope & Environment Notes |
|---|---|---|
| **Backend `pytest` (Post Prompt `0.2`)** | **`109 passed, 1 deselected`** in `317.06s` | Ran across `backend/tests/` against local SQLite runtime; external Supabase DSN test (`test_postgresql_rls_zero_bypass_when_database_url_configured`) deselected until Stage 2 Postgres CI container (`S2.1`). |
| **Wording & Path Gate (`S0.1`)** | **`0` violations across `106` files** (`2.35s`) | Enforced by [`scripts/check_wording.py`](../scripts/check_wording.py) and [`test_wording_check.py`](../backend/tests/test_wording_check.py) (`3 passed`). |
| **Frontend Production Build** | **`tsc -b && vite build` exited `0`** (`6.04s`) | `1,597` modules transformed -> `dist/index.html` (`0.89 kB` / `0.51 kB` gzip), `dist/assets/index-*.css` (`48.90 kB` / `8.91 kB` gzip), `dist/assets/index-*.js` (`502.17 kB` / `134.98 kB` gzip). |

---

## 2. Observed Per-Endpoint Latency Baseline

Measured via `httpx.AsyncClient(ASGITransport(app=app))` against an isolated temporary SQLite database (`local-cognitive` NLU mode with external paid LLM API keys cleared so measurements reflect deterministic in-process execution):

| Endpoint | Samples (`n`) | Min (ms) | p50 (ms) | p95 (ms) | Max (ms) | Cold Start (ms) | Phase 2 Target (`Section 5.4`) |
|---|---:|---:|---:|---:|---:|---:|---|
| `GET /api/health` | 20 | 0.27 | 0.34 | **0.47** | 0.55 | - | `p95 <= 300 ms` |
| `POST /api/auth/login` | 20 | 78.78 | 89.04 | **117.05** | 128.69 | - | `p95 <= 300 ms` (PBKDF2 100k rounds) |
| `POST /api/claims/` | 20 | 47.62 | 70.64 | **82.04** | 85.55 | - | `p95 <= 300 ms` |
| `POST /api/claims/extract-text` *(local-cognitive)* | 20 | 3.21 | 4.26 | **5.09** | 5.50 | - | Streaming voice turn `p95 <= 2,500 ms` (`S3.9`) |
| `POST /api/v1/evidence/verify` *(1-photo inline CPU)* | 5 | 721.03 | 770.34 | **919.87** | 941.85 | **12,321.99** | Confirm `p95 <= 300 ms` (`S2.3`); Worker verdict `p95 <= 20,000 ms` |
| `POST /api/claims/{id}/report` | 20 | 66.09 | 121.08 | **131.67** | 157.62 | - | Dossier + signing `p95 <= 10,000 ms` (`S3.2`) |
| `GET /api/claims/{id}/report/pdf` | 20 | 39.69 | 45.64 | **51.90** | 56.45 | - | `p95 <= 300 ms` |

### Key Bottlenecks Confirmed by Baseline Numbers
1. **Inline Vision Inference Blocking HTTP (`A1` / `G-06`):** `POST /api/v1/evidence/verify` took **12,321.99 ms (`12.32 s`)** on its cold first request (loading PyTorch, YOLOv8s COCO, CarDD YOLOv8s, Bike YOLOv8s, and EfficientNetV2-S into API memory) and **`919.87 ms` p95** warm on CPU for a single frame. Under `50` concurrent multi-photo claims, synchronous HTTP inference blocks API workers — confirming why **Stage 2 `S2.3`** (direct-to-storage presigned upload + `< 300 ms` transactional enqueue + isolated worker processes) is `Never Cut`.
2. **External Model-Quality Gap (`G-02`):** Existing `pytest` tests prove software behavior, schema validation, and security isolation, NOT statistical accuracy across real Indian roadside audio or multi-phone images — addressed in **Stage 1 (`S1.1`–`S1.7`)**.
