# Provider Outage & `india_only` Egress Block Runbook (`S5.5` / `G-04`)

## 1. Sarvam AI Provider Outage (`ClaimSathiProviderFailureSpike`)
1. Confirm HTTP `5xx` / `429` / timeout rate via `claimsathi_provider_failures_total{stage, provider="sarvam*"}`.
2. Verify controlled degradation **without** falling back to any other external AI provider:
   - Conversational intake: proceeds on local deterministic grounded rules (`llm_provider="local-cognitive"`), preserving claim state and uploaded evidence.
   - STT / TTS endpoints: return sanitized `402`/`429`/`503`/`504` responses (`{"code": ..., "provider": "sarvam"}`); never fabricate transcripts or substitute mock audio.
   - Document AI jobs: stay in `evidence_jobs` retry/dead-letter queue without modifying WORM original documents.
3. If an offered language experiences degraded accuracy, temporarily disable it via the language capability gate (`backend/app/i18n/language_matrix.py`) until restored.
4. Once Sarvam recovers, replay smoke checks (`eval/run_eval.py --mode smoke --slices --enforce-gates`).

## 2. `india_only` Egress Guard Block (`ClaimSathiIndiaOnlyEgressBlocked`)
1. **Expected fail-closed behavior:** Organisations with `organisations.processing_mode = 'india_only'` MUST block non-Indian API hosts **before network I/O** (`IndiaResidencyViolationError` / HTTP `403`).
2. Never disable `india_only` mode to silence an alert!
3. Check the blocked provider host against `docs/EGRESS_NETWORK_POLICY.md` and `docs/adr/ADR-002-data-residency.md`.
4. Route the request exclusively to an approved Indian-region endpoint (`ap-south-1` / `asia-south1` / on-prem VPC) or local deterministic fallback.
