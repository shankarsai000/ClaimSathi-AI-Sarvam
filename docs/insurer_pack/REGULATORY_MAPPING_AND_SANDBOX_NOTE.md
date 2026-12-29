# Regulatory Mapping & IRDAI Sandbox Note (`S5.7`)

> **Disclaimer:** Engineering guidance only — **not legal advice**. All regulatory statements are designed for alignment with applicable Indian frameworks and require review by qualified Indian legal counsel prior to inclusion in contracts, tenders, or production launches.

| Regulatory Area | ClaimSathi Engineering Design | Counsel Review Status |
|---|---|---|
| **Motor Own-Damage Claims `< ₹50,000`** | Deterministic part-level Estimate Engine (`estimator.py`) applies an explicit safety margin (`₹45,000` ceiling for `fast_track`), routing borderline or complex claims to `desk_review` / `field_survey`. | `PENDING_LEGAL_COUNSEL` |
| **No Automated Rejection Principle** | Triage engine output domain is strictly `Literal["fast_track", "desk_review", "field_survey"]`. Zero code path can decline a claim automatically or reject for want of documents. | `PENDING_LEGAL_COUNSEL` |
| **IRDAI Fraud Monitoring Alignment** | Multi-modal integrity checks (reuse hash + pgvector, screen recapture, ANPR/place/time/device binding, story consistency) emit plain-language `REVIEW` flags rather than hard blocks; close-ups enter quarantine review. | `PENDING_LEGAL_COUNSEL` |
| **BSA, 2023 — Section 63(4) Electronic Evidence** | Generates draft pack with Part A pre-filled 1:1 from `evidence_ledger` SHA-256 hashes and Part B left strictly blank for independent qualified expert completion. Carries mandatory DRAFT disclaimer. | `PENDING_LEGAL_COUNSEL` |
| **DPDP Act, 2023 and the DPDP Rules, 2025** | Itemized SHA-256-hashed multilingual privacy notices (`en-IN`, `hi-IN`, `kn-IN`, `te-IN`, `ta-IN`), ledgered consent & 1-click withdrawal, `india_only` fail-closed residency mode, and retention purge auditor (`scripts/audit_retention_purge.py`). | `PENDING_LEGAL_COUNSEL` |

## IRDAI Regulatory Sandbox Applicability Assessment
- **Current Position:** Because ClaimSathi operates as a **non-decisive B2B decision-support & evidence-packaging platform** for garages, surveyors, fleets, and licensed insurers (holding zero underwriting risk, issuing zero policies, and issuing zero claim rejections), standard commercial deployment as a technology vendor to licensed insurers generally sits outside direct insurer licensing.
- **When Sandbox Applies:** If a partner insurer proposes using ClaimSathi inside an automated end-to-end straight-through-processing pilot deviating from standard claim settlement rules, joint legal review should assess whether an **IRDAI Regulatory Sandbox** filing is appropriate prior to live launch.
