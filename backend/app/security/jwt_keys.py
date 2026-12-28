"""Asymmetric JWT Signing Keyring, Key Rotation & JWKS Publisher [S2.9][G-19].

Enforces strictly asymmetric algorithms (`EdDSA` via Ed25519 or `RS256` via RSA >= 2048-bit).
Explicitly rejects `HS256`, `HS384`, `HS512`, `none`, missing/unknown `kid`, and algorithm-key
confusion attacks.
"""

from __future__ import annotations

import base64
import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from uuid import uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey, RSAPublicKey
from fastapi import HTTPException

from ..config import get_settings

ALLOWED_JWT_ALGORITHMS = frozenset({"EdDSA", "RS256"})


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_decode(data: str) -> bytes:
    padding_str = "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode(data + padding_str)


def _int_to_b64url(val: int) -> str:
    byte_len = max(1, (val.bit_length() + 7) // 8)
    return _b64url_encode(val.to_bytes(byte_len, byteorder="big"))


def _detect_private_key_alg(private_key: Any) -> str:
    if isinstance(private_key, Ed25519PrivateKey):
        return "EdDSA"
    if isinstance(private_key, RSAPrivateKey):
        if private_key.key_size < 2048:
            raise ValueError("RSA signing key must be at least 2048 bits.")
        return "RS256"
    raise ValueError(
        f"Unsupported asymmetric private key type: {type(private_key).__name__}. "
        "Expected Ed25519PrivateKey or RSAPrivateKey (>=2048 bits)."
    )


def _detect_public_key_alg(public_key: Any) -> str:
    if isinstance(public_key, Ed25519PublicKey):
        return "EdDSA"
    if isinstance(public_key, RSAPublicKey):
        if public_key.key_size < 2048:
            raise ValueError("RSA verification key must be at least 2048 bits.")
        return "RS256"
    raise ValueError(
        f"Unsupported asymmetric public key type: {type(public_key).__name__}. "
        "Expected Ed25519PublicKey or RSAPublicKey (>=2048 bits)."
    )


def _public_key_to_jwk(kid: str, alg: str, public_key: Any) -> Dict[str, Any]:
    if isinstance(public_key, Ed25519PublicKey) and alg == "EdDSA":
        raw = public_key.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        return {
            "kty": "OKP",
            "crv": "Ed25519",
            "use": "sig",
            "alg": "EdDSA",
            "kid": kid,
            "x": _b64url_encode(raw),
        }
    if isinstance(public_key, RSAPublicKey) and alg == "RS256":
        nums = public_key.public_numbers()
        return {
            "kty": "RSA",
            "use": "sig",
            "alg": "RS256",
            "kid": kid,
            "n": _int_to_b64url(nums.n),
            "e": _int_to_b64url(nums.e),
        }
    raise ValueError(f"Key/algorithm mismatch for kid '{kid}': {type(public_key).__name__} vs {alg}")


@dataclass
class SigningKeyEntry:
    kid: str
    alg: str
    private_key: Any
    public_key: Any
    created_at: int


class JWTKeyManager:
    """Manages active asymmetric signing key and verification keyring (for zero-downtime rotation)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._active_entry: SigningKeyEntry
        self._verify_keys: Dict[str, Tuple[str, Any]] = {}
        self._initialize_from_settings()

    def _load_private_key_bytes_from_settings(self) -> Optional[bytes]:
        settings = get_settings()
        if settings.jwt_private_key_pem and settings.jwt_private_key_pem.strip():
            return settings.jwt_private_key_pem.replace("\\n", "\n").encode("utf-8")
        if settings.jwt_private_key_path and settings.jwt_private_key_path.strip():
            p = Path(settings.jwt_private_key_path.strip())
            if p.is_file():
                return p.read_bytes()
        return None

    def _initialize_from_settings(self) -> None:
        settings = get_settings()
        active_kid = (settings.jwt_active_kid or "cs-ed25519-2026-01").strip()
        pem_bytes = self._load_private_key_bytes_from_settings()

        if pem_bytes:
            priv_key = serialization.load_pem_private_key(pem_bytes, password=None)
            alg = _detect_private_key_alg(priv_key)
        elif settings.is_production:
            raise RuntimeError(
                "CRITICAL: Application startup aborted. Production asymmetric JWT signing requires "
                "'JWT_PRIVATE_KEY_PEM' or 'JWT_PRIVATE_KEY_PATH'."
            )
        else:
            pref_alg = (settings.jwt_algorithm or "EdDSA").strip()
            if pref_alg == "RS256":
                priv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
                alg = "RS256"
            else:
                priv_key = Ed25519PrivateKey.generate()
                alg = "EdDSA"

        pub_key = priv_key.public_key()
        self._active_entry = SigningKeyEntry(
            kid=active_kid,
            alg=alg,
            private_key=priv_key,
            public_key=pub_key,
            created_at=int(time.time()),
        )
        self._verify_keys[active_kid] = (alg, pub_key)

        if settings.jwt_verify_public_keys_json and settings.jwt_verify_public_keys_json.strip():
            raw_map = json.loads(settings.jwt_verify_public_keys_json)
            if isinstance(raw_map, dict):
                for kid, pub_pem in raw_map.items():
                    if not kid or not pub_pem:
                        continue
                    pub_obj = serialization.load_pem_public_key(
                        str(pub_pem).replace("\\n", "\n").encode("utf-8")
                    )
                    pub_alg = _detect_public_key_alg(pub_obj)
                    self._verify_keys[str(kid).strip()] = (pub_alg, pub_obj)

    def get_active_kid(self) -> str:
        with self._lock:
            return self._active_entry.kid

    def get_active_algorithm(self) -> str:
        with self._lock:
            return self._active_entry.alg

    def rotate_signing_key(
        self,
        new_kid: Optional[str] = None,
        algorithm: str = "EdDSA",
        *,
        retain_previous: bool = True,
    ) -> str:
        """Rotate active signing key while keeping prior public keys in JWKS for seamless rollout."""
        alg = (algorithm or "EdDSA").strip()
        if alg not in ALLOWED_JWT_ALGORITHMS:
            raise ValueError(f"Unsupported rotation algorithm '{alg}'. Allowed: {sorted(ALLOWED_JWT_ALGORITHMS)}")
        if alg == "RS256":
            priv_key: Any = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        else:
            priv_key = Ed25519PrivateKey.generate()
        pub_key = priv_key.public_key()
        kid = (new_kid or f"cs-{alg.lower()}-{uuid4().hex[:8]}").strip()

        with self._lock:
            prev_kid = self._active_entry.kid
            if not retain_previous:
                self._verify_keys.clear()
            else:
                self._verify_keys.setdefault(prev_kid, (self._active_entry.alg, self._active_entry.public_key))
            self._active_entry = SigningKeyEntry(
                kid=kid,
                alg=alg,
                private_key=priv_key,
                public_key=pub_key,
                created_at=int(time.time()),
            )
            self._verify_keys[kid] = (alg, pub_key)
        return kid

    def sign_jwt(self, payload: Dict[str, Any], *, typ: str = "JWT") -> str:
        with self._lock:
            entry = self._active_entry
        header = {"alg": entry.alg, "typ": typ, "kid": entry.kid}
        header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
        payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")

        if entry.alg == "EdDSA" and isinstance(entry.private_key, Ed25519PrivateKey):
            signature = entry.private_key.sign(signing_input)
        elif entry.alg == "RS256" and isinstance(entry.private_key, RSAPrivateKey):
            signature = entry.private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        else:
            raise RuntimeError("Invalid active asymmetric signing key configuration.")

        return f"{header_b64}.{payload_b64}.{_b64url_encode(signature)}"

    def verify_jwt(self, token: str, *, expected_typ: str = "JWT") -> Dict[str, Any]:
        if not token or not isinstance(token, str):
            raise HTTPException(
                status_code=401,
                detail="Missing or invalid authentication token format.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        parts = token.strip().split(".")
        if len(parts) != 3:
            raise HTTPException(
                status_code=401,
                detail="Malformed authentication token.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        header_b64, payload_b64, sig_b64 = parts

        try:
            header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        except Exception:
            raise HTTPException(
                status_code=401,
                detail="Invalid authentication token header.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        alg = header.get("alg")
        if alg not in ALLOWED_JWT_ALGORITHMS:
            raise HTTPException(
                status_code=401,
                detail=f"Unsupported token algorithm '{alg}'. Only asymmetric EdDSA/RS256 tokens are accepted.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        if header.get("typ") != expected_typ:
            raise HTTPException(
                status_code=401,
                detail=f"Invalid token type. Expected '{expected_typ}'.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        kid = header.get("kid")
        if not kid or not isinstance(kid, str):
            raise HTTPException(
                status_code=401,
                detail="Authentication token missing required key identifier (kid).",
                headers={"WWW-Authenticate": "Bearer"},
            )

        with self._lock:
            key_info = self._verify_keys.get(kid)
        if not key_info:
            raise HTTPException(
                status_code=401,
                detail="Authentication token signed with unknown or retired key identifier.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        key_alg, pub_key = key_info
        if key_alg != alg:
            raise HTTPException(
                status_code=401,
                detail="Token algorithm does not match key identifier algorithm.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        try:
            sig_bytes = _b64url_decode(sig_b64)
        except Exception:
            raise HTTPException(
                status_code=401,
                detail="Invalid token signature encoding.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        try:
            if alg == "EdDSA" and isinstance(pub_key, Ed25519PublicKey):
                pub_key.verify(sig_bytes, signing_input)
            elif alg == "RS256" and isinstance(pub_key, RSAPublicKey):
                pub_key.verify(sig_bytes, signing_input, padding.PKCS1v15(), hashes.SHA256())
            else:
                raise InvalidSignature("Key/algorithm mismatch")
        except InvalidSignature:
            raise HTTPException(
                status_code=401,
                detail="Invalid authentication token signature.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        try:
            payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        except Exception:
            raise HTTPException(
                status_code=401,
                detail="Invalid authentication token payload.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        if not isinstance(payload, dict):
            raise HTTPException(
                status_code=401,
                detail="Invalid authentication token payload structure.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return payload

    def get_jwks(self) -> Dict[str, List[Dict[str, Any]]]:
        with self._lock:
            keys = [
                _public_key_to_jwk(kid, alg, pub_key)
                for kid, (alg, pub_key) in self._verify_keys.items()
            ]
        return {"keys": keys}


_key_manager_lock = threading.Lock()
_key_manager_singleton: Optional[JWTKeyManager] = None


def get_jwt_key_manager() -> JWTKeyManager:
    global _key_manager_singleton
    with _key_manager_lock:
        if _key_manager_singleton is None:
            _key_manager_singleton = JWTKeyManager()
        return _key_manager_singleton


def reset_jwt_key_manager() -> None:
    global _key_manager_singleton
    with _key_manager_lock:
        _key_manager_singleton = None
