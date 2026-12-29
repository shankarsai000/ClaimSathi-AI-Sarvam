"""Standards-Compliant Signed PDF/A-3B Claim Dossier Builder & Verifier [S3.2][G-08].

Features:
- Pure-Python in-memory archival PDF/A-3B generation (no external GTK/browser binaries):
  - ReportLab with cached embedded TrueType fonts (Bitstream Vera `Vera.ttf` / `VeraBd.ttf`)
  - pikepdf injecting PDF/A-3B XMP conformance packet, sRGB ICC `/OutputIntents`,
    and `/AF` (`AFRelationship /Data`) embedded `canonical_claim.json` matching stored JSON byte-for-byte
  - pyHanko applying PAdES detached CMS cryptographic signature (`/ETSI.CAdES.detached`) using
    a cached organisation PKI signing certificate/key (ECDSA P-256 default in dev/CI;
    configurable PEM cert + key via `Settings` for production)
- Built-in structural & cryptographic verification helper for automated testing & tamper detection.
"""

from __future__ import annotations

import asyncio
import atexit
from concurrent.futures import ProcessPoolExecutor
import hashlib
import io
import json
import threading
import weakref
import xml.sax.saxutils as xml_escape
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pikepdf
import reportlab
from asn1crypto import keys as asn1_keys
from asn1crypto import x509 as asn1_x509
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from PIL import ImageCms
from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
from pyhanko.pdf_utils.reader import PdfFileReader
from pyhanko.sign import signers
from pyhanko.sign.fields import SigSeedSubFilter
from pyhanko.sign.signers import PdfSignatureMetadata, SimpleSigner
from pyhanko.sign.validation import validate_pdf_signature
from pyhanko_certvalidator import ValidationContext
from pyhanko_certvalidator.registry import SimpleCertificateStore
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

from .config import get_settings
from .models import ProfessionalClaimDossier

PDF_STANDARD_LABEL = "PDF/A-3B"
EMBEDDED_CANONICAL_FILENAME = "canonical_claim.json"
SIGNATURE_FIELD_NAME = "ClaimSathiOrgSignature"

def get_dossier_model_versions() -> Dict[str, str]:
    """Build exact model_version + weights_sha256 provenance map from the active registry."""
    from .evidence.damage_detection.backends import get_active_vision_model_provenance

    prov = get_active_vision_model_provenance()
    out: Dict[str, str] = {
        "schema": "1.0.0",
        "nlp_intake": "deterministic-v2.1",
        "archive_standard": PDF_STANDARD_LABEL,
    }
    for key in ("vehicle_detector", "part_damage_detector", "spoof_classifier"):
        info = prov.get(key)
        if info:
            out[key] = f"{info['model_version']} (sha256:{info['weights_sha256']}, licence:{info['licence']})"
    return out


DEFAULT_MODEL_VERSIONS: Dict[str, str] = get_dossier_model_versions()

_ASSET_LOCK = threading.Lock()
_FONTS_REGISTERED = False
_FONT_REGULAR = "Vera"
_FONT_BOLD = "VeraBd"
_CACHED_SRGB_ICC_BYTES: Optional[bytes] = None

_SIGNER_LOCK = threading.Lock()
_CACHED_SIGNER: Optional["DossierPKISigner"] = None

_PDF_RENDER_SEMAPHORES: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()


def get_pdf_render_semaphore(max_concurrent: int = 2) -> asyncio.Semaphore:
    """Bounded per-event-loop semaphore preventing ReportLab/pikepdf GIL starvation under load."""
    loop = asyncio.get_running_loop()
    sem = _PDF_RENDER_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(max_concurrent)
        _PDF_RENDER_SEMAPHORES[loop] = sem
    return sem


def serialize_canonical_dossier_bytes(canonical_dict: Dict[str, Any]) -> bytes:
    """Deterministic UTF-8 byte representation shared across DB, HTTP download, and PDF/A-3 /AF."""
    return json.dumps(
        canonical_dict,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _sanitize_pdf_text(text: Any) -> str:
    if text is None:
        return ""
    raw = str(text).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    # Replace characters outside BMP/control range while keeping printable Latin/common symbols
    cleaned = "".join(ch if (ord(ch) >= 32 and ord(ch) <= 0xFFFF) else " " for ch in raw)
    return " ".join(cleaned.split()) if "\n" in str(text) else cleaned


def ensure_embedded_fonts_registered() -> Tuple[str, str]:
    """Register embeddable TrueType fonts once under a lock for thread-safe ReportLab rendering."""
    global _FONTS_REGISTERED
    if _FONTS_REGISTERED:
        return _FONT_REGULAR, _FONT_BOLD

    with _ASSET_LOCK:
        if _FONTS_REGISTERED:
            return _FONT_REGULAR, _FONT_BOLD

        rl_fonts = Path(reportlab.__file__).parent / "fonts"
        reg_path = rl_fonts / "Vera.ttf"
        bold_path = rl_fonts / "VeraBd.ttf"
        if not reg_path.exists() or not bold_path.exists():
            # Fallback to matplotlib DejaVuSans if bundled Vera is absent
            import matplotlib

            mpl_fonts = Path(matplotlib.__file__).parent / "mpl-data" / "fonts" / "ttf"
            reg_path = mpl_fonts / "DejaVuSans.ttf"
            bold_path = mpl_fonts / "DejaVuSans-Bold.ttf"

        if not reg_path.exists() or not bold_path.exists():
            raise RuntimeError("No embeddable TrueType fonts found for PDF/A-3B generation.")

        registered = pdfmetrics.getRegisteredFontNames()
        if _FONT_REGULAR not in registered:
            pdfmetrics.registerFont(TTFont(_FONT_REGULAR, str(reg_path)))
        if _FONT_BOLD not in registered:
            pdfmetrics.registerFont(TTFont(_FONT_BOLD, str(bold_path)))
        _FONTS_REGISTERED = True
    return _FONT_REGULAR, _FONT_BOLD


def get_srgb_icc_profile_bytes() -> bytes:
    """Return cached sRGB IEC61966-2.1 ICC profile bytes generated via Pillow ImageCms."""
    global _CACHED_SRGB_ICC_BYTES
    if _CACHED_SRGB_ICC_BYTES is not None:
        return _CACHED_SRGB_ICC_BYTES

    with _ASSET_LOCK:
        if _CACHED_SRGB_ICC_BYTES is None:
            profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))
            raw = profile.tobytes()
            if not raw or len(raw) < 128:
                raise RuntimeError("Failed to generate valid sRGB ICC output intent profile.")
            _CACHED_SRGB_ICC_BYTES = raw
    return _CACHED_SRGB_ICC_BYTES


