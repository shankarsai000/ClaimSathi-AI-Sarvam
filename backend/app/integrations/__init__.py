"""Versioned Insurer Integration Adapters, Transactional Outbox & Signed Webhooks [S2.6][G-09]."""

from .adapter import (
    AdapterAck,
    InsurerAdapter,
    UnknownInsurerAdapterError,
    get_adapter,
    list_adapters,
    register_adapter,
)
from .mock_adapter import INSURER_ADAPTER_CATALOG, MockInsurerAdapter
from .webhooks import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    WebhookReplayError,
    WebhookSignatureError,
    sign_webhook_payload,
    verify_webhook_signature,
)

__all__ = [
    "AdapterAck",
    "INSURER_ADAPTER_CATALOG",
    "InsurerAdapter",
    "MockInsurerAdapter",
    "SIGNATURE_HEADER",
    "TIMESTAMP_HEADER",
    "UnknownInsurerAdapterError",
    "WebhookReplayError",
    "WebhookSignatureError",
    "get_adapter",
    "list_adapters",
    "register_adapter",
    "sign_webhook_payload",
    "verify_webhook_signature",
]
