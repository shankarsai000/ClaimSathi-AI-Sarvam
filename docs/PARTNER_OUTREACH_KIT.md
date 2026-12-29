# ClaimSathi AI — Partner Data Outreach Kit (`S0.7` / `G-21`)

- **Purpose:** Acquire ethically sourced, commercially cleared Indian 4-wheeler & 2-wheeler accident photographs, repair estimates/invoices, and regional-language damage descriptions so ClaimSathi AI can retire non-commercial academic datasets (`CarDD`) before Stage 4 commercial cutover (`ADR-001`).
- **Gate Target (`G0-6`):** Secure **at least 2 signed Partner Data & Consent MOUs** before crossing into commercial ML retraining (`S4.1`) or enterprise pilots.
- **Current Signed Count:** **0 / 2** (`G0-6` remains **OPEN** until executed MOUs are archived).

---

## 1. Target Partner Segments (Initial Cohort)

| Segment | Target Outreach | Target Signed | Primary Artifact Yield | Key Value Proposition for Partner |
|---|---|---|---|---|
| Independent & Multi-Brand Garages (Tier-1 & Tier-2 cities) | 3–5 workshops | >= 1 | Before/after repair photos (4W + 2W), itemised labour & parts invoices, dent/panel notes | Automated pre-inspection photo checklist + structured digital repair estimate summary that cuts surveyor back-and-forth |
| Licensed Insurance Surveyors / Loss Assessors | 1–2 assessors | >= 1 | Multi-angle inspection sets, approved vs claimed item breakdowns, fraud/recapture examples | Faster structured intake dossiers & regional-language FNOL note cleanup (human-in-the-loop assessment retained) |
| Commercial Fleets / Motor Agency Desks | 2–3 partners | Optional | Minor bumper/fender claims, 2-wheeler delivery fleet incidents, voice FNOL recordings (`English` & `Hindi`) | Faster FNOL triage dashboard & lower turnaround delay on small commercial claims |

---

## 2. Anonymised Data Handoff Specification

Partners MUST follow these anonymisation rules (and ClaimSathi AI runs an automated ingestion scrub prior to training storage):

1. **Images (`JPEG` / `PNG`):**
   - Prefer cropped or angle-clean vehicle panel views; where number plates, faces, or workshop banners appear, ClaimSathi AI applies automated plate/face blurring on ingestion in AWS `ap-south-1`.
   - Strip original GPS coordinates (`EXIF GPS*`) if the partner shares field phone originals without location tagging consent.
2. **Invoices / Repair Estimates (`PDF` / `Image`):**
   - Mask customer mobile numbers, home addresses, PAN/GST customer IDs, policy numbers, and full chassis/VIN digits (keep only `Make`, `Model`, `Year`, `Fuel Type`, part descriptions, OEM/OES rates, and labour hours).
3. **Consent & Licence Grant:**
   - Every partner signs [`docs/templates/partner_data_consent_mou.md`](./templates/partner_data_consent_mou.md) (after legal counsel review) granting ClaimSathi AI a perpetual, royalty-free, commercial ML training & evaluation licence over the *de-identified* corpus under the `DPDP Act, 2023 and the DPDP Rules, 2025`.

---

## 3. Initial Outreach Email / WhatsApp Pitch Template

> **Subject:** Pilot Collaboration: Zero-Cost Digital Damage Intake & Faster Claim Summaries for [Partner Name]
>
> Hello [Name],
>
> We are building **ClaimSathi AI**, an Indian motor-claim documentation assistant designed for garages, surveyors, and policyholders. Instead of chaotic WhatsApp photos and handwritten notes, ClaimSathi turns inspection photos and short `English` or `Hindi` voice notes into structured, insurer-ready claim summaries in under a minute.
>
> We are onboarding **2–3 founding Indian workshop & surveyor partners** for a lightweight data & workflow pilot:
> - **What you get (free during pilot):** Priority access to our automated multi-angle photo guide + structured repair estimate summary tool that reduces re-inspection delays.
> - **What we need:** 150–300 de-identified past vehicle damage photo sets and corresponding anonymised parts/labour estimates (with customer names, phone numbers, and policy IDs stripped), shared under a clear consent MOU designed for the `DPDP Act, 2023 and the DPDP Rules, 2025`.
>
> Can we schedule a 15-minute call this week to walk through a 20-sample pilot batch?
>
> Best regards,  
> [Founder Name], ClaimSathi AI

---

## 4. Outreach & MOU Execution Tracker

| Partner Alias | Segment | Location | Outreach Status | Samples Committed | Signed MOU Archive Ref |
|---|---|---|---|---|---|
| `PARTNER-GARAGE-01` | Multi-brand 4W/2W Workshop | Pending outreach | Not contacted | 0 | — |
| `PARTNER-GARAGE-02` | Independent Bodyshop | Pending outreach | Not contacted | 0 | — |
| `PARTNER-GARAGE-03` | Two-Wheeler Service Centre | Pending outreach | Not contacted | 0 | — |
| `PARTNER-SURVEYOR-01` | Licensed Motor Surveyor | Pending outreach | Not contacted | 0 | — |
| `PARTNER-FLEET-01` | Commercial / Agency Fleet | Pending outreach | Not contacted | 0 | — |