def _wrap_text_pt(text: str, font_name: str, font_size: float, max_width_pt: float) -> List[str]:
    clean = _sanitize_pdf_text(text)
    if not clean:
        return [""]
    words = clean.split(" ")
    lines: List[str] = []
    cur = ""
    for word in words:
        candidate = word if not cur else f"{cur} {word}"
        if pdfmetrics.stringWidth(candidate, font_name, font_size) <= max_width_pt:
            cur = candidate
        else:
            if cur:
                lines.append(cur)
            # Hard-break very long tokens (e.g. 64-char SHA-256 hashes or URLs)
            if pdfmetrics.stringWidth(word, font_name, font_size) <= max_width_pt:
                cur = word
            else:
                chunk = ""
                for ch in word:
                    cand_ch = chunk + ch
                    if pdfmetrics.stringWidth(cand_ch, font_name, font_size) <= max_width_pt:
                        chunk = cand_ch
                    else:
                        if chunk:
                            lines.append(chunk)
                        chunk = ch
                cur = chunk
    if cur:
        lines.append(cur)
    return lines or [""]


_PDF_WORKER_POOL_LOCK = threading.Lock()
_PDF_WORKER_POOL: Optional[ProcessPoolExecutor] = None
_PDF_WORKER_POOL_DISABLED = False
_WORKER_SIGNERS: Dict[str, "DossierPKISigner"] = {}
_WORKER_LOOP: Optional[asyncio.AbstractEventLoop] = None


def get_pdf_worker_pool() -> Optional[ProcessPoolExecutor]:
    """Return lazy-initialized 2-worker ProcessPoolExecutor isolating CPU-bound PDF/PAdES work."""
    global _PDF_WORKER_POOL, _PDF_WORKER_POOL_DISABLED
    if _PDF_WORKER_POOL_DISABLED:
        return None
    if _PDF_WORKER_POOL is not None:
        return _PDF_WORKER_POOL
    with _PDF_WORKER_POOL_LOCK:
        if _PDF_WORKER_POOL_DISABLED:
            return None
        if _PDF_WORKER_POOL is None:
            try:
                _PDF_WORKER_POOL = ProcessPoolExecutor(max_workers=2)
                atexit.register(shutdown_pdf_worker_pool)
            except Exception:
                _PDF_WORKER_POOL_DISABLED = True
                return None
    return _PDF_WORKER_POOL


def shutdown_pdf_worker_pool() -> None:
    """Cleanly terminate the PDF worker pool at process exit."""
    global _PDF_WORKER_POOL
    with _PDF_WORKER_POOL_LOCK:
        pool = _PDF_WORKER_POOL
        _PDF_WORKER_POOL = None
    if pool is not None:
        try:
            pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass


def _worker_build_signed_dossier_pdfa3(
    dossier_dict: Dict[str, Any],
    canonical_bytes: bytes,
    report_id: str,
    version: str,
    ledger_head: Optional[Dict[str, Any]],
    model_versions: Dict[str, str],
    cert_pem_bytes: bytes,
    key_pem_bytes: bytes,
    org_name: str,
) -> Dict[str, Any]:
    """Picklable worker entry point executed inside the isolated PDF ProcessPoolExecutor."""
    global _WORKER_LOOP
    cert_fp = hashlib.sha256(cert_pem_bytes).hexdigest()
    signer = _WORKER_SIGNERS.get(cert_fp)
    if signer is None:
        signer = _build_pki_signer_from_pem(
            cert_pem_bytes,
            key_pem_bytes,
            passphrase=None,
            org_name=org_name,
        )
        _WORKER_SIGNERS[cert_fp] = signer

    dossier = ProfessionalClaimDossier(**dossier_dict)
    canonical_sha256 = hashlib.sha256(canonical_bytes).hexdigest()
    head_seq = int(ledger_head["head_seq"]) if ledger_head and ledger_head.get("head_seq") is not None else None
    head_hash = str(ledger_head["head_hash"]).strip() if ledger_head and ledger_head.get("head_hash") else None
    kms_anchor_id = str(ledger_head["head_id"]).strip() if ledger_head and ledger_head.get("head_id") else None
    worm_s3_key = str(ledger_head["worm_s3_key"]).strip() if ledger_head and ledger_head.get("worm_s3_key") else None
    verification_url = build_verification_url(report_id, head_hash)

    raw_pdf = render_dossier_pdfa3_unsigned(
        dossier,
        report_id=report_id,
        version=version,
        ledger_head_seq=head_seq,
        ledger_head_hash=head_hash,
        kms_anchor_id=kms_anchor_id,
        worm_s3_key=worm_s3_key,
        verification_url=verification_url,
        canonical_sha256=canonical_sha256,
        model_versions=model_versions,
    )
    pdfa_bytes = package_pdfa3b_with_embedded_json(
        raw_pdf,
        canonical_bytes,
        title=f"ClaimSathi AI Claim Dossier {dossier.claim_id} ({report_id})",
        creator=signer.org_name,
    )
    if _WORKER_LOOP is None or _WORKER_LOOP.is_closed():
        _WORKER_LOOP = asyncio.new_event_loop()
    signed_bytes = _WORKER_LOOP.run_until_complete(
        sign_pdfa3b_pades_async(pdfa_bytes, report_id=report_id, pki_signer=signer)
    )
    return {
        "pdf_bytes": signed_bytes,
        "pdf_sha256": hashlib.sha256(signed_bytes).hexdigest(),
        "canonical_sha256": canonical_sha256,
        "signature_algorithm": signer.algorithm,
        "signing_cert_fingerprint_sha256": signer.cert_fingerprint_sha256,
        "verification_url": verification_url,
        "model_versions": model_versions,
    }


@dataclass(frozen=True)
class DossierPKISigner:
    simple_signer: SimpleSigner
    asn1_cert: asn1_x509.Certificate
    cert_pem_bytes: bytes
    key_pem_bytes: bytes
    cert_der_bytes: bytes
    cert_fingerprint_sha256: str
    algorithm: str
    org_name: str


