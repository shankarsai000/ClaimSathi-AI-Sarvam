# DRAFT — Partner De-Identified Data & Commercial ML Consent Memorandum of Understanding (MOU)

> **LEGAL NOTICE (DRAFT TEMPLATE — NOT EXECUTED):** This template is engineering guidance only and **MUST** be reviewed, adapted, and approved by qualified Indian legal counsel prior to signature by any partner. It is designed for alignment with the `DPDP Act, 2023 and the DPDP Rules, 2025`, and Indian contract law, and does not constitute formal legal advice.

---

## 1. Parties

This Memorandum of Understanding ("**MOU**") is entered into on **`[DD Month YYYY]`** ("**Effective Date**") by and between:

1. **ClaimSathi AI (`[Registered Entity Name]`)**, having its principal place of business at **`[Registered Indian Address]`** ("**Recipient**" / "**ClaimSathi**"); and
2. **`[Partner Legal Name]`**, a **`[Proprietorship / Partnership / Private Limited Company]`** having its principal place of business at **`[Partner Address]`** ("**Data Partner**").

---

## 2. Purpose & Scope

The Data Partner operates in the Indian automotive repair, motor surveying, or fleet management domain and desires to contribute historical and/or ongoing **de-identified motor damage media and repair cost artifacts** ("**Contributed Dataset**") to enable ClaimSathi to train, validate, calibrate, and commercially operate computer-vision, document-parsing, and voice intake models for Indian motor claims.

---

## 3. Mandatory De-Identification & DPDP Act Safeguards

1. **Zero Unmasked Personal Data Transfer:** The Contributed Dataset SHALL be stripped of directly identifiable Personal Data prior to or strictly at the point of ingestion, including:
   - Policyholder / driver names, mobile numbers, email addresses, residential addresses, Aadhaar, PAN, and bank details;
   - Insurance policy numbers and full 17-character VIN/chassis numbers;
   - Vehicle Registration Numbers (VRN) and identifiable human faces (blurred/masked automatically upon upload if inadvertently visible in frames);
   - Original EXIF GPS coordinates from mobile camera images.
2. **Design Alignment with DPDP Act, 2023 and the DPDP Rules, 2025:**
   - The Data Partner represents that it holds lawful authority and/or valid notices/consents to share business workshop records after removing Data Principal identifiers.
   - ClaimSathi SHALL store and process the Contributed Dataset strictly inside Indian cloud regions (`ap-south-1` Mumbai / `ap-south-2` Hyderabad) per `ADR-002`, and SHALL NOT attempt re-identification of any individual vehicle owner.
   - Any residual Personal Data discovered post-upload SHALL be permanently erased within **72 hours** of detection or upon notice.

---

## 4. Commercial Licence Grant (Clean-Room IP)

Subject to Clause 3 (De-Identification), the Data Partner hereby grants ClaimSathi a **worldwide, perpetual, irrevocable, non-exclusive, royalty-free, sublicensable licence** to:
- Clean, annotate, augment, benchmark, and store the de-identified Contributed Dataset;
- Train, fine-tune, evaluate, and distribute proprietary or `Apache-2.0` / commercial ML model weights derived from the Contributed Dataset; and
- Use anonymised benchmark aggregates for regulatory documentation, audit dossiers, and product accuracy reporting (without attributing raw individual invoices to the Data Partner without written consent).

The Data Partner retains full ownership of its underlying workshop operations and raw customer records.

---

## 5. Consideration & Pilot Benefits

In recognition of the Data Partner's contribution of **`[Target: >= 150–300 de-identified sample sets]`**, ClaimSathi grants the Data Partner:
- Priority sandbox access to ClaimSathi's automated intake photo checklist and structured estimate summary tool during the Pilot Period (**`[6 months]`**); and
- Founding workshop partner status for regional parts/labour calibration feedback.

---

## 6. Confidentiality, Term & Termination

1. Both Parties shall hold commercial pricing schedules, API keys, and non-public dataset schemas confidential for **3 years**.
2. Either Party may terminate future dataset uploads upon **15 days' written notice**; termination does not affect models already trained on irreversibly aggregated/de-identified weights prior to termination, provided zero Personal Data remains stored.
3. This MOU is governed by the laws of India, with exclusive jurisdiction of courts at **`[City, State, India]`**.

---

## 7. Execution Block

| For ClaimSathi AI | For Data Partner |
|---|---|
| Signature: `______________________` | Signature: `______________________` |
| Name: `[Authorised Signatory]` | Name: `[Partner Signatory]` |
| Designation: `[Title]` | Designation: `[Title]` |
| Date: `[DD/MM/YYYY]` | Date: `[DD/MM/YYYY]` |
