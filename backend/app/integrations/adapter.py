"""Single Python Protocol / ABC Contract for Layer 2 Insurer Adapters [S2.6][G-09]."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any, Dict, List

from pydantic import BaseModel, Field


class UnknownInsurerAdapterError(KeyError):
    """Raised when referencing an unregistered insurer adapter ID."""


class AdapterAck(BaseModel):
    """Normalized acknowledgement returned by any InsurerAdapter implementation."""

    submission_id: str
    insurer_claim_reference: str
    recipient: str
    recipient_display_name: str
    delivery_status: str = "delivered"
    processing_status: str = "received"
    mapped_payload: Dict[str, Any] = Field(default_factory=dict)
    pipeline_steps: List[Dict[str, str]] = Field(default_factory=list)
    accepted_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class InsurerAdapter(ABC):
    """Abstract contract implemented by both test-double mock insurers and live insurer connectors."""

    adapter_id: str
    display_name: str
    channel: str

    @abstractmethod
    def map_canonical(self, canonical: Dict[str, Any]) -> Dict[str, Any]:
        """Transform Canonical Dossier v1.0.0 dict into the carrier-specific payload."""
        ...

    @abstractmethod
    async def submit_dossier(self, canonical: Dict[str, Any], idempotency_key: str) -> AdapterAck:
        """Deliver validated canonical payload idempotently to the target carrier."""
        ...

    @abstractmethod
    def get_webhook_secret(self) -> str:
        """Return shared HMAC secret used to verify callbacks from this adapter."""
        ...


_ADAPTER_REGISTRY: Dict[str, InsurerAdapter] = {}


def register_adapter(adapter: InsurerAdapter) -> None:
    _ADAPTER_REGISTRY[adapter.adapter_id] = adapter


def get_adapter(adapter_id: str) -> InsurerAdapter:
    if adapter_id not in _ADAPTER_REGISTRY:
        raise UnknownInsurerAdapterError(f"Unknown insurer adapter '{adapter_id}'.")
    return _ADAPTER_REGISTRY[adapter_id]


def list_adapters() -> List[Dict[str, str]]:
    return [
        {
            "adapter_id": a.adapter_id,
            "display_name": a.display_name,
            "channel": a.channel,
        }
        for a in _ADAPTER_REGISTRY.values()
    ]