def _generate_dev_ecdsa_cert_and_key(org_name: str) -> Tuple[bytes, bytes]:
    """Generate an in-memory ECDSA P-256 self-signed org certificate for dev/CI signing."""
    private_key = ec.generate_private_key(ec.SECP256R1())
    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.COUNTRY_NAME, "IN"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, org_name),
            x509.NameAttribute(NameOID.COMMON_NAME, "ClaimSathi AI Evidence Authority"),
        ]
    )
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(hours=1))
        .not_valid_after(now + timedelta(days=365 * 5))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=True,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(private_key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(private_key.public_key()), critical=False)
        .sign(private_key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return cert_pem, key_pem


def _build_pki_signer_from_pem(
    cert_pem: bytes,
    key_pem: bytes,
    *,
    passphrase: Optional[bytes],
    org_name: str,
) -> DossierPKISigner:
    cert_obj = x509.load_pem_x509_certificate(cert_pem)
    key_obj = serialization.load_pem_private_key(key_pem, password=passphrase)

    cert_der = cert_obj.public_bytes(serialization.Encoding.DER)
    key_der = key_obj.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    unencrypted_key_pem = key_obj.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )

    asn1_cert = asn1_x509.Certificate.load(cert_der)
    asn1_key = asn1_keys.PrivateKeyInfo.load(key_der)

    cert_store = SimpleCertificateStore()
    cert_store.register(asn1_cert)

    simple_signer = SimpleSigner(
        signing_cert=asn1_cert,
        signing_key=asn1_key,
        cert_registry=cert_store,
    )
    fp_hex = hashlib.sha256(cert_der).hexdigest()
    algo_label = "ECDSA-P256-SHA256" if isinstance(key_obj, ec.EllipticCurvePrivateKey) else f"{type(key_obj).__name__}-SHA256"
    return DossierPKISigner(
        simple_signer=simple_signer,
        asn1_cert=asn1_cert,
        cert_pem_bytes=cert_pem,
        key_pem_bytes=unencrypted_key_pem,
        cert_der_bytes=cert_der,
        cert_fingerprint_sha256=fp_hex,
        algorithm=algo_label,
        org_name=org_name,
    )


def get_dossier_pki_signer() -> DossierPKISigner:
    """Return cached singleton organisation PKI signer for fast PAdES PDF signing."""
    global _CACHED_SIGNER
    if _CACHED_SIGNER is not None:
        return _CACHED_SIGNER

    with _SIGNER_LOCK:
        if _CACHED_SIGNER is not None:
            return _CACHED_SIGNER

        settings = get_settings()
        org_name = (settings.dossier_signing_org_name or "ClaimSathi AI Trust Services").strip()
        cert_pem_raw = (settings.dossier_signing_cert_pem or "").strip()
        key_pem_raw = (settings.dossier_signing_key_pem or "").strip()

        if cert_pem_raw and key_pem_raw:
            pass_bytes = (
                settings.dossier_signing_key_passphrase.encode("utf-8")
                if settings.dossier_signing_key_passphrase
                else None
            )
            cert_pem = cert_pem_raw.replace("\\n", "\n").encode("utf-8")
            key_pem = key_pem_raw.replace("\\n", "\n").encode("utf-8")
        else:
            cert_pem, key_pem = _generate_dev_ecdsa_cert_and_key(org_name)
            pass_bytes = None

        _CACHED_SIGNER = _build_pki_signer_from_pem(
            cert_pem,
            key_pem,
            passphrase=pass_bytes,
            org_name=org_name,
        )
    return _CACHED_SIGNER


def reset_dossier_pki_signer_cache() -> None:
    """Clear the cached PKI signer (used by tests rotating configuration)."""
    global _CACHED_SIGNER
    with _SIGNER_LOCK:
        _CACHED_SIGNER = None


def build_verification_url(report_id: str, ledger_head_hash: Optional[str]) -> str:
    settings = get_settings()
    base = (settings.dossier_verification_base_url or "").strip().rstrip("/")
    path = f"/verify/{report_id}?head={ledger_head_hash}" if ledger_head_hash else f"/verify/{report_id}"
    return f"{base}{path}" if base else path


