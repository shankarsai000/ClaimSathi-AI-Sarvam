"""KMS / HSM Abstracted Signing Interface for Evidence Ledger Heads [S3.1][G-08].

Supports:
- `aws_kms`: AWS KMS asymmetric signing (`ECDSA_SHA_256`) where app runtime never holds raw private key bytes.
- `http_hsm`: Remote signing daemon / Vault Transit HTTP endpoint (`POST /sign`, `GET /public-key`).
- `local_hsm`: Dev/CI encapsulated Ed25519/ECDSA-P256 signer keeping private key isolated in closure with zero export API.
"""

from __future__ import annotations

import base64
import logging
import threading
from abc import ABC, abstractmethod
from typing import Optional

import boto3
import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from ..config import get_settings

logger = logging.getLogger("claimsathi.ledger.kms")


def verify_digest_signature(
    digest_bytes: bytes,
    signature_bytes: bytes,
    public_key_pem: bytes,
    algorithm: str = "Ed25519",
) -> bool:
    """Verify a raw digest signature against an immutable public key PEM."""
    try:
        pub_key = serialization.load_pem_public_key(public_key_pem)
        norm_alg = (algorithm or "Ed25519").strip().upper()
        if norm_alg == "ED25519" and isinstance(pub_key, Ed25519PublicKey):
            pub_key.verify(signature_bytes, digest_bytes)
            return True
        if norm_alg in ("ECDSA_SHA_256", "ES256") and isinstance(pub_key, ec.EllipticCurvePublicKey):
            pub_key.verify(signature_bytes, digest_bytes, ec.ECDSA(hashes.SHA256()))
            return True
        # Fallback auto-detection by key type
        if isinstance(pub_key, Ed25519PublicKey):
            pub_key.verify(signature_bytes, digest_bytes)
            return True
        if isinstance(pub_key, ec.EllipticCurvePublicKey):
            pub_key.verify(signature_bytes, digest_bytes, ec.ECDSA(hashes.SHA256()))
            return True
        return False
    except (InvalidSignature, ValueError, TypeError):
        return False


class LedgerKMSSigner(ABC):
    """Non-exportable signing abstraction over ledger head digests."""

    @property
    @abstractmethod
    def key_id(self) -> str:
        ...

    @property
    @abstractmethod
    def algorithm(self) -> str:
        ...

    @abstractmethod
    def sign_digest(self, digest_bytes: bytes) -> bytes:
        ...

    @abstractmethod
    def get_public_key_pem(self) -> bytes:
        ...


class LocalHsmLedgerSigner(LedgerKMSSigner):
    """Dev/CI signing backend encapsulating private key inside a non-exportable closure."""

    def __init__(self, *, key_id: str, private_key_pem: Optional[bytes] = None) -> None:
        self._key_id = key_id
        if private_key_pem:
            priv_key = serialization.load_pem_private_key(private_key_pem, password=None)
        else:
            priv_key = Ed25519PrivateKey.generate()

        if isinstance(priv_key, Ed25519PrivateKey):
            self._algorithm = "Ed25519"

            def _sign_fn(digest: bytes) -> bytes:
                return priv_key.sign(digest)

        elif isinstance(priv_key, ec.EllipticCurvePrivateKey):
            self._algorithm = "ECDSA_SHA_256"

            def _sign_fn(digest: bytes) -> bytes:
                return priv_key.sign(digest, ec.ECDSA(hashes.SHA256()))

        else:
            raise ValueError(
                f"Unsupported ledger signing key type: {type(priv_key).__name__}. "
                "Expected Ed25519 or ECDSA P-256."
            )

        self._sign_fn = _sign_fn
        self._public_key_pem = priv_key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )

    @property
    def key_id(self) -> str:
        return self._key_id

    @property
    def algorithm(self) -> str:
        return self._algorithm

    def sign_digest(self, digest_bytes: bytes) -> bytes:
        return self._sign_fn(digest_bytes)

    def get_public_key_pem(self) -> bytes:
        return self._public_key_pem


