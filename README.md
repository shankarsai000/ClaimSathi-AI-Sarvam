# ClaimSathi AI — Sarvam AI Edition

> **Build Status: Day 4 of 5 (Work in Progress — Active Hackathon Build)**  
> Multilingual Motor Insurance Claims & Evidence Integrity Platform powered exclusively by **Sarvam AI** (`sarvamai==0.1.52`).  
> Engineering guidance only — designed for alignment with Indian motor claim safeguards and DPDP Act, 2023 / DPDP Rules, 2025 principles; external counsel sign-off is required before commercial launch.

See [`HACKATHON_PROGRESS.md`](./HACKATHON_PROGRESS.md) for the live 5-day build checklist.

---

## Target Architecture (Building Progressively Across Days 1–5)

```mermaid
flowchart LR
    U["Claimant / Garage / 8kHz Phone"] --> API["FastAPI Backend"]
    API --> GUARD["ResidencyTransport + SecretStr Config"]
    GUARD --> STT["Sarvam Saaras v4 STT (Day 2)"]
    GUARD --> TTS["Sarvam Bulbul v4 Flash TTS (Day 2)"]
    GUARD --> LLM["Sarvam 105B V2 Grounded NLU (Day 3)"]
    GUARD --> DOC["Sarvam Document AI /doc-ai/v1 (Day 4)"]
    API --> UI["React 18 Multilingual PWA (Day 5)"]
```

## 5-Day Progressive Build Roadmap

| Day | Focus | Status |
|---|---|---|
| **Day 1** | Core FastAPI bootstrap, Sarvam SDK client factory, `ResidencyTransport` egress guard, typed schemas/errors/retry, `/api/health`, offline unit tests | Completed |
| **Day 2** | Sarvam `saaras:v4` STT, `bulbul:v4-flash` TTS, 5-language capability gate, PII redaction | Completed |
| **Day 3** | Sarvam `sarvam-105b` Chat V2 grounded reasoning, allowlisted tools, 8 kHz G.711 telephony bridge | Completed |
| **Day 4** | Async Sarvam Document AI (`/doc-ai/v1`), WORM evidence pipeline, signed PDF/A-3B dossier | Completed |
| **Day 5** | React 18 PWA frontend, golden evaluation harness, CI workflows & architecture docs | Building next |

## What Is Included in Day 1

- `backend/app/config.py`: Centralized configuration with `SecretStr` `SARVAM_API_KEY`, model IDs (`saaras:v4`, `bulbul:v4-flash`, `sarvam-105b`, `sarvam-105b-conversations`), and `india_endpoint_allowlist` (`api.sarvam.ai`).
- `backend/app/privacy/egress_guard.py`: Fail-closed `ResidencyTransport` blocking non-allowlisted outbound hosts before socket I/O when `INDIA_ONLY_MODE=true`.
- `backend/app/integrations/sarvam/`: Reusable `AsyncSarvamAI` client factory, error hierarchy with secret sanitization, bounded exponential retry helper, Pydantic schemas, and non-network health reporting.
- `backend/app/routes/health.py` & `backend/app/main.py`: FastAPI entrypoint exposing `GET /` and `GET /api/health`.
- `backend/tests/test_sarvam_day1_foundation.py`: Offline unit test suite.

## Day 1 Local Setup & Tests

```powershell
cd backend
copy .env.example .env    # Leave SARVAM_API_KEY empty for offline tests
pip install -r requirements.txt
pytest -q
uvicorn app.main:app --reload --port 8080
```

- Root status: `http://127.0.0.1:8080/`
- Health & capability status: `http://127.0.0.1:8080/api/health`