def render_dossier_pdfa3_unsigned(
    dossier: ProfessionalClaimDossier,
    *,
    report_id: Optional[str] = None,
    version: Optional[str] = None,
    ledger_head_seq: Optional[int] = None,
    ledger_head_hash: Optional[str] = None,
    kms_anchor_id: Optional[str] = None,
    worm_s3_key: Optional[str] = None,
    verification_url: Optional[str] = None,
    canonical_sha256: Optional[str] = None,
    model_versions: Optional[Dict[str, str]] = None,
) -> bytes:
    """Render all 9 sections of the dossier to A4 PDF bytes using ONLY embedded TrueType fonts."""
    font_reg, font_bold = ensure_embedded_fonts_registered()
    eff_report_id = report_id or dossier.report_id
    eff_version = version or dossier.report_version
    eff_models = model_versions or get_dossier_model_versions()
    eff_verify_url = verification_url or build_verification_url(eff_report_id, ledger_head_hash)

    page_w, page_h = A4
    margin_x = 40.0
    margin_top = 42.0
    margin_bottom = 44.0
    content_w = page_w - 2 * margin_x

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4, pageCompression=1, initialFontName=font_reg, initialFontSize=8.0)
    c.setTitle(f"ClaimSathi AI Claim Dossier {dossier.claim_id} ({eff_report_id})")
    c.setAuthor("ClaimSathi AI Trust Services")
    c.setCreator("ClaimSathi AI Dossier Engine (PDF/A-3B)")

    y = page_h - margin_top
    page_num = 1

    def _draw_footer(pnum: int) -> None:
        c.setFont(font_reg, 7.0)
        c.setFillColor(HexColor("#475569"))
        c.drawString(margin_x, 22.0, f"ClaimSathi AI | {dossier.claim_id} | {eff_report_id} v{eff_version} | {PDF_STANDARD_LABEL}")
        c.drawRightString(page_w - margin_x, 22.0, f"Page {pnum}")
        c.setFillColor(HexColor("#0F172A"))

    def _new_page() -> None:
        nonlocal y, page_num
        _draw_footer(page_num)
        c.showPage()
        page_num += 1
        y = page_h - margin_top

    def _ensure_space(needed_pt: float) -> None:
        if y - needed_pt < margin_bottom:
            _new_page()

    def _write_lines(text: str, font_name: str, font_size: float, leading: float, color_hex: str = "#0F172A", indent: float = 0.0) -> None:
        nonlocal y
        c.setFillColor(HexColor(color_hex))
        c.setFont(font_name, font_size)
        for line in _wrap_text_pt(text, font_name, font_size, content_w - indent):
            _ensure_space(leading)
            c.setFont(font_name, font_size)
            c.setFillColor(HexColor(color_hex))
            c.drawString(margin_x + indent, y, line)
            y -= leading

    def _section_heading(title: str) -> None:
        nonlocal y
        _ensure_space(26.0)
        y -= 6.0
        c.setFillColor(HexColor("#EFF6FF"))
        c.rect(margin_x, y - 4.0, content_w, 16.0, fill=1, stroke=0)
        c.setFillColor(HexColor("#1E3A8A"))
        c.setFont(font_bold, 9.5)
        c.drawString(margin_x + 6.0, y, _sanitize_pdf_text(title))
        y -= 17.0

    # Top Title Banner
    c.setFillColor(HexColor("#0F172A"))
    c.rect(margin_x, y - 34.0, content_w, 42.0, fill=1, stroke=0)
    c.setFillColor(HexColor("#FFFFFF"))
    c.setFont(font_bold, 12.5)
    c.drawString(margin_x + 10.0, y - 10.0, "CLAIMSATHI AI - PROFESSIONAL INSURANCE CLAIM DOSSIER")
    c.setFont(font_reg, 7.6)
    c.setFillColor(HexColor("#CBD5E1"))
    c.drawString(
        margin_x + 10.0,
        y - 24.0,
        _sanitize_pdf_text(
            f"Claim ID: {dossier.claim_id}  |  Report ID: {eff_report_id} (v{eff_version})  |  Category: {dossier.insurance_category}  |  Status: {dossier.status_badge}"
        ),
    )
    y -= 48.0

    # Cryptographic Provenance & Ledger Anchor Box (S3.2)
    models_str = " | ".join(f"{k}={v}" for k, v in eff_models.items())
    anchor_lines = [
        f"Dossier Report ID: {eff_report_id} (Version {eff_version})  |  Archival Standard: {PDF_STANDARD_LABEL}",
        f"Ledger Head Seq: {ledger_head_seq if ledger_head_seq is not None else 'GENESIS'}  |  Head Hash: {ledger_head_hash or 'PENDING_ANCHOR'}",
        f"KMS Anchor ID: {kms_anchor_id or 'PENDING_ANCHOR'}" + (f"  |  WORM S3 Key: {worm_s3_key}" if worm_s3_key else ""),
        f"Verification URL: {eff_verify_url}",
        f"Embedded JSON (/AF /Data): {EMBEDDED_CANONICAL_FILENAME}" + (f"  |  SHA-256: {canonical_sha256}" if canonical_sha256 else ""),
        f"Model Versions: {models_str}",
    ]
    wrapped_anchor: List[str] = []
    for aline in anchor_lines:
        wrapped_anchor.extend(_wrap_text_pt(aline, font_reg, 6.8, content_w - 16.0))
    box_h = 20.0 + len(wrapped_anchor) * 9.2
    _ensure_space(box_h + 6.0)
    c.setFillColor(HexColor("#F8FAFC"))
    c.setStrokeColor(HexColor("#2563EB"))
    c.setLineWidth(0.9)
    c.rect(margin_x, y - box_h + 8.0, content_w, box_h, fill=1, stroke=1)
    c.setFillColor(HexColor("#1D4ED8"))
    c.setFont(font_bold, 7.8)
    c.drawString(margin_x + 8.0, y - 3.0, "CRYPTOGRAPHIC PROVENANCE, LEDGER ANCHOR & MODEL VERSIONS")
    ay = y - 14.0
    c.setFillColor(HexColor("#0F172A"))
    c.setFont(font_reg, 6.8)
    for wline in wrapped_anchor:
        c.drawString(margin_x + 8.0, ay, wline)
        ay -= 9.2
    y -= box_h + 4.0

    # SECTION 01
    s1 = dossier.section_01_customer
    _section_heading("SECTION 01 - Customer Information")
    _write_lines(f"Customer Name: {s1.claimant_name or s1.name}   |   Unique Customer ID: {s1.customer_id}", font_reg, 8.0, 11.2)
    _write_lines(f"Contact: {s1.claimant_email or s1.email} / {s1.registered_mobile_masked or s1.phone}   |   Declared Insurer: {s1.declared_insurer}", font_reg, 8.0, 11.2)
    if s1.residential_address or s1.pincode:
        _write_lines(f"Address: {s1.residential_address or 'N/A'}   |   Pincode: {s1.pincode or 'N/A'}", font_reg, 8.0, 11.2)
    if s1.other_insurance_exists is not None:
        other_txt = f"Yes ({s1.other_insurance_details or 'Declared'})" if s1.other_insurance_exists else "No"
        _write_lines(f"Other Active Motor Insurance: {other_txt}", font_reg, 8.0, 11.2)

    # SECTION 02
    s2 = dossier.section_02_policy
    _section_heading("SECTION 02 - Policy Information")
    _write_lines(f"Policy Number: {s2.policy_number}   |   Insurer: {s2.insurer_name}", font_reg, 8.0, 11.2)
    _write_lines(f"Policy Type: {s2.policy_type}   |   Reg No: {s2.claimed_registration or 'As on Policy'}   |   Status: {s2.verification_status}", font_reg, 8.0, 11.2)
    if s2.vehicle_make_model or s2.vehicle_usage_type:
        _write_lines(f"Make/Model: {s2.vehicle_make_model or 'N/A'}   |   Usage: {s2.vehicle_usage_type or 'N/A'}", font_reg, 8.0, 11.2)
    ipm = s2.insurer_policy_master or {}
    _write_lines(
        f"Insurer Policy Master ({ipm.get('verification_status', 'pending_verification')}): Ref={ipm.get('claim_reference_number') or 'Pending'} | IDV={ipm.get('idv_inr') or 'Pending'} | NCB={ipm.get('ncb_percent') if ipm.get('ncb_percent') is not None else 'Pending'}%",
        font_reg, 7.2, 10.2, "#475569",
    )

    # SECTION 03
    s3 = dossier.section_03_incident
    _section_heading("SECTION 03 - Incident Information")
    _write_lines(f"Date & Time: {s3.incident_date_time} ({s3.incident_time or 'Time not specified'})   |   Location: {s3.incident_location}", font_reg, 8.0, 11.2)
    _write_lines(f"Vehicle Details: {s3.vehicle_details}   |   Loss Type: {s3.loss_type or 'own_damage_accident'}   |   People Involved: {s3.people_involved}", font_reg, 8.0, 11.2)
    if s3.pillion_rider_present is not None:
        _write_lines(f"2W Pillion Rider Present: {'Yes' if s3.pillion_rider_present else 'No'}", font_reg, 8.0, 11.2)
    if s3.occupants_count is not None:
        _write_lines(f"4W Occupants Count: {s3.occupants_count}", font_reg, 8.0, 11.2)
    if s3.driver_details:
        drv = s3.driver_details
        if drv.get("skipped_reason"):
            _write_lines(f"Driver Details: Skipped ({drv['skipped_reason']})", font_reg, 8.0, 11.2)
        elif drv.get("driver_name") or drv.get("driver_license_number_masked"):
            _write_lines(
                f"Driver: {drv.get('driver_name') or 'N/A'} ({drv.get('driver_relationship') or 'N/A'}) | DL: {drv.get('driver_license_number_masked') or 'N/A'} | Class: {drv.get('driver_license_class') or 'N/A'}",
                font_reg, 8.0, 11.2,
            )
    _write_lines(f"Reported Damage / Injuries: {s3.injuries_or_damage}", font_reg, 8.0, 11.2)
    if s3.conditional_disclosures:
        cd = s3.conditional_disclosures
        if cd.get("fir_details"):
            fir = cd["fir_details"]
            _write_lines(f"Police FIR: {fir.get('fir_or_gd_number') or 'N/A'} | PS: {fir.get('police_station_name') or 'N/A'}", font_reg, 8.0, 11.2)
        if cd.get("theft_details"):
            th = cd["theft_details"]
            _write_lines(f"Theft Details: Non-Traceable={th.get('non_traceable_report_status') or 'pending'} | Keys Available={th.get('all_original_keys_available')}", font_reg, 8.0, 11.2)

    # SECTION 04
    s4 = dossier.section_04_statement
    _section_heading("SECTION 04 - Detailed Incident Statement (Dual-Language Record)")
    _write_lines(
        f"(a) Primary Evidentiary Record (Native Verbatim, lang={s4.native_language}): "
        f"{s4.native_transcript or s4.chronological_account}",
        font_reg,
        8.0,
        11.2,
    )
    _write_lines(
        f"    Audio Ref: {s4.original_audio_s3_key or 'text-only'} | "
        f"Audio SHA-256: {(s4.original_audio_sha256 or 'N/A')[:24]} | "
        f"Ledger Seq: {s4.statement_ledger_seq if s4.statement_ledger_seq is not None else 'pending'} | "
        f"Confirmed Seq: {s4.statement_confirmed_ledger_seq if s4.statement_confirmed_ledger_seq is not None else 'pending'}",
        font_reg,
        7.5,
        10.5,
    )
    _write_lines(
        f"(b) Insurer Working Translation [{s4.translation_type} | provider={s4.mt_provider or 'local'} | "
        f"model={s4.mt_model or 'v1'} | prompt={s4.mt_prompt_version or 'intake-v1.0'}]: "
        f"{s4.working_translation_english or s4.chronological_account}",
        font_reg,
        8.0,
        11.2,
    )

    # SECTION 05
    s5 = dossier.section_05_evidence_inventory
    _section_heading("SECTION 05 - Evidence Inventory & Screening Outcome")
    if not s5.items:
        _write_lines("No media evidence uploaded for this claim.", font_reg, 8.0, 11.2)
    else:
        for item in s5.items:
            review_tag = " [HUMAN REVIEW]" if item.requires_human_review else ""
            _write_lines(
                f"* {item.item_label} ({item.evidence_id}) [{item.capture_method}]: {item.screening_outcome}{review_tag}",
                font_reg, 7.8, 10.8,
            )
    _write_lines(f"Note: {s5.disclaimer}", font_reg, 7.1, 10.0, "#475569")

    # SECTION 06
    s6 = dossier.section_06_validation_review
    _section_heading("SECTION 06 - Validation & Review")
    _write_lines(f"Missing Information: {', '.join(s6.missing_information) if s6.missing_information else 'None (All required fields captured)'}", font_reg, 8.0, 11.2)
    _write_lines(f"Inconsistencies: {', '.join(s6.inconsistent_answers) if s6.inconsistent_answers else 'None detected'}", font_reg, 8.0, 11.2)
    if s6.evidence_warnings:
        for warn in s6.evidence_warnings:
            _write_lines(f"Warning: {warn}", font_reg, 7.8, 10.8, "#92400E")
    else:
        _write_lines("Evidence Warnings: None", font_reg, 8.0, 11.2)
    if s6.driver_license_mismatch_warning:
        _write_lines(f"DL Warning: {s6.driver_license_mismatch_warning}", font_reg, 7.8, 10.8, "#92400E")
    reg_chk = s6.external_registry_checks or {}
    _write_lines(
        f"Registry Hooks: VAHAN={reg_chk.get('vahan_status', 'pending_integration')} | SARATHI={reg_chk.get('sarathi_dl_status', 'pending_integration')} | IIB={reg_chk.get('iib_cross_claim_status', 'pending_integration')} | eDAR={reg_chk.get('edar_sync_status', 'pending_integration')}",
        font_reg, 7.2, 10.2, "#475569",
    )
    surv = s6.surveyor_assessment or {}
    _write_lines(
        f"Surveyor Assessment: {surv.get('surveyor_name') or 'Pending assignment'} | Freshness={surv.get('damage_freshness_classification', 'pending')} | Net Assessed INR={surv.get('net_assessed_payable_inr') if surv.get('net_assessed_payable_inr') is not None else 'Pending'}",
        font_reg, 7.2, 10.2, "#475569",
    )

    # SECTION 07
    s7 = dossier.section_07_supporting_documents
    _section_heading("SECTION 07 - Supporting Documents & Cryptographic Fingerprints")
    if not s7.documents:
        _write_lines("No supporting file attachments recorded.", font_reg, 8.0, 11.2)
    else:
        for doc in s7.documents:
            _write_lines(
                f"* {doc.evidence_id} | {doc.filename} ({doc.file_size_bytes} bytes) | Session: {doc.capture_session_id or 'Standard Upload'}",
                font_reg, 7.8, 10.8,
            )
            _write_lines(
                f"SHA-256: {doc.sha256_hash} | pHash: {doc.perceptual_hash or 'N/A'}",
                font_reg, 6.8, 9.5, "#475569", indent=10.0,
            )
    if s7.motor_checklist_items:
        _write_lines(f"Motor Checklist Required: {', '.join(s7.motor_checklist_items)}", font_reg, 7.8, 10.8)

    # SECTION 08
    s8 = dossier.section_08_preparation_summary
    _section_heading("SECTION 08 - Claim Preparation Summary")
    _write_lines(s8.incident_summary, font_reg, 8.0, 11.2)
    _write_lines(f"Evidence Summary: {s8.available_evidence_summary}", font_reg, 8.0, 11.2)
    if s8.claim_settlement_mode or s8.inspection_location:
        _write_lines(f"Settlement Mode: {s8.claim_settlement_mode or 'cashless'}   |   Inspection Location: {s8.inspection_location or 'N/A'}", font_reg, 8.0, 11.2)
    if s8.workshop_details and s8.workshop_details.get("workshop_name"):
        ws = s8.workshop_details
        _write_lines(f"Workshop: {ws.get('workshop_name')} ({ws.get('workshop_contact') or 'N/A'})", font_reg, 8.0, 11.2)
    if s8.reimbursement_bank_summary and s8.reimbursement_bank_summary.get("bank_account_number_masked"):
        rb = s8.reimbursement_bank_summary
        _write_lines(f"Reimbursement Bank (Masked): {rb.get('bank_account_holder_name') or 'N/A'} | Acct: {rb.get('bank_account_number_masked')} | IFSC: {rb.get('bank_ifsc_code') or 'N/A'}", font_reg, 8.0, 11.2)
    _write_lines(f"Next Steps: {'; '.join(s8.recommended_next_steps)}", font_reg, 8.0, 11.2)

    # SECTION 09
    s9 = dossier.section_09_declaration
    _section_heading("SECTION 09 - Declaration & Confirmation")
    _write_lines(f"Confirmed By: {s9.insured_digital_signature or s9.confirmed_by_name} ({s9.confirmed_by_id})   |   Confirmed: {s9.customer_confirmed}", font_reg, 8.0, 11.2)
    _write_lines(f"DPDP Consent Granted: {s9.dpdp_consent_granted if s9.dpdp_consent_granted is not None else True}   |   Timestamp: {s9.dpdp_consent_timestamp or s9.report_generation_timestamp}", font_reg, 8.0, 11.2)
    _write_lines(f"Generated At: {s9.report_generation_timestamp}   |   Report ID: {eff_report_id} (v{eff_version})", font_reg, 8.0, 11.2)
    _write_lines(s9.regulatory_disclaimer, font_reg, 7.1, 10.0, "#475569")

    _draw_footer(page_num)
    c.save()
    return buf.getvalue()


