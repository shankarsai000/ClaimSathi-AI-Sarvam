# Security, Residency & Commercial Licence Summary (`S5.7`)

- **Authentication:** Asymmetric JWT signing with `JWKS` key rotation, `httpOnly`/`SameSite` refresh token cookie families with replay revocation, CSRF double-submit header validation, hashed DB OTP challenges with sliding rate limits.
- **Tenant Isolation:** Non-superuser, `NOBYPASSRLS` PostgreSQL application role (`claimsathi_app`) enforcing strict `organisation_id = current_org_id()` RLS policies across claims, memberships, on-behalf OTP consent records, override feedback, registry checks, and cost ledger tables.
- **Storage & Cryptography:** Indian-region (`ap-south-1`) WORM Object Lock originals bucket separated from derived thumbnails bucket; append-only hash-chained `evidence_ledger` with PostgreSQL advisory locking and KMS-signed WORM head anchors; PAdES cryptographic signature on PDF/A-3B dossiers.
- **Data Minimization:** PII identifiers (phone, email, PAN, Aadhaar, registration plate) redacted before outbound external LLM calls; DigiLocker OAuth2/PKCE tokens discarded immediately after document fetch; XML XXE parser guards enforced.
- **Commercial IP Cleanliness:** `scripts/scan_licences.py --strict-commercial` passes with **`0` AGPL/CarDD/unlicensed assets** (`fasterrcnn_mobilenet_v3_large_fpn` & `mobilenet_v3_small` BSD-3-Clause, OpenCV Apache-2.0).
- **Automated Security Gates:** Bandit SAST (`0` High/Critical), `npm audit --audit-level=high` (`0` High/Critical), `check_wording.py` (`0` violations). External penetration test tracked in `docs/security/PENTEST_TRACKER.md`.
