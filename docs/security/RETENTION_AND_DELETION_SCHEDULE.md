# Data Retention & Deletion Schedule (`S5.4`)

> **Disclaimer:** Designed for alignment with the DPDP Act, 2023 and the DPDP Rules, 2025 alongside statutory insurance audit/evidence record preservation obligations. Subject to external legal counsel confirmation before commercial launch.

| Data Category | Storage Location | Retention Window | Action at Expiry or Valid Withdrawal | Statutory Hash Preservation |
|---|---|---|---|---|
| **Raw Claim Photos / Videos / 8 kHz Audio** | WORM S3 (`ap-south-1`, originals bucket) | 365 days post-closure (or shorter per insurer SLA) | Delete raw media object version post-legal-hold expiry | SHA-256 digest & S3 key remain in `evidence_ledger` |
| **Derived Thumbnails / Annotated Overlays** | Derived S3 bucket (`ap-south-1`) | 365 days post-closure | Hard delete | N/A |
| **DigiLocker OAuth Access Tokens** | Ephemeral RAM only | **0 seconds post-pull** (immediately discarded) | Never persisted to disk or DB | Only masked doc status + SHA-256 digest stored |
| **OTP Challenges & On-Behalf Link Tokens** | PostgreSQL (HMAC-SHA256 hashed only) | 15-minute TTL (auto-expired) | Purge expired challenge rows nightly | Masked `otp_reference` digest kept in consent ledger |
| **Claimant PII Fields (raw phone/email)** | PostgreSQL (`users`, `claims`) | Active claim + retention window | Anonymize / redact on valid erasure request | `customer_id` opaque reference preserved |
| **Append-Only `evidence_ledger` & Audit Logs** | PostgreSQL (`evidence_ledger`, `audit_logs`) + WORM head anchors | 365 days minimum (statutory audit; zero raw media/PII) | Immutable — **never UPDATE/DELETE** within audit window | Hash-chained SHA-256 verified nightly |
| **Reviewer Override Feedback (`overrides_staging`)** | Repo/S3 de-identified JSONL | Rolling dataset version | Strictly PII-scrubbed (`phone`/`plate`/`email` redacted) | N/A |

## Operational Purge Verification
Run the auditable dry-run scanner prior to any scheduled purge:
```bash
python scripts/audit_retention_purge.py --retention-days 365 --dry-run
```