def _build_pdfa3b_xmp_packet(*, title: str, creator: str, now_iso: str) -> bytes:
    esc_title = xml_escape.escape(title)
    esc_creator = xml_escape.escape(creator)
    esc_date = xml_escape.escape(now_iso)
    packet = f"""<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
  <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
    <rdf:Description rdf:about=""
      xmlns:pdfaid="http://www.aiim.org/pdfa/ns/id/"
      xmlns:dc="http://purl.org/dc/elements/1.1/"
      xmlns:xmp="http://ns.adobe.com/xap/1.0/"
      xmlns:pdf="http://ns.adobe.com/pdf/1.3/">
      <pdfaid:part>3</pdfaid:part>
      <pdfaid:conformance>B</pdfaid:conformance>
      <dc:format>application/pdf</dc:format>
      <dc:title>
        <rdf:Alt>
          <rdf:li xml:lang="x-default">{esc_title}</rdf:li>
        </rdf:Alt>
      </dc:title>
      <dc:creator>
        <rdf:Seq>
          <rdf:li>{esc_creator}</rdf:li>
        </rdf:Seq>
      </dc:creator>
      <xmp:CreatorTool>ClaimSathi AI Dossier Engine</xmp:CreatorTool>
      <xmp:CreateDate>{esc_date}</xmp:CreateDate>
      <xmp:ModifyDate>{esc_date}</xmp:ModifyDate>
      <pdf:Producer>ClaimSathi AI PDF/A-3B Packager (ReportLab + pikepdf + pyHanko)</pdf:Producer>
    </rdf:Description>
  </rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>"""
    return packet.encode("utf-8")


