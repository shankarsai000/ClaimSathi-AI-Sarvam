"""Mock Insurer Test Doubles Implementing the `InsurerAdapter` Contract [S2.6][G-09]."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any, Dict, List

from ..config import get_settings
from ..schemas import validate_canonical_dossier
from .adapter import AdapterAck, InsurerAdapter, register_adapter

INSURER_ADAPTER_CATALOG: Dict[str, Dict[str, str]] = {
    "DEMO_INSURER_A": {
        "display_name": "Demo Insurer A — Bharat General Insurance (REST API v2)",
        "channel": "Official insurer API",
        "prefix": "DEMO-INS",
    },
    "DEMO_INSURER_B": {
        "display_name": "Demo Insurer B — Suraksha Motor Assurance (Partner API)",
        "channel": "Official insurer API",
        "prefix": "SRK-FNOL",
    },
    "DEMO_INSURER_C": {
        "display_name": "Demo Insurer C — National Motor Partner Portal",
        "channel": "Secure partner portal",
        "prefix": "NMP-CASE",
    },
}


class MockInsurerAdapter(InsurerAdapter):
    """Test-double implementation of InsurerAdapter for DEMO_INSURER_A/B/C."""

    def __init__(self, adapter_id: str) -> None:
        if adapter_id not in INSURER_ADAPTER_CATALOG:
            raise ValueError(f"Unsupported mock insurer adapter '{adapter_id}'.")
        meta = INSURER_ADAPTER_CATALOG[adapter_id]
        self.adapter_id = adapter_id
        self.display_name = meta["display_name"]
        self.channel = meta["channel"]
        self.prefix = meta["prefix"]

    def get_webhook_secret(self) -> str:
        return get_settings().insurer_webhook_default_secret

    def map_canonical(self, canonical: Dict[str, Any]) -> Dict[str, Any]:
        """Validate canonical schema v1.0.0 and transform to insurer-specific format."""
        validated = validate_canonical_dossier(canonical)
        if self.adapter_id == "DEMO_INSURER_B":
            return {
                "schema_standard": "SURAKSHA_FNOL_MOTOR_V1",
                "external_case_ref": validated["claim_id"],
                "policy_holder_ref": validated["customer_id"],
                "policy_id": validated["policy"]["policy_number"],
                "loss_event": {
                    "loss_date": validated["incident"]["date"],
                    "loss_city": validated["incident"]["location"],
                    "vehicle_category": validated["incident"]["vehicle_type"],
                    "damage_narrative": validated["incident"]["damage_description"],
                    "chronological_statement": validated["incident"].get("detailed_statement", ""),
                },
                "screened_attachments_count": (
                    len(validated["evidence"]["images"]) + len(validated["evidence"]["videos"])
                ),
                "human_review_flag": validated["validation"]["human_review_recommended"],
            }
        if self.adapter_id == "DEMO_INSURER_C":
            return {
                "portal_envelope": "PARTNER_PORTAL_PACKAGE",
                "dossier_reference": validated["claim_id"],
                "insured_policy_no": validated["policy"]["policy_number"],
                "incident_summary": validated["incident"].get(
                    "description", validated["incident"]["damage_description"]
                ),
                "evidence_hashes": [
                    chk["sha256_hash"] for chk in validated["evidence"]["integrity_checks"]
                ],
                "customer_declaration_signed": validated["customer_confirmation"],
            }
        # Default: DEMO_INSURER_A
        return {
            "adapter": "DEMO_INSURER_A_MOTOR_API",
            "schema_version": validated["schema_version"],
            "claim_dossier_id": validated["claim_id"],
            "customer_id": validated["customer_id"],
            "insurance_line": validated["insurance_type"].upper(),
            "policy_reference": validated["policy"]["policy_number"],
            "incident_details": validated["incident"],
            "evidence_manifest": validated["evidence"]["integrity_checks"],
            "validation_summary": validated["validation"],
            "customer_confirmed": validated["customer_confirmation"],
        }

    async def submit_dossier(self, canonical: Dict[str, Any], idempotency_key: str) -> AdapterAck:
        mapped = self.map_canonical(canonical)
        digest = hashlib.sha256(f"{self.adapter_id}:{idempotency_key}".encode("utf-8")).hexdigest()
        submission_id = f"DEMO-SUB-{digest[:8].upper()}"
        insurer_ref = f"{self.prefix}-{digest[8:14].upper()}"
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()

        steps: List[Dict[str, str]] = [
            {
                "step": "1. Canonical Schema v1.0.0 Validated",
                "status": "completed",
                "detail": f"Canonical dossier for claim {canonical['claim_id']} validated against schema v1.0.0.",
                "timestamp": now_iso,
            },
            {
                "step": "2. Insurer Adapter Layer Mapping",
                "status": "completed",
                "detail": f"Canonical schema mapped to {self.display_name} format.",
                "timestamp": now_iso,
            },
            {
                "step": "3. Mock Insurer API — Payload Received",
                "status": "completed",
                "detail": f"Idempotent transmission (key={idempotency_key[:24]}) via {self.channel} succeeded.",
                "timestamp": now_iso,
            },
            {
                "step": "4. Mock Insurer Acknowledgement",
                "status": "completed",
                "detail": f"Submission ID {submission_id} acknowledged by {self.adapter_id}.",
                "timestamp": now_iso,
            },
            {
                "step": "5. Demo Claim Reference & Processing Status",
                "status": "received",
                "detail": f"Generated insurer reference {insurer_ref} with status 'received' (Demo only).",
                "timestamp": now_iso,
            },
        ]

        return AdapterAck(
            submission_id=submission_id,
            insurer_claim_reference=insurer_ref,
            recipient=self.adapter_id,
            recipient_display_name=self.display_name,
            delivery_status="simulated_success",
            processing_status="received",
            mapped_payload=mapped,
            pipeline_steps=steps,
            accepted_at=now,
        )


for _adapter_key in INSURER_ADAPTER_CATALOG:
    register_adapter(MockInsurerAdapter(_adapter_key))
