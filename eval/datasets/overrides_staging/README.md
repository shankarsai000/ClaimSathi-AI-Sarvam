# Reviewer Override Staging Dataset (`S4.7`)

Anonymized JSONL exports written by `POST /api/v1/reviewer/overrides/export` or `scripts/export_overrides_to_golden.py` land here for human curation into the golden evaluation datasets (`eval/datasets/`).

## Privacy & Redaction Guarantee
- Claimant names, phone numbers, email addresses, policy references, and registration plate strings are scrubbed via `redact_text_for_outbound` before persistence in `override_dataset_feedback` and excluded from exported JSONL payloads.
- Do not commit live production override exports to git; review, verify consent provenance, and promote curated entries through the dataset datasheet workflow.
