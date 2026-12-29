# ClaimSathi AI — Insurer Commercial Pack (`S5.7` / `G-21`)

> **Engineering & Commercial Readiness Pack** — prepared for insurer motor claims heads, underwriting teams, security auditors, and legal counsel.  
> **Disclaimer:** This pack contains engineering documentation and regulatory design mapping only, **not legal advice**. Final decisions on every motor claim remain exclusively with the licensed insurer and surveyor/adjuster.

## Pack Contents
1. **[Architecture & Data-Flow Diagrams](./ARCHITECTURE_AND_DATA_FLOW.md)** — End-to-end intake, async worker queue, `india_only` residency boundary, WORM S3, hash-chained `evidence_ledger`, and PAdES PDF/A-3B dossier flow.
2. **[Insurer Adapter Integration Guide](./INSURER_ADAPTER_INTEGRATION_GUIDE.md)** — Versioned `InsurerAdapter` contract (`S2.6`), transactional outbox, HMAC-SHA256 webhooks, and zero-integration ZIP bundle export (`GET /api/claims/{claim_id}/export-bundle`).
3. **[Security, Residency & Licence Summary](./SECURITY_AND_RESIDENCY_SUMMARY.md)** — Non-bypassable PostgreSQL RLS, asymmetric JWT + cookie/CSRF auth, PII redaction, Bandit/npm/licence gate evidence.
4. **[Regulatory Mapping & IRDAI Sandbox Note](./REGULATORY_MAPPING_AND_SANDBOX_NOTE.md)** — `< ₹50,000` digital motor assessment alignment, zero-auto-decline triage, BSA 2023 Sec 63(4) draft pack, DPDP Act, 2023 and the DPDP Rules, 2025 engineering mapping, and sandbox applicability.
5. **Companion Reports:**
   - [Shadow Pilot Report (`S5.3`)](../pilot/SHADOW_PILOT_REPORT.md) *(currently `pre_pilot_synthetic_validation`; live partner cohort pending `G0-6`)*
   - [Unit Economics & Pricing (`S5.6`)](../pricing/UNIT_ECONOMICS.md)
   - [SRE Game-Day 01 Report (`S5.5`)](../runbooks/GAME_DAY_01_REPORT.md)
   - [Pentest & Security Tracker (`S5.4`)](../security/PENTEST_TRACKER.md)
   - [Multi-Slice Evaluation Report (`S4.9`)](../SLICE_EVALUATION_REPORT.md)

## Four-Step Commercial Rollout Sequence
1. **Repeat Filers (Garages, Agents, Fleets):** Live `/workspace` B2B filing + ZIP bundle export with zero insurer API work.
2. **Licensed Surveyors:** Discounted/free triage + override queue (`/reviewer-queue`) in exchange for labelled final assessment data rights.
3. **First Insurer (`< ₹50,000` Own-Damage):** Explainable decision support (`fast_track` / `desk_review` / `field_survey`); insurer retains 100% final approval authority.
4. **Additional Insurers:** Onboard one insurer adapter at a time behind the versioned `InsurerAdapter` contract.

## Stage 5 Go/No-Go Checklist Status (Transparent Snapshot)
| Criterion | Status | Notes |
|---|---|---|
| Software & architecture delivered (`26/26` prompts, `51/51` items) | `READY` | All Phase 2 code, tests, CI gates, and packs built |
| Strict commercial licence scan (`0` AGPL/CarDD) | `READY` | `scripts/scan_licences.py --strict-commercial` EXIT 0 |
| `india_only` fail-closed residency guard | `READY` | Verified by automated tests & Game-Day 01 |
| 8 kHz telephony + B2B filer workspace + ZIP export | `READY` | `test_telephony_8khz.py` & `test_b2b_filer_workspace.py` PASS |
| Unit economics positive gross margin | `READY` | `UNIT_ECONOMICS.md` (`59%–91%` gross margin) |
| Live `>= 100` partner claims shadow pilot (`G5-3`) | `PENDING_EXTERNAL` | Requires `G0-6` signed partner MOUs |
| Claims Advisor triage sign-off (`G4-4`) | `PENDING_EXTERNAL` | `docs/TRIAGE_SIGNOFF_RECORD.md` |
| External / CERT-In pentest + legal counsel review (`G5-4`) | `PENDING_EXTERNAL` | `docs/security/PENTEST_TRACKER.md`, `DPDP_REVIEW_CHECKLIST.md` |
| `>= 3` paying/committed orgs + live insurer meeting (`G5-5`, `G5-6`) | `PENDING_EXTERNAL` | Commercial outreach phase |

## External Advisor Sign-Off Placeholders
- **Claims Advisor:** `PENDING_EXTERNAL_SIGNOFF` · Date: `PENDING`
- **Legal Counsel:** `PENDING_EXTERNAL_SIGNOFF` · Date: `PENDING`
- **First Insurer Technical Contact:** `PENDING_FIRST_MEETING` · Date: `PENDING`