def package_pdfa3b_with_embedded_json(
    raw_pdf_bytes: bytes,
    canonical_bytes: bytes,
    *,
    title: str,
    creator: str = "ClaimSathi AI Trust Services",
    attachment_filename: str = EMBEDDED_CANONICAL_FILENAME,
) -> bytes:
    """Inject PDF/A-3B XMP metadata, sRGB ICC `/OutputIntents`, and `/AF` JSON attachment."""
    now = datetime.now(timezone.utc)
    xmp_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    pdf_date = now.strftime("D:%Y%m%d%H%M%SZ")
    srgb_icc = get_srgb_icc_profile_bytes()

    with pikepdf.open(io.BytesIO(raw_pdf_bytes)) as pdf:
        # 1. sRGB ICC OutputIntent for PDF/A-3B device-independent colour
        icc_stream = pikepdf.Stream(pdf, srgb_icc)
        icc_stream["/N"] = 3
        output_intent = pikepdf.Dictionary(
            Type=pikepdf.Name("/OutputIntent"),
            S=pikepdf.Name("/GTS_PDFA1"),
            OutputConditionIdentifier="sRGB IEC61966-2.1",
            RegistryName="http://www.color.org",
            Info="sRGB IEC61966-2.1",
            DestOutputProfile=pdf.make_indirect(icc_stream),
        )
        pdf.Root["/OutputIntents"] = pikepdf.Array([pdf.make_indirect(output_intent)])

        # 2. PDF/A-3 Associated File (/AF /Data) embedding canonical_claim.json byte-for-byte
        ef_stream = pikepdf.Stream(pdf, canonical_bytes)
        ef_stream["/Type"] = pikepdf.Name("/EmbeddedFile")
        ef_stream["/Subtype"] = pikepdf.Name("/application#2Fjson")
        ef_stream["/Params"] = pikepdf.Dictionary(
            Size=len(canonical_bytes),
            ModDate=pdf_date,
        )
        ef_ref = pdf.make_indirect(ef_stream)

        filespec = pikepdf.Dictionary(
            Type=pikepdf.Name("/Filespec"),
            F=attachment_filename,
            UF=attachment_filename,
            Desc="ClaimSathi Canonical Claim Dossier JSON (v1.0.0)",
            AFRelationship=pikepdf.Name("/Data"),
            EF=pikepdf.Dictionary(F=ef_ref, UF=ef_ref),
        )
        filespec_ref = pdf.make_indirect(filespec)
        pdf.Root["/AF"] = pikepdf.Array([filespec_ref])
        pdf.Root["/Names"] = pikepdf.Dictionary(
            EmbeddedFiles=pikepdf.Dictionary(
                Names=pikepdf.Array([attachment_filename, filespec_ref])
            )
        )

        # 3. PDF/A-3B XMP Metadata packet & synchronized /Info dictionary
        xmp_bytes = _build_pdfa3b_xmp_packet(title=title, creator=creator, now_iso=xmp_iso)
        meta_stream = pikepdf.Stream(pdf, xmp_bytes)
        meta_stream["/Type"] = pikepdf.Name("/Metadata")
        meta_stream["/Subtype"] = pikepdf.Name("/XML")
        pdf.Root["/Metadata"] = pdf.make_indirect(meta_stream)

        pdf.docinfo["/Title"] = title
        pdf.docinfo["/Author"] = creator
        pdf.docinfo["/Creator"] = "ClaimSathi AI Dossier Engine"
        pdf.docinfo["/Producer"] = "ClaimSathi AI PDF/A-3B Packager (ReportLab + pikepdf + pyHanko)"
        pdf.docinfo["/CreationDate"] = pdf_date
        pdf.docinfo["/ModDate"] = pdf_date

        out_buf = io.BytesIO()
        pdf.save(
            out_buf,
            min_version="1.7",
            object_stream_mode=pikepdf.ObjectStreamMode.disable,
        )
        return out_buf.getvalue()


