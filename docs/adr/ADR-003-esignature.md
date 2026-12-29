# ADR-003: Policyholder e-Consent vs Aadhaar eSign Strategy (`S3.10`, `G-05`, `A11`)

- **Status:** Accepted (Engineering Decision — Requires External Legal Counsel Sign-Off Before Commercial Production)
- **Date:** 2026-12-23
- **Owners:** ClaimSathi AI Platform, Privacy & Legal-UX Engineering
- **Related Work Items:** `S3.1`, `S3.2`, `S3.3`, `S3.8`, `S3.10` (`G-05`, `G-08`, `A11`)

---

## 1. Context & Problem Statement

ClaimSathi AI collects voice narratives, vehicle photographs, policy identifiers, and personal declarations from Indian motor insurance policyholders during First Notice of Loss (FNOL) — often at the roadside on mid-range Android devices over unstable mobile networks.

Three frameworks inform how consent and declarations should be captured:
1. **Digital Personal Data Protection (DPDP) Act, 2023 & DPDP Rules, 2025** — designed for free, specific, informed, unconditional, and unambiguous consent, plus a symmetrical withdrawal path as easy as granting consent.
2. **Information Technology Act, 2000** — recognizes electronic records and electronic signatures (including Aadhaar eSign via licensed ESPs under CCA guidelines) subject to legal interpretation of specific insurer forms.
3. **Bharatiya Sakshya Adhiniyam (BSA), 2023 Section 63(4)** — requires cryptographic integrity metadata and human-executed certificate sign-off (Part B remains blank for the authorized custodian; see `S3.3`).

We must decide whether ClaimSathi AI should mandate **CCA-licensed Aadhaar eSign** for every motor FNOL intake, or use **OTP-verified, ledger-backed e-Consent** with optional Aadhaar eSign for specific high-risk documents.

---

## 2. Options Considered

### Option A — OTP-Verified Ledger-Backed e-Consent Only
- Policyholder hears/reads localized notice (`dpdp-v1.0`), verifies identity via hashed OTP challenge (`S2.9`), and submits consent.
- Every consent (`dpdp_intake`, `biometric_or_voice`, `live_camera`, `digilocker`) is appended to the hash-chained, WORM-anchored `evidence_ledger` with `{shown_or_played_hash, language, privacy_notice_version, timestamp, otp_reference, withdrawn}`.
- **Pros:** Low friction at roadside, works on unstable networks, zero per-signature eKYC vendor cost, no Aadhaar data minimization risk.
- **Cons:** Some insurers may still ask for a CCA-licensed Aadhaar eSign on high-value settlement discharge vouchers or subrogation deeds.

### Option B — Mandatory Aadhaar eSign (ESP / CCA) for Every Claim Intake
- Every claimant completes Aadhaar eSign OTP redirect during FNOL submission.
- **Pros:** Strong statutory signature tier under IT Act Second Schedule for legal instruments.
- **Cons:** High roadside abandonment (especially when mobile is not linked to Aadhaar), dependency on external ESP uptime, extra INR 10–25 per FNOL cost, and expanded PII/regulatory exposure.

### Option C — Hybrid Strategy (Selected)
- **Default for FNOL, Intake, Voice Read-Back & Privacy Consent:** OTP-verified, ledger-backed e-Consent (`evidence_ledger` `consent_recorded` + symmetrical 1-click `consent_withdrawn`), preserving:
  - `shown_or_played_hash` (SHA-256 of the exact localized notice shown or played)
  - `language` (must be enabled in `LANGUAGE_CAPABILITY_MATRIX`)
  - `privacy_notice_version` (`dpdp-v1.0`)
  - `timestamp` (UTC ISO-8601)
  - `otp_reference` (opaque challenge reference, never raw OTP or secret)
  - `withdrawn` boolean + immutable `consent_withdrawn` event upon 1-click withdrawal
- **Optional Plug-In for Insurer-Mandated Instruments:** Integrate a CCA-licensed Aadhaar eSign adapter behind a feature flag **only** for insurer-specific settlement forms (e.g., total-loss discharge vouchers, theft subrogation deeds, or formal litigation affidavits) where insurer counsel specifically mandates Aadhaar eSign.

---

## 3. Decision & Rationale

We adopt **Option C (Hybrid Strategy)** because:
1. It is designed for roadside usability and high completion rates during motor FNOL while maintaining strong cryptographic tamper-evidence via our hash-chained `evidence_ledger` (`S3.1`) and signed PDF/A-3B dossier (`S3.2`).
2. It supports DPDP Rules 2025 data minimization by avoiding unnecessary Aadhaar number/eKYC collection during standard minor/moderate repair claims.
3. It provides a symmetrical **1-click Withdrawal** endpoint (`POST /api/claims/{claim_id}/consents/{consent_id}/withdraw`) and single-query timeline (`GET /api/claims/{claim_id}/consents`).
4. It leaves an explicit architectural extension point (`esign_provider` adapter) for pilot insurers requiring CCA-licensed Aadhaar eSign on settlement/subrogation documents.

---

## 4. Consequences & Open Action Items

- **Implemented in Prompt 3.5 (`S3.10`):**
  - `POST /api/claims/{claim_id}/consents` & `POST /api/v1/evidence/dpdp-consent` record ledger-backed consent with notice hash, language, version, timestamp, and OTP reference.
  - `POST /api/claims/{claim_id}/consents/{consent_id}/withdraw` appends immutable `consent_withdrawn` events.
  - `GET /api/claims/{claim_id}/consents` retrieves complete grant/withdrawal history in one SQL query.
  - Frontend Step 3 DPDP card exposes symmetrical 1-click grant and withdraw buttons.
- **Legal Gate Before Commercial Launch:** External Indian insurance & privacy counsel must review whether specific pilot insurer policy wordings require Aadhaar eSign on FNOL declarations, and sign off on `dpdp-v1.0` notice wording in all enabled languages (`en-IN`, `hi-IN`, `kn-IN`, `te-IN`, `ta-IN`).
