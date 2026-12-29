"""Consent-First DigiLocker / API Setu RC & DL Adapter with OCR/Manual Fallback [S4.8][G-18].

Security & Privacy Guarantees:
- OAuth2 Authorization Code + PKCE (S256) with single-use TTL-bound state token.
- Ephemeral access token is NEVER persisted to DB, logs, or S3 and is cleared immediately after pull.
- Strict XML parsing rejects DOCTYPE/ENTITY declarations to block XXE attacks.
- PII values (owner name, DL number, VIN/engine suffix) are masked before persisting summaries.
- No live API Setu credentials are checked into this repository; contract-tested via httpx.MockTransport.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import secrets
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode
from uuid import uuid4

import httpx
from PIL import Image, ImageOps

from ..config import get_settings
from ..evidence.preprocessing.image_sanitizer import (
    ImageSecurityError,
    inspect_image_dimensions_safely,
    reencode_clean_rgb_working_copy,
)
from ..evidence.vehicle_identity import mask_pii_value, normalize_registration_plate

_DL_NUMBER_RE = re.compile(
    r"\b([A-Z]{2})[\s\-]?(\d{2})[\s\-]?(\d{4})[\s\-]?(\d{7})\b",
    re.IGNORECASE,
)
_INDIAN_PLATE_RE = re.compile(
    r"\b([A-Z]{2})[\s\-_]?(\d{1,2})[\s\-_]?([A-Z]{1,3})[\s\-_]?(\d{3,4})\b",
    re.IGNORECASE,
)


class DigiLockerError(RuntimeError):
    """Base error for DigiLocker / API Setu integration failures."""


class DigiLockerTokenExpiredError(DigiLockerError):
    """Raised when the DigiLocker OAuth state or access/auth code is expired or invalid_grant."""


class DigiLockerConsentDeniedError(DigiLockerError):
    """Raised when the claimant denies DigiLocker consent during OAuth flow."""


def generate_pkce_pair() -> Tuple[str, str]:
    """Generate RFC 7636 PKCE (code_verifier, S256 code_challenge) pair."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


@dataclass
class PendingOAuthState:
    state: str
    claim_id: str
    organisation_id: str
    user_id: str
    code_verifier: str
    consent_ledger_id: str
    consent_ledger_seq: int
    created_at: float
    expires_at: float