def sign_pdfa3b_pades(
    pdfa_bytes: bytes,
    *,
    report_id: str,
    pki_signer: Optional[DossierPKISigner] = None,
) -> bytes:
    """Apply an incremental PAdES detached CMS signature (`/ETSI.CAdES.detached`) using pyHanko."""
    signer = pki_signer or get_dossier_pki_signer()
    meta = PdfSignatureMetadata(
        field_name=SIGNATURE_FIELD_NAME,
        md_algorithm="sha256",
        subfilter=SigSeedSubFilter.PADES,
        reason=f"ClaimSathi AI Signed Archival Dossier ({report_id})",
        location="India",
        name=signer.org_name,
        use_pades_lta=False,
        embed_validation_info=False,
    )
    in_buf = io.BytesIO(pdfa_bytes)
    writer = IncrementalPdfFileWriter(in_buf, strict=False)
    out_buf = io.BytesIO()
    signers.sign_pdf(
        writer,
        signature_meta=meta,
        signer=signer.simple_signer,
        output=out_buf,
    )
    return out_buf.getvalue()


async def sign_pdfa3b_pades_async(
    pdfa_bytes: bytes,
    *,
    report_id: str,
    pki_signer: Optional[DossierPKISigner] = None,
) -> bytes:
    """Apply PAdES signature on the active event loop without spawning per-call ProactorEventLoops."""
    signer = pki_signer or get_dossier_pki_signer()
    meta = PdfSignatureMetadata(
        field_name=SIGNATURE_FIELD_NAME,
        md_algorithm="sha256",
        subfilter=SigSeedSubFilter.PADES,
        reason=f"ClaimSathi AI Signed Archival Dossier ({report_id})",
        location="India",
        name=signer.org_name,
        use_pades_lta=False,
        embed_validation_info=False,
    )
    in_buf = io.BytesIO(pdfa_bytes)
    writer = IncrementalPdfFileWriter(in_buf, strict=False)
    out_buf = io.BytesIO()
    await signers.async_sign_pdf(
        writer,
        signature_meta=meta,
        signer=signer.simple_signer,
        output=out_buf,
    )
    return out_buf.getvalue()


async def build_signed_dossier_pdfa3_async(
    dossier: ProfessionalClaimDossier,
    canonical_bytes: bytes,
    *,
    report_id: str,
    version: str,
    ledger_head: Optional[Dict[str, Any]] = None,
    model_versions: Optional[Dict[str, str]] = None,
    pki_signer: Optional[DossierPKISigner] = None,
) -> "SignedDossierArtifact":
    """Async PDF/A-3B builder isolating CPU-bound rendering + PAdES signing in ProcessPoolExecutor."""
    signer = pki_signer or get_dossier_pki_signer()
    eff_models = dict(model_versions or get_dossier_model_versions())
    pool = get_pdf_worker_pool()
    if pool is not None:
        loop = asyncio.get_running_loop()
        try:
            res = await loop.run_in_executor(
                pool,
                _worker_build_signed_dossier_pdfa3,
                dossier.model_dump(),
                canonical_bytes,
                report_id,
                version,
                ledger_head,
                eff_models,
                signer.cert_pem_bytes,
                signer.key_pem_bytes,
                signer.org_name,
            )
            return SignedDossierArtifact(**res)
        except Exception:
            pass

    async with get_pdf_render_semaphore():
        return await asyncio.to_thread(
            build_signed_dossier_pdfa3,
            dossier,
            canonical_bytes,
            report_id=report_id,
            version=version,
            ledger_head=ledger_head,
            model_versions=eff_models,
            pki_signer=signer,
        )


@dataclass(frozen=True)
class SignedDossierArtifact:
    pdf_bytes: bytes
    pdf_sha256: str
    canonical_sha256: str
    signature_algorithm: str
    signing_cert_fingerprint_sha256: str
    verification_url: str
    model_versions: Dict[str, str]


def build_signed_dossier_pdfa3(
    dossier: ProfessionalClaimDossier,
    canonical_bytes: bytes,
    *,
    report_id: str,
    version: str,
    ledger_head: Optional[Dict[str, Any]] = None,
    model_versions: Optional[Dict[str, str]] = None,
    pki_signer: Optional[DossierPKISigner] = None,
) -> SignedDossierArtifact:
    """End-to-end synchronous builder: ReportLab PDF -> PDF/A-3B + /AF JSON -> PAdES signature."""
    signer = pki_signer or get_dossier_pki_signer()
    eff_models = dict(model_versions or get_dossier_model_versions())
    canonical_sha256 = hashlib.sha256(canonical_bytes).hexdigest()

    head_seq = int(ledger_head["head_seq"]) if ledger_head and ledger_head.get("head_seq") is not None else None
    head_hash = str(ledger_head["head_hash"]).strip() if ledger_head and ledger_head.get("head_hash") else None
    kms_anchor_id = str(ledger_head["head_id"]).strip() if ledger_head and ledger_head.get("head_id") else None
    worm_s3_key = str(ledger_head["worm_s3_key"]).strip() if ledger_head and ledger_head.get("worm_s3_key") else None
    verification_url = build_verification_url(report_id, head_hash)

    raw_pdf = render_dossier_pdfa3_unsigned(
        dossier,
        report_id=report_id,
        version=version,
        ledger_head_seq=head_seq,
        ledger_head_hash=head_hash,
        kms_anchor_id=kms_anchor_id,
        worm_s3_key=worm_s3_key,
        verification_url=verification_url,
        canonical_sha256=canonical_sha256,
        model_versions=eff_models,
    )
    pdfa_bytes = package_pdfa3b_with_embedded_json(
        raw_pdf,
        canonical_bytes,
        title=f"ClaimSathi AI Claim Dossier {dossier.claim_id} ({report_id})",
        creator=signer.org_name,
    )
    signed_bytes = sign_pdfa3b_pades(pdfa_bytes, report_id=report_id, pki_signer=signer)
    pdf_sha256 = hashlib.sha256(signed_bytes).hexdigest()
    return SignedDossierArtifact(
        pdf_bytes=signed_bytes,
        pdf_sha256=pdf_sha256,
        canonical_sha256=canonical_sha256,
        signature_algorithm=signer.algorithm,
        signing_cert_fingerprint_sha256=signer.cert_fingerprint_sha256,
        verification_url=verification_url,
        model_versions=eff_models,
    )


