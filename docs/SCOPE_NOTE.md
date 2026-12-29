# ClaimSathi AI — Phase 2 Scope Note (`S0.5`)

> **Status:** Active (`Stage 0`, Baseline `13f3db1`) · **Linked From:** [`README.md`](../README.md) · [`SOLUTION_PITCH.md`](../SOLUTION_PITCH.md) · [`docs/CLAIMS_REGISTER.md`](./CLAIMS_REGISTER.md)  
> **Engineering Guidance Only:** Not legal advice. Regulatory alignment descriptions remain engineering posture until reviewed and signed off by qualified legal counsel.

---

## 1. In-Scope Lines & Loss Types (Phase 2)
This phase covers **First Notice of Loss (FNOL), guided live evidence intake, triage support, and dossier preparation** strictly for:
- **Private Two-Wheelers (2W):** Motorcycles and scooters registered for personal/private use.
- **Private Four-Wheelers (4W):** Private passenger cars/SUVs.
- **Covered Loss Types:**
  - **Own-Damage Accidental Collision / External Impact** (with particular product focus on sub-₹50,000 claims where digital/app-based assessment applies without a mandatory registered surveyor under IRDAI circulars `[1, 2]`).
  - **Vehicle Theft** (skipping driver-at-time-of-accident fields cleanly and collecting FIR/non-traceable status, original key custody, and hypothecation details).

## 2. Out of Scope / Capture-and-Hand-Off Only
- **Third-Party Bodily Injury / Death Claims (MACT):** Third-party liability and Motor Accident Claims Tribunal proceedings follow a separate statutory legal workflow. Where an accident involves injury or a third party, ClaimSathi captures the initial flags, injury/hospital notes, and FIR details, halts automated fast-tracking, and hands the complete file directly to the insurer.
- **Commercial Vehicles & Other Insurance Lines:** Commercial goods carriers, passenger taxis/buses, health insurance, life insurance, and property insurance are out of scope for Phase 2.
- **Automated Binding Claim Rejections:** Automation may recommend `fast_track`, `desk_review`, or `field_survey` (and Stage 4 enforces a strict type/runtime invariant that no automated path reaches `declined`). **Only an authorized human adjuster or insurer can decline a claim with a recorded reason.**

## 3. Non-Claims & Honest Terminology
- ClaimSathi does **not** claim to be `"compliant"` with the Digital Personal Data Protection (DPDP) Act, 2023, DPDP Rules, 2025, IRDAI circulars, or the Bharatiya Sakshya Adhiniyam (BSA) until qualified legal counsel reviews and signs off; all documentation uses **"designed for"**.
- Motor insurance packages are described strictly as **"surveyor and workshop packages"** or **"licensed insurer and surveyor/adjuster"** workflows (avoiding health-insurance intermediary acronyms).
- Typed consent confirmations are labelled **"e-consent confirmation (formal e-signature pending ADR-003)"** until an accredited e-signature mechanism (e.g., Aadhaar eSign) is evaluated and integrated.
- Groups A–D are described as **"the ClaimSathi schema mapped to standard motor claim forms"**.
