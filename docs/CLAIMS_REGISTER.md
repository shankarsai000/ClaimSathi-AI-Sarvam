# ClaimSathi AI — Public Claims Register (`S0.1` / `G-05`)

> **Rule:** Every external, marketing, UI, documentation, or investor-pitch statement made about ClaimSathi AI must map to at least one verifiable **automated test**, **measured Stage 1 benchmark metric**, or **qualified legal review**. Unsubstantiated claims or banned overclaims are rejected in CI by [`scripts/check_wording.py`](../scripts/check_wording.py).

---

## 1. Master Claims Evidence Table

| Claim ID | Statement / Capability Claimed | Where Used | Evidence Type | Linked Evidence / Verification Target | Posture |
|---|---|---|---|---|---|
| **CLM-01** | **Posture toward Indian data protection law:** *"Designed for the DPDP Act, 2023 and the DPDP Rules, 2025"* (Rules notified Nov 2025 with ~18-month staggered rollout) | Landing page, `NewClaim.tsx`, `README.md`, `backend/app/` | Automated Test + Legal Review | [`test_stage0_p0_hotfixes.py`](../backend/tests/test_stage0_p0_hotfixes.py), [`test_motor_claim_fields.py`](../backend/tests/test_motor_claim_fields.py) (`dpdp-consent`, `dpdp-erase`, PII masking); **Legal counsel sign-off required in Stage 5 (`S5.4`)** | Engineering posture verified; legal review pending |
| **CLM-02** | **IRDAI 2026 governance & AI override metrics:** Tracks false-positive vs false-negative override rates with reason codes; human-only claim decline | Landing page, `evidence.py`, `ClaimDetail.tsx` | Automated Test + Stage 4 Advisor Sign-Off | [`test_verification_pipeline.py`](../backend/tests/test_verification_pipeline.py) (`test_cto_audit_gaps...`), `GET /api/v1/evidence/governance-metrics`; **Claims expert sign-off (`S4.6`)** | Implemented for overrides; full triage table in `S4.6` |
| **CLM-03** | **Own-damage 2W & 4W scope + `< ₹50,000` fast-track lane** | [`SCOPE_NOTE.md`](./SCOPE_NOTE.md), `LandingPage`, `SOLUTION_PITCH.md` | Regulatory Reference + Legal Review | Govt statement Dec 2025 / IRDAI digital assessment circulars `[1, 2, 3]` cited in [`PHASE2_FIX_AND_BUILD_PLAN_README.md`](../PHASE2_FIX_AND_BUILD_PLAN_README.md) | Engineering design aligned; legal review pending |
| **CLM-04** | **Motor claim field schema (Groups A–D):** *"ClaimSathi schema mapped to standard 2W/4W motor claim forms"* | `NewClaim.tsx`, `ClaimDetail.tsx`, `dossier_engine.py` | Automated Test | [`test_motor_claim_fields.py`](../backend/tests/test_motor_claim_fields.py) (Groups A, B, C & D field persistence, conditional validation, masking, canonical schema); `test_a10` in [`test_stage0_p0_hotfixes.py`](../backend/tests/test_stage0_p0_hotfixes.py) | Verified (`5 + 4` tests) |
| **CLM-05** | **Voice-first intake & model-name capture:** Multilingual STT + deterministic/LLM slot extraction preserving make/model (e.g., Bajaj Pulsar 220) without misrouting | `NewClaim.tsx`, `conversation.py`, `transcription.py` | Automated Test + Stage 1 Eval Metric | [`test_voice.py`](../backend/tests/test_voice.py) (27 tests); **Quantitative WER/CER & Slot F1 measured in Stage 1 (`S1.2`)** | Functional tests pass; Stage 1 accuracy baseline pending |
| **CLM-06** | **Empathetic pacing on accident reports & safety-first triage** | `conversation.py`, `speech.py`, `Landing` | Automated Test | [`test_voice.py`](../backend/tests/test_voice.py) (empathy & Gnani Timbre inline tag sanitization tests) | Functional tests pass |
| **CLM-07** | **Guided live capture session binding & WhatsApp handoff protection:** Tokenized single-use session blocks raw gallery uploads on live handoff links | `evidence.py`, `NewClaim.tsx`, `Landing` | Automated Test | [`test_verification_pipeline.py`](../backend/tests/test_verification_pipeline.py), [`test_security_sprint1_1.py`](../backend/tests/test_security_sprint1_1.py) | Verified (`400`/`403` session replay & gallery block tests) |
| **CLM-08** | **Evidence integrity, AI watermark signals & duplicate screening:** Magic bytes, EXIF/C2PA/SynthID risk signals (advisory, never sole proof), SHA-256 & 64-bit pHash | `evidence_engine.py`, `evidence/pipeline.py`, `Landing` | Automated Test + Stage 1 Attack Eval | [`test_verification_pipeline.py`](../backend/tests/test_verification_pipeline.py), `ml/datasets/*`; **Attack-set recall benchmark in Stage 1 (`S1.4`)** | Functional pipeline verified; attack recall baseline in `S1.4` |
| **CLM-09** | **Preliminary repair cost band (2W & 4W tiers):** Rule-based estimate band explicitly labelled for surveyor/adjuster review (final liability rests with insurer) | `cost_estimator.py`, `InteractivePlayground.tsx`, `NewClaim.tsx` | Automated Test + Stage 1 Estimate Benchmark | [`test_verification_pipeline.py`](../backend/tests/test_verification_pipeline.py); **Estimate MAPE vs partner invoices measured in Stage 1 (`S1.5`)** and upgraded to OEM part tables in `S4.4` | Preliminary band tested; benchmark accuracy in `S1.5` |
| **CLM-10** | **Customer isolation, RBAC hotfix & XSS protection:** Cross-customer claims return `403`, customer Group D writes return `403`, localized HTML dossier escapes user inputs | `authorization.py`, `claims.py`, `dossier_engine.py` | Automated Test | [`test_security_sprint1.py`](../backend/tests/test_security_sprint1.py), [`test_security_sprint1_1.py`](../backend/tests/test_security_sprint1_1.py), [`test_stage0_p0_hotfixes.py`](../backend/tests/test_stage0_p0_hotfixes.py) | Verified |
| **CLM-11** | **E-consent confirmation in Step 3 (`e-consent`):** Customer declaration uses typed confirmation + timestamped checkbox (no qualified legal digital signature claimed until `ADR-003`) | `NewClaim.tsx`, `dossier_engine.py` | Automated Test + ADR-003 Decision | [`test_motor_claim_fields.py`](../backend/tests/test_motor_claim_fields.py); formal e-signature (`Aadhaar eSign`) decided in **Stage 3 (`S3.10`, `ADR-003`)** | Accurate posture active |
| **CLM-12** | **End-to-end 9-section dossier & simulated insurer package exports:** English PDF, Canonical JSON, localized HTML, and `Surveyor & Workshop Package Adapter` | `dossier_engine.py`, `ClaimDetail.tsx`, `SOLUTION_PITCH.md` | Automated Test | [`test_claims.py`](../backend/tests/test_claims.py), [`test_master_flow.py`](../backend/tests/test_master_flow.py), [`test_motor_claim_fields.py`](../backend/tests/test_motor_claim_fields.py) | Verified (simulated gateway clearly disclosed) |

