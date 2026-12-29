# DPDP Act, 2023 and DPDP Rules, 2025 Engineering Review Checklist (`S5.4` / `G-04`)

> **Disclaimer:** Engineering readiness checklist only — **designed for alignment with** the DPDP Act, 2023 and the DPDP Rules, 2025. **Not legal advice.** External legal counsel sign-off is required prior to commercial launch (`G5-4`).

| Control Area | Engineering Implementation | Repo Evidence | Legal Review Status |
|---|---|---|---|
| **Itemized Multilingual Notice** | Versioned SHA-256-hashed privacy notices across `en-IN`, `hi-IN`, `kn-IN`, `te-IN`, `ta-IN` | `backend/app/i18n.py` | `PENDING_LEGAL_COUNSEL` |
| **Affirmative Consent Ledger** | Append-only `evidence_ledger` `consent_recorded` events storing `privacy_notice_version`, `shown_or_played_hash`, language, and on-behalf `filer_user_id` + customer `otp_reference` | `backend/app/routes/claims.py`, `organisations.py`, `telephony.py` | `PENDING_LEGAL_COUNSEL` |
| **1-Click Consent Withdrawal** | `POST /api/claims/{claim_id}/consents/{consent_id}/withdraw` emits `consent_withdrawn` ledger event | `backend/app/routes/claims.py` | `PENDING_LEGAL_COUNSEL` |
| **Purpose Limitation & Data Minimization** | DigiLocker ephemeral OAuth2/PKCE tokens discarded after pull; outbound LLM calls redact phone/PAN/Aadhaar/plate/email | `backend/app/integrations/digilocker.py`, `backend/app/privacy/redactor.py` | `PENDING_LEGAL_COUNSEL` |
| **India-Region Residency Controls** | Indian-region S3/Postgres (`ap-south-1`); org-level `processing_mode='india_only'` fails closed before non-Indian network I/O | `docs/adr/ADR-002-data-residency.md`, `backend/app/config.py` | `PENDING_LEGAL_COUNSEL` |
| **Retention & Erasure Workflow** | Harmonizes 365-day statutory audit hash retention with raw media/PII deletion | `docs/security/RETENTION_AND_DELETION_SCHEDULE.md`, `scripts/audit_retention_purge.py` | `PENDING_LEGAL_COUNSEL` |
| **Breach Notification Playbook** | Incident commander rota, containment, CERT-In & Data Protection Board escalation checklist | `docs/runbooks/RUNBOOK_BREACH_RESPONSE.md` | `PENDING_LEGAL_COUNSEL` |
| **Vendor DPAs & No-Training Clauses** | Contractual template covering Gnani, Indian cloud host, and LLM providers | `docs/templates/VENDOR_AND_CUSTOMER_DPA_TEMPLATE.md` | `PENDING_LEGAL_COUNSEL` |
| **Grievance Redressal Contact** | Configurable org-level `support_footer_text` & DPO contact placeholder | `frontend/src/pages/FilerWorkspace.tsx`, Privacy Notice | `PENDING_LEGAL_COUNSEL` |

## Legal Counsel Sign-Off
- **Counsel Name / Firm:** *TBD*
- **Signature / Reference:** `PENDING_EXTERNAL_LEGAL_COUNSEL_SIGNOFF`
- **Date:** `PENDING`
