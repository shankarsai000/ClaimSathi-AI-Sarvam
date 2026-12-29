# Shadow Pilot Protocol (`S5.3` / `G-21`)

> **Engineering Guidance Only:** Not legal advice. Live partner claims MUST NOT be ingested until signed data-sharing MOUs (`docs/templates/partner_data_consent_mou.md`) and legal-reviewed consent notices are executed for every participating organisation.

## 1. Objective & Duration
- **Mode:** Strictly **non-decisive shadow mode** — licensed insurers and surveyors retain 100% of final claim decisions. Zero automated claim declines are structurally possible (`triage_engine.py` output domain: `fast_track`, `desk_review`, `field_survey`).
- **Duration:** 4–6 weeks targeting **`>= 100` real motor claims** (mix of 2W & 4W, `< ₹50,000` & `>= ₹50,000`).
- **Target Cohort:**
  - 3–5 partner garages/workshops (`filer` & `org_admin` workspace in `/workspace`).
  - 1–2 licensed surveyors (`surveyor` / `reviewer` queue in `/reviewer-queue`).
  - 2–3 fleet or insurance agent desks (`on_behalf_claims` with customer OTP consent).

## 2. Pre-Claim #1 Entry Checklist
- [ ] Signed data-sharing & anonymization MOU on file for each partner org (`G0-6`).
- [ ] DPDP notice & consent wording reviewed by legal counsel (designed for alignment with the DPDP Act, 2023 and the DPDP Rules, 2025).
- [ ] Partner workspace provisioned with RLS isolation (`claimsathi_app` `NOBYPASSRLS`) and `india_only` mode verified where required.
- [ ] Weekly review slot booked with Claims Advisor + Engineering Lead.

## 3. Data Collection & Telemetry
Every shadow claim exports one de-identified JSONL row capturing:
- Partner org ID, vehicle type (`two_wheeler` / `four_wheeler`), language (`en-IN`, `hi-IN`, `kn-IN`, `te-IN`, `ta-IN`).
- Voice Slot F1 and read-back exact match confirmation status.
- Evidence integrity verdict (`PASS`/`REVIEW`/`REJECT`), attack type (if seeded red-team check), delayed/quarantined flags.
- Estimated repair INR vs final invoiced/approved INR (`< ₹50,000` calibration band).
- AI triage outcome vs licensed reviewer outcome (`fast_track` agreement target `>= 97%`; **0** integrity-flagged fast-tracks).
- Local-language CSAT score (1–5) and stage latencies (`intake`, `evidence`, `dossier`).

## 4. Weekly Failure Triage Cadence
Every Friday:
1. Run `python scripts/generate_pilot_report.py --input <shadow_cohort.jsonl> --verify-gate`.
2. Inspect every disagreement, false-reject, under/over-estimate > 25%, and multi-turn read-back case in the **Weekly Failure Review Log**.
3. Promote PII-scrubbed reviewer overrides through `scripts/export_overrides_to_golden.py` into `eval/datasets/overrides_staging/`.
4. Publish honest failure metrics alongside successes inside `docs/pilot/SHADOW_PILOT_REPORT.md`.

## 5. Exit Gate (`G5-3`)
- `>= 100` real consented claims processed with `0` data incidents.
- Fast-track reviewer agreement `>= 97%` and `0` claims fast-tracked with an open integrity/delayed/quarantined flag.
- All 5 North-Star metrics met or every gap documented with remediation plan and signed off by the Claims Advisor.