class AwsKmsLedgerSigner(LedgerKMSSigner):
    """Production AWS KMS asymmetric signer (private key never leaves HSM)."""

    def __init__(self, *, key_id: str, region: str) -> None:
        self._key_id = key_id
        self._algorithm = "ECDSA_SHA_256"
        self._client = boto3.client("kms", region_name=region)
        self._public_key_pem: Optional[bytes] = None

    @property
    def key_id(self) -> str:
        return self._key_id

    @property
    def algorithm(self) -> str:
        return self._algorithm

    def sign_digest(self, digest_bytes: bytes) -> bytes:
        resp = self._client.sign(
            KeyId=self._key_id,
            Message=digest_bytes,
            MessageType="DIGEST",
            SigningAlgorithm="ECDSA_SHA_256",
        )
        return bytes(resp["Signature"])

    def get_public_key_pem(self) -> bytes:
        if self._public_key_pem is None:
            resp = self._client.get_public_key(KeyId=self._key_id)
            pub = serialization.load_der_public_key(bytes(resp["PublicKey"]))
            self._public_key_pem = pub.public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
        return self._public_key_pem


class HttpHsmLedgerSigner(LedgerKMSSigner):
    """Isolated signing daemon / Vault Transit HTTP client."""

    def __init__(self, *, key_id: str, endpoint_url: str, algorithm: str = "Ed25519") -> None:
        self._key_id = key_id
        self._endpoint_url = endpoint_url.rstrip("/")
        self._algorithm = algorithm
        self._public_key_pem: Optional[bytes] = None

    @property
    def key_id(self) -> str:
        return self._key_id

    @property
    def algorithm(self) -> str:
        return self._algorithm

    def sign_digest(self, digest_bytes: bytes) -> bytes:
        payload = {
            "key_id": self._key_id,
            "digest_b64": base64.b64encode(digest_bytes).decode("ascii"),
        }
        with httpx.Client(timeout=10.0) as client:
            resp = client.post(f"{self._endpoint_url}/sign", json=payload)
            resp.raise_for_status()
            data = resp.json()
        return base64.b64decode(str(data["signature_b64"]))

    def get_public_key_pem(self) -> bytes:
        if self._public_key_pem is None:
            with httpx.Client(timeout=10.0) as client:
                resp = client.get(f"{self._endpoint_url}/public-key", params={"key_id": self._key_id})
                resp.raise_for_status()
                self._public_key_pem = resp.content
        return self._public_key_pem


def fetch_rfc3161_tsa_token(digest_hex: str) -> Optional[str]:
    """Optional RFC-3161 Timestamp Authority anchor fetch; returns None when TSA URL is unset."""
    settings = get_settings()
    tsa_url = (settings.ledger_tsa_url or "").strip()
    if not tsa_url:
        return None
    try:
        with httpx.Client(timeout=5.0) as client:
            resp = client.post(tsa_url, json={"digest_sha256": digest_hex})
            resp.raise_for_status()
            if resp.headers.get("content-type", "").startswith("application/json"):
                return resp.json().get("tsa_token_b64")
            return base64.b64encode(resp.content).decode("ascii")
    except Exception as exc:
        logger.warning("Optional RFC-3161 TSA anchor skipped: %s", type(exc).__name__)
        return None


_signer_lock = threading.Lock()
_signer_singleton: Optional[LedgerKMSSigner] = None


def get_ledger_kms_signer() -> LedgerKMSSigner:
    """Return configured LedgerKMSSigner singleton."""
    global _signer_singleton
    with _signer_lock:
        if _signer_singleton is not None:
            return _signer_singleton
        settings = get_settings()
        provider = (settings.ledger_kms_provider or "local_hsm").strip().lower()
        key_id = (settings.ledger_kms_key_id or "cs-ledger-ed25519-2026-01").strip()

        if provider == "aws_kms":
            _signer_singleton = AwsKmsLedgerSigner(
                key_id=key_id,
                region=settings.get_effective_s3_region(),
            )
        elif provider == "http_hsm":
            if not settings.ledger_kms_endpoint_url:
                raise RuntimeError("LEDGER_KMS_ENDPOINT_URL is required when LEDGER_KMS_PROVIDER=http_hsm.")
            _signer_singleton = HttpHsmLedgerSigner(
                key_id=key_id,
                endpoint_url=settings.ledger_kms_endpoint_url,
            )
        else:
            priv_pem = (
                settings.ledger_kms_private_key_pem.replace("\\n", "\n").encode("utf-8")
                if settings.ledger_kms_private_key_pem and settings.ledger_kms_private_key_pem.strip()
                else None
            )
            _signer_singleton = LocalHsmLedgerSigner(key_id=key_id, private_key_pem=priv_pem)
        return _signer_singleton


def reset_ledger_kms_signer() -> None:
    global _signer_singleton
    with _signer_lock:
        _signer_singleton = None
