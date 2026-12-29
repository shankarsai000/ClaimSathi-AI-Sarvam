# ClaimSathi AI — Container Egress Network Policy & India-Only Residency Architecture (S2.8 / G-04)

> **Engineering Architecture Document:** Describes defense-in-depth egress controls designed for Indian data-residency requirements (see [`ADR-002-data-residency.md`](./adr/ADR-002-data-residency.md)). Legal and regulatory sign-off for production deployments remains an external Stage 5 review gate.

---

## 1. Two-Layer Fail-Closed Egress Control

ClaimSathi AI enforces Indian data residency at **two independent layers** whenever `INDIA_ONLY_MODE=true` (or `RESIDENCY_MODE=india_only`) or an organisation sets `organisations.processing_mode = 'india_only'`:

1. **Application Layer (`backend/app/privacy/egress_guard.py`):**
   - All outbound speech (STT/TTS) and LLM HTTP clients wrap their socket transport in `ResidencyTransport` and execute `assert_egress_allowed(url, processing_mode=...)` **before** opening any network socket.
   - Any destination hostname outside `INDIA_ENDPOINT_ALLOWLIST` immediately raises `IndiaResidencyViolationError` (HTTP `403` at API boundaries) with zero bytes transmitted.
2. **Infrastructure / Container Layer (Kubernetes `NetworkPolicy` & VPC Firewall):**
   - Even if a misconfigured library bypasses `httpx`, the container egress policy drops all non-allowlisted outbound traffic at L3/L4.

---

## 2. Default `INDIA_ENDPOINT_ALLOWLIST`

| Host / Pattern | Region / Deployment | Purpose |
|---|---|---|
| `localhost`, `127.0.0.1`, `::1` | Local / In-Cluster VPC | Internal sidecars & local dev |
| `api.sarvam.ai`, `*.sarvam.ai` | Sarvam AI *(residency/DPA terms pending contractual verification)* | Single external AI provider (Saaras v4 STT, Bulbul v4 Flash TTS, Sarvam 105B LLM, Document AI) |
| `*.ap-south-1.amazonaws.com`, `*.ap-south-2.amazonaws.com` | Mumbai / Hyderabad (AWS India) | WORM S3 object storage & KMS |
| `*.claimsathi.in` | India VPC | First-party services & insurer gateways |

**Explicitly excluded in `india_only` mode:** all non-allowlisted external hosts (including legacy `api.groq.com`, `generativelanguage.googleapis.com`, `api.vachana.ai`, `api.openai.com`, `api.anthropic.com`).

---

## 3. Reference Kubernetes Egress `NetworkPolicy` (India-Only Namespace)

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: claimsathi-backend-india-only-egress
  namespace: claimsathi-prod-in
spec:
  podSelector:
    matchLabels:
      app.kubernetes.io/name: claimsathi-backend
  policyTypes:
    - Egress
  egress:
    # 1. CoreDNS lookup inside cluster
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: kube-system
      ports:
        - protocol: UDP
          port: 53
        - protocol: TCP
          port: 53
    # 2. Internal PostgreSQL, MinIO/S3 VPC endpoint, and local Ollama sidecar
    - to:
        - podSelector:
            matchLabels:
              app.kubernetes.io/part-of: claimsathi-core
      ports:
        - protocol: TCP
          port: 5432
        - protocol: TCP
          port: 9000
        - protocol: TCP
          port: 11434
    # 3. Approved Indian-region HTTPS egress CIDRs (managed via VPC NAT / PrivateLink)
    - to:
        - ipBlock:
            cidr: 10.240.0.0/16 # PrivateLink / VPC endpoint subnet for ap-south-1 / asia-south1 / Gnani VPC
      ports:
        - protocol: TCP
          port: 443
```

---

## 4. Local Docker Compose Hardening Note

For local `india_only` verification in Docker Compose, place `backend` and `evidence-worker` on an `internal: true` bridge network (`claimsathi_internal`) alongside `postgres`, `minio`, and `ollama`, removing default internet gateway egress from the inference worker containers.
