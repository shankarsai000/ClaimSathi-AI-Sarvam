# ADR-002: Indian Data Residency, Sovereign Inference & Per-Claim Cost Model

- **ID:** `ADR-002` (`S0.4` / `G-04`)
- **Status:** Accepted (Architecture Blueprint Implemented Incrementally in `S2.x`–`S5.x`)
- **Date:** 2026-12-06
- **Owner:** ClaimSathi AI Platform & Security Engineering
- **Regulatory Alignment:** Designed for DPDP Act, 2023 and the DPDP Rules, 2025, and Indian motor insurance claims handling requirements.

---

## 1. Context & Problem Statement

ClaimSathi AI processes sensitive Personal Data and motor claim artifacts belonging to Indian vehicle owners, surveyors, and insurers:
- Vehicle photographs (often containing visible registration plates and GPS EXIF metadata)
- Voice recordings and regional-language transcripts describing accident events
- Policy schedules, driver licences, RC books, repair estimates, and garage invoices
- Immutable SHA-256 evidence chains and claim dossiers

Sending unredacted Indian policyholder PII or storing raw evidence blobs outside India creates regulatory risk under the DPDP Act, 2023 and the DPDP Rules, 2025 (including cross-border transfer restrictions and sectoral localisation expectations in Indian insurance). At the same time, Stage 1–3 development needs affordable LLM/STT throughput before full sovereign GPU hosting scales in Stage 4–5.

---

## 2. Architecture Decision: 100% India Storage + Explicit Egress Modes

### 2.1 Primary Storage & Database Residency (Mandatory in All Modes)
All persistent state, backups, object storage, and audit logs MUST reside exclusively inside Indian cloud regions:
- **Primary Region:** AWS `ap-south-1` (Mumbai) — managed PostgreSQL (Supabase Mumbai or AWS RDS Mumbai with Row-Level Security), encrypted S3 evidence bucket (`SSE-KMS` with customer-managed KMS key), and Redis cache (`S2.3`).
- **Secondary / DR Region:** AWS `ap-south-2` (Hyderabad) — encrypted cross-region backup snapshots and cold audit-log archive.
- **No non-India persistence:** Raw uploaded images, audio recordings, PDFs, and PostgreSQL PII columns MUST NEVER be replicated to US or EU regions.

### 2.2 Two Runtime Inference Modes (`DATA_RESIDENCY_MODE`)
The backend configuration will expose two explicit modes (wired cleanly in Stage 2 `S2.6` and enforced across LLM/STT clients in `S3.x`–`S5.x`):

| Mode | Allowed Inference Providers | PII Boundary Control | Intended Stage / Deployment |
|---|---|---|---|
| `standard` | Vision/Spoof on-host in India (`ap-south-1`); SaaS LLM/STT allowed **only** with pre-egress PII redaction (`redaction_log` recorded) | **Mandatory Pre-Egress PII Redactor** strips VRN, chassis/VIN, policy ID, phone, Aadhaar/PAN, email, and policyholder name tokens before any external API payload | Stage 1–3 development & cost-efficient commercial tiers where insurer permits anonymised API calls |
| `india_only` **(fail-closed)** | **100% India-hosted endpoints only:** Self-hosted vision/spoof + self-hosted `Qwen2.5` (vLLM on Mumbai GPU) / Sarvam AI India endpoints / Azure OpenAI India (`Central India`) / GCP Vertex `asia-south1` | Non-India API hosts blocked at HTTP client allowlist layer (`ResidencyViolationError`); pre-egress PII scrubbing still runs as defence-in-depth | Insurer / enterprise pilots requiring strict sovereign in-country processing |

### 2.3 Pre-Egress PII Redaction Boundary
Before *any* payload leaves the `ap-south-1` VPC boundary in `standard` mode:
1. Regex + structured field masker removes: Indian VRN patterns (`[A-Z]{2}\d{1,2}[A-Z]{1,3}\d{4}`), 17-char VIN/chassis numbers, 12-digit Aadhaar, 10-char PAN, `+91`/10-digit mobile numbers, policy numbers, and claimant names.
2. Original values remain encrypted inside PostgreSQL (`ap-south-1`); the egress payload receives deterministic placeholders (`[REDACTED_VRN]`, `[REDACTED_PHONE]`, `[REDACTED_POLICY]`).
3. Every outbound redaction event logs `(claim_id, provider, destination_region, fields_redacted_count, timestamp)` into `audit_logs` — zero PII values are logged.

---

## 3. Infrastructure Options & INR Cost Model

