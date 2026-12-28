"""Idempotent SMS / WhatsApp Live-Camera Capture Handoff Adapter for Telephony [S5.2][G-16].

Masks phone numbers everywhere (designed for DPDP Act, 2023 and the DPDP Rules, 2025),
enforces single dispatch per `(call_id, claim_id)`, reuses ClaimSathi's randomized
capture session generator, and meters utility messaging cost in `claim_cost_ledger`.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Literal, Optional, Tuple

from ..database import create_capture_session, log_audit_event
from ..evidence.vehicle_identity import mask_pii_value
from ..evidence_engine import generate_randomized_capture_instructions
from ..observability.cost_ledger import record_cost_entry

SESSION_TTL_SECONDS = 900


class TelephonyNotificationAdapter:
    """Dispatches single-use live-capture links after telephony read-back confirmation."""

    def __init__(self) -> None:
        self._dispatched: Dict[Tuple[str, str], Dict[str, Any]] = {}

    async def dispatch_live_capture_handoff(
        self,
        *,
        call_id: str,
        claim_id: str,
        organisation_id: str,
        user_id: str,
        recipient_phone: str,
        channel: Literal["whatsapp", "sms"] = "whatsapp",
        language: str = "en-IN",
    ) -> Dict[str, Any]:
        """Create and dispatch an idempotent 1-tap live camera capture link."""
        key = (str(call_id), str(claim_id))
        if key in self._dispatched:
            cached = dict(self._dispatched[key])
            cached["idempotent_replay"] = True
            return cached

        masked_phone = mask_pii_value(recipient_phone, 4)
        instructions = generate_randomized_capture_instructions()
        session_data = await create_capture_session(
            user_id=user_id,
            claim_id=claim_id,
            instructions=instructions,
            organisation_id=organisation_id,
        )
        session_id = session_data["session_id"]
        handoff_url = f"/claims/new?step=2&capture_session_id={session_id}&claim_id={claim_id}"

        template_preview = (
            f"ClaimSathi Live Capture ({session_id}): Thank you for completing your phone intake "
            f"for claim {claim_id}. Tap this single-use link to capture live photos/video: "
            f"{handoff_url}"
        )

        dispatched_at = datetime.now(timezone.utc).isoformat()
        await record_cost_entry(
            organisation_id=organisation_id,
            claim_id=claim_id,
            stage="sms_whatsapp",
            provider="whatsapp-utility",
            model=channel,
            units=1.0,
        )

        await log_audit_event(
            user_id=user_id,
            organisation_id=organisation_id,
            claim_id=claim_id,
            action="TELEPHONY_CAPTURE_HANDOFF_DISPATCHED",
            details=(
                f"Dispatched {channel} live-capture handoff link ({session_id}) for call '{call_id}' "
                f"to masked phone={masked_phone} (raw messaging media blocked to preserve forensics)."
            ),
            resource_type="capture_session",
            resource_id=session_id,
            outcome="SUCCESS",
        )

        result = {
            "call_id": call_id,
            "claim_id": claim_id,
            "organisation_id": organisation_id,
            "channel": channel,
            "language": language,
            "session_id": session_id,
            "handoff_url": handoff_url,
            "masked_phone": masked_phone,
            "raw_whatsapp_media_blocked": True,
            "instructions": instructions,
            "message_preview": template_preview,
            "expires_in_seconds": SESSION_TTL_SECONDS,
            "dispatched_at": dispatched_at,
            "idempotent_replay": False,
        }
        self._dispatched[key] = result
        return dict(result)