def _font_is_embedded(font_obj: Any) -> bool:
    try:
        subtype = str(font_obj.get("/Subtype", ""))
        if subtype == "/Type0":
            descendants = font_obj.get("/DescendantFonts")
            if not descendants:
                return False
            for desc in descendants:
                fd = desc.get("/FontDescriptor")
                if not fd:
                    return False
                if not any(k in fd for k in ("/FontFile", "/FontFile2", "/FontFile3")):
                    return False
            return True
        fd = font_obj.get("/FontDescriptor")
        if not fd:
            return False
        return any(k in fd for k in ("/FontFile", "/FontFile2", "/FontFile3"))
    except Exception:
        return False


def verify_signed_dossier_pdf(
    pdf_bytes: bytes,
    *,
    trusted_cert_pem: Optional[bytes] = None,
) -> Dict[str, Any]:
    """Verify PAdES cryptographic signature AND PDF/A-3B structural conformance & /AF JSON."""
    result: Dict[str, Any] = {
        "signature_valid": False,
        "intact": False,
        "valid": False,
        "trusted": False,
        "bottom_line": False,
        "signature_count": 0,
        "has_pdfa3b_xmp": False,
        "has_srgb_output_intent": False,
        "all_fonts_embedded": False,
        "font_count": 0,
        "af_attachment_found": False,
        "af_filename": None,
        "af_relationship": None,
        "embedded_canonical_bytes": None,
        "embedded_canonical_sha256": None,
        "modification_level": None,
        "error": None,
        "overall_valid": False,
    }

    if trusted_cert_pem:
        cert_der = x509.load_pem_x509_certificate(trusted_cert_pem).public_bytes(serialization.Encoding.DER)
        trust_cert = asn1_x509.Certificate.load(cert_der)
    else:
        trust_cert = get_dossier_pki_signer().asn1_cert

    # 1. Cryptographic signature validation via pyHanko
    try:
        reader = PdfFileReader(io.BytesIO(pdf_bytes), strict=False)
        embedded_sigs = reader.embedded_signatures
        result["signature_count"] = len(embedded_sigs)
        if embedded_sigs:
            vc = ValidationContext(trust_roots=[trust_cert], allow_fetching=False)
            status = validate_pdf_signature(embedded_sigs[-1], signer_validation_context=vc)
            result["intact"] = bool(status.intact)
            result["valid"] = bool(status.valid)
            result["trusted"] = bool(status.trusted)
            result["bottom_line"] = bool(status.bottom_line)
            result["modification_level"] = str(status.modification_level) if status.modification_level is not None else None
            result["signature_valid"] = bool(status.intact and status.valid and status.trusted and status.bottom_line)
        else:
            result["error"] = "No embedded PDF signatures found."
    except Exception as exc:
        result["error"] = f"Signature verification error: {exc}"
        result["signature_valid"] = False

    # 2. PDF/A-3B structural conformance & /AF extraction via pikepdf
    try:
        with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
            # XMP PDF/A-3B check
            meta = pdf.Root.get("/Metadata")
            if meta is not None:
                xmp_str = meta.read_bytes().decode("utf-8", errors="ignore")
                has_part3 = "<pdfaid:part>3</pdfaid:part>" in xmp_str or 'pdfaid:part="3"' in xmp_str
                has_conf_b = "<pdfaid:conformance>B</pdfaid:conformance>" in xmp_str or 'pdfaid:conformance="B"' in xmp_str
                result["has_pdfa3b_xmp"] = bool(has_part3 and has_conf_b)

            # OutputIntents sRGB ICC check
            ois = pdf.Root.get("/OutputIntents")
            if ois and len(ois) > 0:
                for oi in ois:
                    if str(oi.get("/S", "")) == "/GTS_PDFA1":
                        profile = oi.get("/DestOutputProfile")
                        if profile is not None and int(profile.get("/N", 0)) == 3:
                            result["has_srgb_output_intent"] = True
                            break

            # Embedded fonts check across all pages
            fonts_checked = 0
            all_embedded = True
            for page in pdf.pages:
                resources = page.get("/Resources")
                if not resources:
                    continue
                font_dict = resources.get("/Font")
                if not font_dict:
                    continue
                for _, fobj in font_dict.items():
                    fonts_checked += 1
                    if not _font_is_embedded(fobj):
                        all_embedded = False
            result["font_count"] = fonts_checked
            result["all_fonts_embedded"] = bool(fonts_checked > 0 and all_embedded)

            # /AF Associated File extraction
            af_list = pdf.Root.get("/AF")
            if af_list and len(af_list) > 0:
                for fspec in af_list:
                    fname = str(fspec.get("/UF") or fspec.get("/F") or "")
                    if fname == EMBEDDED_CANONICAL_FILENAME:
                        result["af_attachment_found"] = True
                        result["af_filename"] = fname
                        result["af_relationship"] = str(fspec.get("/AFRelationship", ""))
                        ef_dict = fspec.get("/EF")
                        ef_stream = ef_dict.get("/UF") or ef_dict.get("/F") if ef_dict else None
                        if ef_stream is not None:
                            raw_bytes = ef_stream.read_bytes()
                            result["embedded_canonical_bytes"] = raw_bytes
                            result["embedded_canonical_sha256"] = hashlib.sha256(raw_bytes).hexdigest()
                        break
    except Exception as exc:
        if not result["error"]:
            result["error"] = f"PDF/A-3B structural parse error: {exc}"

    result["overall_valid"] = bool(
        result["signature_valid"]
        and result["has_pdfa3b_xmp"]
        and result["has_srgb_output_intent"]
        and result["all_fonts_embedded"]
        and result["af_attachment_found"]
    )
    return result