Assumptions per average motor claim:
- `8` high-resolution damage photos (`~12 MB` stored 12 months + S3 lifecycle to Glacier Instant Retrieval)
- `2` voice turns / `90 seconds` total audio STT (`English` / `Hindi` / regional Indian language)
- `~6,000` LLM input tokens + `1,500` output tokens across narrative structuring, coverage check, and dossier summary
- FX reference: `1 USD = ₹85` (indicative infrastructure estimate, excluding GST)

### Deployment Options Compared
1. **Option 1 — Managed India Cloud DB/S3 + PII-Redacted Global SaaS LLM/STT (`standard` mode):**
   - RDS/Supabase `ap-south-1` + S3 `ap-south-1` + ECS/Cloud Run `ap-south-1` (`CPU` container for lightweight inference) + external LLM (`Gemini Flash` / `OpenAI mini` class) + STT (`Sarvam` / `Whisper API`).
2. **Option 2 — Hybrid India Sovereignty (`india_only` SaaS + Self-Hosted Vision VPC):**
   - Managed PostgreSQL/S3 `ap-south-1` + single `g5.xlarge` (`ap-south-1` A10G 24 GB) running `D-FINE` + `EfficientNetV2` spoof + `faster-whisper` STT (`ap-south-1`), paired with India-region SaaS LLM (`Sarvam` / `Azure Central India` / `Vertex asia-south1`).
3. **Option 3 — Full Self-Hosted India VPC (`india_only` Private GPU Cluster):**
   - Dedicated `ap-south-1` VPC with managed PostgreSQL/S3 + autoscaled `g5.xlarge` / `g5.2xlarge` nodes serving self-hosted vision, spoof, Whisper STT, and quantised `Qwen2.5-7B`/`1.5B` via vLLM. Zero external API calls.

### Estimated Per-Claim & Monthly Cost (INR)

| Volume Tier | Metric | Option 1 (`standard`, PII-Redacted SaaS) | Option 2 (Hybrid `india_only`) | Option 3 (Full VPC `india_only`) |
|---|---|---|---|---|
| **1,000 claims / mo** | Fixed Cloud Infra (DB, S3, Compute/GPU) | ₹6,500 / mo | ₹54,000 / mo (1x Spot/RI GPU + DB) | ₹78,000 / mo (2x `g5` or `g5.2xlarge`) |
| | Variable LLM / STT / Egress | ₹2.20 / claim (₹2,200) | ₹1.40 / claim (₹1,400 LLM only) | ₹0.35 / claim (₹350 S3/BW only) |
| | **Total Monthly / Effective Per-Claim** | **₹8,700 / mo (₹8.70 / claim)** | **₹55,400 / mo (₹55.40 / claim)** | **₹78,350 / mo (₹78.35 / claim)** |
| **10,000 claims / mo** | Fixed + Scaled Infra | ₹14,500 / mo | ₹68,000 / mo (DB + 1–2 GPU) | ₹1,15,000 / mo (autoscale 2–3 GPU) |
| | Variable LLM / STT / Egress | ₹2.10 / claim (₹21,000) | ₹1.30 / claim (₹13,000) | ₹0.30 / claim (₹3,000) |
| | **Total Monthly / Effective Per-Claim** | **₹35,500 / mo (₹3.55 / claim)** | **₹81,000 / mo (₹8.10 / claim)** | **₹1,18,000 / mo (₹11.80 / claim)** |
| **50,000 claims / mo** | Fixed + Scaled Infra | ₹38,000 / mo | ₹1,65,000 / mo (multi-GPU + Multi-AZ DB) | ₹2,85,000 / mo (reserved A10G/L4 fleet) |
| | Variable LLM / STT / Egress | ₹1.95 / claim (₹97,500) | ₹1.20 / claim (₹60,000) | ₹0.25 / claim (₹12,500) |
| | **Total Monthly / Effective Per-Claim** | **₹1,35,500 / mo (₹2.71 / claim)** | **₹2,25,000 / mo (₹4.50 / claim)** | **₹2,97,500 / mo (₹5.95 / claim)** |

---

## 4. Phased Implementation Plan

1. **Stage 1–2 (Seed / Early Pilots):** Run **Option 1** hosted in `ap-south-1` with strict pre-egress PII redaction and `standard` mode enabled by default, keeping variable cost under **₹9/claim** at `1,000 claims/mo`.
2. **Stage 2 (`S2.6`):** Implement `DATA_RESIDENCY_MODE=standard|india_only` guardrails in `backend/app/core/residency.py` so switching to `india_only` immediately fails closed on any non-India API host.
3. **Stage 4–5 (Commercial Insurer Scale >10k claims/mo):** Offer **Option 2 / Option 3** dedicated India VPC deployment (`₹4.50–₹11.80 / claim`) for enterprise insurer contracts requiring air-gapped sovereign inference.