---

## 2. Per-Capability Language Matrix (As Measured / Configured)

ClaimSathi does **not** make blanket `"10+ languages"` claims across all subsystems. Language availability is tracked strictly per capability (`S0.1`, gated end-to-end in `S3.8`):

| Capability | Engine / Implementation | Configured / Supported List | Verified Status Today |
|---|---|---|---|
| **Speech-to-Text (Primary)** | Gnani Prisma v3.0 (`https://api.vachana.ai/stt/v3`) | Launch materials cover 9 Indian languages + Indian English (`hi`, `kn`, `te`, `ta`, `mr`, `bn`, `gu`, `ml`, `pa`, `en-IN`); **Urdu (`ur-IN`) is NOT on Prisma v3.0 launch list `[14]`** | Fallback failover only on `402/429/5xx`; Stage 1 (`S1.2`) measures per-language WER/Slot F1 |
| **Slot Extraction & Code-Mixed NLU** | `transcription.py` + `conversation.py` | Tested unit scenarios for English, Hinglish, Hindi, Kanglish, Kannada, Tenglish, Telugu, Tanglish, Tamil (`27` tests) | Unit-tested in [`test_voice.py`](../backend/tests/test_voice.py); full golden voice eval in Stage 1 (`S1.1`–`S1.2`) |
| **Text-to-Speech (Reply Voice)** | Gnani Timbre (`v2.5`/`v3.0`) | `hi-IN`, `kn-IN`, `te-IN`, `ta-IN`, `en-IN` | API adapter verified via mocked/live tests; turn latency measured in `S1.6` |
| **Localized HTML Dossier (`DOSSIER_I18N`)** | [`dossier_engine.py`](../backend/app/dossier_engine.py) | **5 languages:** English (`en`), Kannada (`kn`), Telugu (`te`), Hindi (`hi`), Tamil (`ta`) | Verified in tests; Stage 3 (`S3.8`) gates intake strictly to languages supported E2E |

---

## 3. Approved Wording Standard & Preserved Compatibility Identifiers

### Approved vs. Banned Terms (Enforced by `scripts/check_wording.py`)
| Concept | Disallowed Wording | Approved Wording (`S0.1`) |
|---|---|---|
| Privacy legislation | `"DPDP Act 2025"`, `"DPDP 2025"`, `"DPDP compliant"` | `"designed for the DPDP Act, 2023 and the DPDP Rules, 2025"` |
| Motor package role | `"TPA"`, `"Third-Party Administrator"` | `"surveyor and workshop package"` / `"licensed insurer and surveyor/adjuster"` |
| Legal posture | `"IRDAI compliant"`, `"BSA compliant"`, `"100% compliant"` | `"designed for"` / `"aligned with"` (until external legal sign-off) |
| Language claims | `"10+ languages"` blanket claim | List languages **per capability, as measured** (e.g., 9+EN STT; 5 dossier languages) |
| E-consent UI copy | `"Digital Signature"` (when typed full name + checkbox) | `"e-consent (OTP-verified)"` / `"e-consent confirmation (formal e-signature pending ADR-003)"` |
| Filesystem paths | Local Windows/macOS paths (`C:\Users\...`, `file:///d:/...`) | Repository-relative links (`../backend/...`) |

> **Zero-Breaking Schema Note:** Legacy internal API JSON keys (`dpdp_2025_compliance` in Canonical Schema JSON, `irdai_governance_compliant` in governance metrics JSON, and `insured_digital_signature` in `MotorClaimFormDetails`) are temporarily retained strictly as internal JSON field names for backward compatibility with existing Phase 1 tests and records until the versioned API migration in Stage 2/3, while all UI copy, labels, headings, and documentation adhere to the approved wording above.
