# Architecture & Data-Flow Diagrams (`S5.7`)

## 1. End-to-End Platform Architecture
```mermaid
flowchart LR
    U["Claimant / Garage Filer\n(PWA + /workspace)"] -->|HTTPS + httpOnly Cookie + CSRF| API["FastAPI API Layer\n(RBAC + RLS Context)"]
    P["Inbound 8 kHz Phone\n(G.711 mu-law/A-law WS)"] --> API
    API -->|Originals| S3["Indian-Region WORM S3\n(ap-south-1 Object Lock)"]
    API -->|Atomic Tx| PG["PostgreSQL 17\n(claimsathi_app NOBYPASSRLS)"]
    PG --> W["Async Evidence Workers\n(BSD-3-Clause Vision + Spoof)"]
    W --> S3D["Derived S3 Bucket\n(Overlays / Thumbnails)"]
    API --> L["Append-Only evidence_ledger\n(Hash-Chained + KMS WORM Heads)"]
    API --> D["PAdES Signed PDF/A-3B\n+ BSA Sec 63(4) Draft Pack"]
    PG --> OB["Transactional Outbox\n(HMAC-SHA256 Webhooks)"]
    OB --> INS["Licensed Insurer\n& Surveyor/Adjuster"]
    API -->|Zero-Integration| ZIP["One-Click ZIP Bundle\n(PDF/A-3B + JSON + Cert + Manifest)"]
```

## 2. `india_only` Residency & Redaction Boundary
```mermaid
flowchart TD
    REQ["Inbound Voice / Text / Evidence"] --> RED["PII Redactor\n(Masks Phone, Email, PAN, Aadhaar, Plate)"]
    RED --> GATE{"org.processing_mode\n== 'india_only'?"}
    GATE -- Yes --> ALLOW["Allowlist Check\n(ap-south-1 / asia-south1 / Local VPC)"]
    ALLOW -- Match --> IND["Indian-Region Model / Local Deterministic"]
    ALLOW -- Mismatch --> BLOCK["FAIL CLOSED\nIndiaResidencyViolationError (HTTP 403)"]
    GATE -- No --> STD["Standard Multi-Provider\n(Redacted Payload + Auto 503 Failover)"]
```