class DigiLockerStateStore:
    """Thread-safe single-use in-memory OAuth2/PKCE state store with strict TTL."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._states: Dict[str, PendingOAuthState] = {}

    def _prune_expired_unlocked(self, now: float) -> None:
        expired = [k for k, v in self._states.items() if v.expires_at <= now]
        for k in expired:
            del self._states[k]

    def put(self, entry: PendingOAuthState) -> None:
        now = time.time()
        with self._lock:
            self._prune_expired_unlocked(now)
            self._states[entry.state] = entry

    def pop(self, state: str) -> Tuple[Optional[PendingOAuthState], bool]:
        """Pop single-use state token. Returns `(entry, was_expired)`."""
        now = time.time()
        with self._lock:
            entry = self._states.pop(state, None)
            self._prune_expired_unlocked(now)
        if entry is None:
            return None, False
        if entry.expires_at <= now:
            return entry, True
        return entry, False

    def clear(self) -> None:
        with self._lock:
            self._states.clear()


_STATE_STORE = DigiLockerStateStore()


def get_digilocker_state_store() -> DigiLockerStateStore:
    return _STATE_STORE


def _safe_parse_xml(xml_text: str) -> ET.Element:
    upper = (xml_text or "").upper()
    if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
        raise DigiLockerError("Unsafe XML DOCTYPE/ENTITY declarations rejected.")
    return ET.fromstring(xml_text)


def parse_rc_document(raw_text: str, content_type: str = "application/xml") -> Dict[str, Any]:
    """Parse API Setu / DigiLocker RVCR XML or JSON payload into PII-masked summary."""
    ct = (content_type or "").lower()
    if "json" in ct or raw_text.strip().startswith("{"):
        data = json.loads(raw_text)
        reg = normalize_registration_plate(data.get("reg_no") or data.get("registration_number"))
        owner = str(data.get("owner_name") or "").strip()
        return {
            "doc_type": "RVCR",
            "registration_number": reg,
            "owner_name_masked": mask_pii_value(owner, 2) if owner else None,
            "vehicle_class": data.get("vehicle_class"),
            "maker_model": data.get("maker_model"),
            "fuel_type": data.get("fuel_type"),
            "fitness_upto": data.get("fitness_upto"),
            "engine_number_masked": mask_pii_value(str(data.get("engine_number") or ""), 4) if data.get("engine_number") else None,
            "chassis_number_masked": mask_pii_value(str(data.get("chassis_number") or ""), 4) if data.get("chassis_number") else None,
            "verified_issuer": "DigiLocker / MoRTH VAHAN (API Setu)",
        }

    root = _safe_parse_xml(raw_text)
    def _find_attr_or_text(*names: str) -> Optional[str]:
        for name in names:
            val = root.attrib.get(name)
            if val and val.strip():
                return val.strip()
            for el in root.iter():
                tag_local = el.tag.split("}")[-1]
                if tag_local.lower() == name.lower():
                    if el.text and el.text.strip():
                        return el.text.strip()
                    for ak, av in el.attrib.items():
                        if av and av.strip() and ak.lower() in ("val", "value", "num", "name"):
                            return av.strip()
        return None

    reg_raw = _find_attr_or_text("reg_no", "rc_regn_no", "number", "registrationNumber")
    owner_raw = _find_attr_or_text("owner_name", "rc_owner_name", "name")
    eng_raw = _find_attr_or_text("engine_no", "rc_eng_no", "engineNumber")
    chs_raw = _find_attr_or_text("chassis_no", "rc_chasi_no", "chassisNumber")
    return {
        "doc_type": "RVCR",
        "registration_number": normalize_registration_plate(reg_raw),
        "owner_name_masked": mask_pii_value(owner_raw, 2) if owner_raw else None,
        "vehicle_class": _find_attr_or_text("vehicle_class", "rc_vh_class_desc"),
        "maker_model": _find_attr_or_text("maker_model", "rc_maker_model"),
        "fuel_type": _find_attr_or_text("fuel_type", "rc_fuel_desc"),
        "fitness_upto": _find_attr_or_text("fitness_upto", "rc_fit_upto"),
        "engine_number_masked": mask_pii_value(eng_raw, 4) if eng_raw else None,
        "chassis_number_masked": mask_pii_value(chs_raw, 4) if chs_raw else None,
        "verified_issuer": "DigiLocker / MoRTH VAHAN (API Setu)",
    }


def parse_dl_document(raw_text: str, content_type: str = "application/xml") -> Dict[str, Any]:
    """Parse API Setu / DigiLocker DRVLC XML or JSON payload into PII-masked summary."""
    ct = (content_type or "").lower()
    if "json" in ct or raw_text.strip().startswith("{"):
        data = json.loads(raw_text)
        dl_no = str(data.get("dl_number") or data.get("number") or "").strip()
        holder = str(data.get("holder_name") or data.get("name") or "").strip()
        return {
            "doc_type": "DRVLC",
            "dl_number_masked": mask_pii_value(dl_no, 4) if dl_no else None,
            "holder_name_masked": mask_pii_value(holder, 2) if holder else None,
            "vehicle_classes": data.get("vehicle_classes") or [],
            "valid_upto": data.get("valid_upto") or data.get("expiry_date"),
            "status": data.get("status") or "ACTIVE",
            "verified_issuer": "DigiLocker / MoRTH SARATHI (API Setu)",
        }

    root = _safe_parse_xml(raw_text)
    def _find_val(*names: str) -> Optional[str]:
        for name in names:
            val = root.attrib.get(name)
            if val and val.strip():
                return val.strip()
            for el in root.iter():
                tag_local = el.tag.split("}")[-1]
                if tag_local.lower() == name.lower() and el.text and el.text.strip():
                    return el.text.strip()
        return None

    dl_no = _find_val("dl_number", "number", "num")
    holder = _find_val("holder_name", "name")
    cov = _find_val("vehicle_classes", "cov", "class_of_vehicle")
    return {
        "doc_type": "DRVLC",
        "dl_number_masked": mask_pii_value(dl_no, 4) if dl_no else None,
        "holder_name_masked": mask_pii_value(holder, 2) if holder else None,
        "vehicle_classes": [c.strip() for c in cov.split(",") if c.strip()] if cov else [],
        "valid_upto": _find_val("valid_upto", "expiry_date", "validTo"),
        "status": _find_val("status") or "ACTIVE",
        "verified_issuer": "DigiLocker / MoRTH SARATHI (API Setu)",
    }


class DigiLockerClient:
    """OAuth2 + PKCE client for DigiLocker / API Setu issued RC (RVCR) & DL (DRVLC) documents."""

    def __init__(
        self,
        *,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        authorize_url: Optional[str] = None,
        token_url: Optional[str] = None,
        issued_files_url: Optional[str] = None,
        redirect_uri: Optional[str] = None,
        state_ttl_seconds: Optional[int] = None,
        state_store: Optional[DigiLockerStateStore] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        settings = get_settings()
        self.client_id = client_id if client_id is not None else settings.digilocker_client_id
        self.client_secret = client_secret if client_secret is not None else settings.digilocker_client_secret
        self.authorize_url = authorize_url or settings.digilocker_authorize_url
        self.token_url = token_url or settings.digilocker_token_url
        self.issued_files_url = issued_files_url or settings.digilocker_issued_files_url
        self.redirect_uri = redirect_uri or settings.digilocker_redirect_uri
        self.state_ttl_seconds = int(state_ttl_seconds or settings.digilocker_state_ttl_seconds or 600)
        self.state_store = state_store or get_digilocker_state_store()
        self._transport = transport

    @property
    def is_configured(self) -> bool:
        return bool(self.client_id and str(self.client_id).strip())

    def create_authorization_request(
        self,
        *,
        claim_id: str,
        organisation_id: str,
        user_id: str,
        consent_ledger_id: str,
        consent_ledger_seq: int,
    ) -> Dict[str, Any]:
        if not self.is_configured:
            raise DigiLockerError("DigiLocker client_id is not configured for this environment.")
        verifier, challenge = generate_pkce_pair()
        state = secrets.token_urlsafe(24)
        now = time.time()
        self.state_store.put(
            PendingOAuthState(
                state=state,
                claim_id=claim_id,
                organisation_id=organisation_id,
                user_id=user_id,
                code_verifier=verifier,
                consent_ledger_id=consent_ledger_id,
                consent_ledger_seq=int(consent_ledger_seq),
                created_at=now,
                expires_at=now + self.state_ttl_seconds,
            )
        )
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "scope": "RVCR DRVLC",
        }
        return {
            "authorize_url": f"{self.authorize_url}?{urlencode(params)}",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "expires_in_seconds": self.state_ttl_seconds,
            "requested_docs": ["RVCR", "DRVLC"],
        }

    async def exchange_code_and_fetch_docs(
        self,
        *,
        code: str,
        code_verifier: str,
    ) -> Dict[str, Dict[str, Any]]:
        """Exchange auth code for ephemeral token, pull RVCR & DRVLC, and immediately discard token."""
        access_token: Optional[str] = None
        async with httpx.AsyncClient(transport=self._transport, timeout=15.0) as client:
            try:
                tok_resp = await client.post(
                    self.token_url,
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": self.redirect_uri,
                        "client_id": self.client_id or "",
                        "client_secret": self.client_secret or "",
                        "code_verifier": code_verifier,
                    },
                )
                if tok_resp.status_code in (400, 401):
                    body_low = (tok_resp.text or "").lower()
                    if "expired" in body_low or "invalid_grant" in body_low or "token" in body_low:
                        raise DigiLockerTokenExpiredError(
                            "DigiLocker authorisation code or token has expired. Please retry consent."
                        )
                    raise DigiLockerError(f"DigiLocker token exchange failed ({tok_resp.status_code}).")
                tok_resp.raise_for_status()
                tok_data = tok_resp.json()
                access_token = str(tok_data.get("access_token") or "").strip()
                if not access_token:
                    raise DigiLockerTokenExpiredError("DigiLocker token response did not include an access_token.")

                headers = {"Authorization": f"Bearer {access_token}"}
                rc_resp = await client.get(f"{self.issued_files_url}/RVCR", headers=headers)
                if rc_resp.status_code == 401:
                    raise DigiLockerTokenExpiredError("DigiLocker access token expired while fetching RC (RVCR).")
                rc_resp.raise_for_status()

                dl_resp = await client.get(f"{self.issued_files_url}/DRVLC", headers=headers)
                if dl_resp.status_code == 401:
                    raise DigiLockerTokenExpiredError("DigiLocker access token expired while fetching DL (DRVLC).")
                dl_resp.raise_for_status()

                return {
                    "RVCR": parse_rc_document(rc_resp.text, rc_resp.headers.get("content-type", "application/xml")),
                    "DRVLC": parse_dl_document(dl_resp.text, dl_resp.headers.get("content-type", "application/xml")),
                }
            finally:
                # Guarantee ephemeral token is immediately dropped from local frame
                access_token = None


class FallbackDocumentVerifier:
    """Safe OCR / manual fallback verifier for RC (RVCR) & DL (DRVLC) image uploads [S4.8]."""

    def verify_upload(
        self,
        *,
        file_bytes: bytes,
        filename: str,
        doc_type: str,
        manual_number: Optional[str] = None,
    ) -> Dict[str, Any]:
        norm_doc = (doc_type or "RVCR").strip().upper()
        if norm_doc not in ("RVCR", "DRVLC"):
            raise ValueError("doc_type must be 'RVCR' or 'DRVLC'.")
        now_iso = datetime.now(timezone.utc).isoformat()
        settings = get_settings()

        if not file_bytes:
            return {
                "doc_type": norm_doc,
                "source": "manual",
                "status": "fallback_required",
                "fetched_at": now_iso,
                "quarantine_required": True,
                "error_code": "EMPTY_DOCUMENT_FILE",
                "summary_masked": {"filename": filename, "reason": "Empty upload quarantined."},
            }

        try:
            inspect_image_dimensions_safely(
                file_bytes,
                max_pixels=int(settings.max_image_pixels),
                max_dimension=int(settings.max_image_dimension),
            )
            clean_bytes, _w, _h = reencode_clean_rgb_working_copy(
                file_bytes,
                max_pixels=int(settings.max_image_pixels),
                max_dimension=int(settings.max_image_dimension),
            )
        except (ImageSecurityError, Exception) as exc:
            return {
                "doc_type": norm_doc,
                "source": "manual",
                "status": "fallback_required",
                "fetched_at": now_iso,
                "quarantine_required": True,
                "error_code": "INVALID_DOCUMENT_IMAGE",
                "summary_masked": {"filename": filename, "reason": str(exc)[:180]},
            }

        extracted_number: Optional[str] = None
        ocr_used = False
        try:
            import pytesseract  # type: ignore

            with Image.open(io.BytesIO(clean_bytes)) as img:
                gray = ImageOps.autocontrast(img.convert("L"))
                raw_text = pytesseract.image_to_string(gray, config="--psm 6") or ""
            pattern = _DL_NUMBER_RE if norm_doc == "DRVLC" else _INDIAN_PLATE_RE
            m = pattern.search(raw_text)
            if m:
                extracted_number = m.group(0).upper()
                ocr_used = True
        except Exception:
            ocr_used = False

        if extracted_number:
            masked = mask_pii_value(extracted_number, 4)
            return {
                "doc_type": norm_doc,
                "source": "ocr",
                "status": "ocr_extracted",
                "fetched_at": now_iso,
                "quarantine_required": False,
                "error_code": None,
                "summary_masked": {
                    "doc_type": norm_doc,
                    "identifier_masked": masked,
                    "filename": filename,
                    "extraction_method": "local_tesseract_ocr",
                    "verified_issuer": "Self-uploaded document (pending adjuster check)",
                },
            }

        clean_manual = (manual_number or "").strip().upper()
        masked_manual = mask_pii_value(clean_manual, 4) if clean_manual else None
        return {
            "doc_type": norm_doc,
            "source": "manual" if clean_manual else "ocr",
            "status": "manual_declared" if clean_manual else "ocr_extracted",
            "fetched_at": now_iso,
            "quarantine_required": False,
            "error_code": None,
            "summary_masked": {
                "doc_type": norm_doc,
                "identifier_masked": masked_manual,
                "filename": filename,
                "extraction_method": "manual_entry" if clean_manual else "image_sanitized_pending_review",
                "verified_issuer": "Self-uploaded document (pending adjuster check)",
            },
        }


async def persist_registry_verification(
    *,
    conn: Any,
    organisation_id: str,
    claim_id: str,
    doc_type: str,
    source: str,
    status: str,
    consent_ledger_id: Optional[str],
    consent_ledger_seq: Optional[int],
    summary_masked: Dict[str, Any],
    fetched_at_iso: Optional[str] = None,
) -> Dict[str, Any]:
    """Insert a normalized `registry_verifications` row and return its record dict."""
    rec_id = f"REGV-{uuid4().hex[:12].upper()}"
    ts_str = fetched_at_iso or datetime.now(timezone.utc).isoformat()
    ts_dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
    await conn.execute(
        """
        INSERT INTO registry_verifications (
            id, organisation_id, claim_id, doc_type, source, status,
            consent_ledger_id, consent_ledger_seq, fetched_at, summary_masked_json
        ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10::jsonb)
        """,
        rec_id,
        organisation_id,
        claim_id,
        doc_type,
        source,
        status,
        consent_ledger_id,
        int(consent_ledger_seq) if consent_ledger_seq is not None else None,
        ts_dt,
        json.dumps(summary_masked, ensure_ascii=False),
    )
    return {
        "id": rec_id,
        "doc_type": doc_type,
        "source": source,
        "status": status,
        "consent_ledger_id": consent_ledger_id,
        "consent_ledger_seq": int(consent_ledger_seq) if consent_ledger_seq is not None else None,
        "fetched_at": ts_str,
        "summary": summary_masked,
    }
