"""Bharatiya Sakshya Adhiniyam (BSA), 2023 — Section 63(4) Draft Certificate Pack [S3.3][G-08].

Generates BOTH:
1. `hash_report.json` — structured electronic evidence hash & ledger attestation report
   (Part A pre-filled 1:1 from `evidence_ledger`, Part B strictly blank for qualified expert).
2. `certificate_pack_63_4.pdf` — archival A4 printable draft certificate pack rendered with
   embedded TrueType fonts (`Vera.ttf` / `VeraBd.ttf`).

Engineering guidance only: all outputs carry the mandatory draft disclaimer stating that
legal counsel review and qualified Part B expert sign-off are required before legal filing.
"""

from __future__ import annotations

import asyncio
import io
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfgen import canvas

from .dossier_pdfa import ensure_embedded_fonts_registered

BSA_63_4_DRAFT_DISCLAIMER = (
    "DRAFT — Requires Legal Counsel Review & Qualified Part B Expert Sign-Off Before Legal Filing"
)

BSA_63_4_LEGAL_NOTICE = (
    "Designed for alignment with the Bharatiya Sakshya Adhiniyam, 2023 Section 63(4) electronic "
    "evidence certificate workflow. This draft pack requires independent legal counsel review and "
    "qualified Part B expert sign-off prior to submission in any legal proceeding."
)


def _safe_str(val: Any) -> str:
    if val is None:
        return ""
    return " ".join(str(val).replace("\r", " ").replace("\n", " ").split())


def _wrap_pt(text: str, font_name: str, font_size: float, max_width: float) -> List[str]:
    clean = _safe_str(text)
    if not clean:
        return [""]
    words = clean.split(" ")
    lines: List[str] = []
    cur = ""
    for w in words:
        cand = w if not cur else f"{cur} {w}"
        if pdfmetrics.stringWidth(cand, font_name, font_size) <= max_width:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            if pdfmetrics.stringWidth(w, font_name, font_size) <= max_width:
                cur = w
            else:
                chunk = ""
                for ch in w:
                    if pdfmetrics.stringWidth(chunk + ch, font_name, font_size) <= max_width:
                        chunk += ch
                    else:
                        if chunk:
                            lines.append(chunk)
                        chunk = ch
                cur = chunk
    if cur:
        lines.append(cur)
    return lines or [""]


def build_bsa_section_63_4_hash_report(
    *,
    claim_id: str,
    organisation_id: str,
    customer_id: str,
    customer_name: str,
    policy_reference: str,
    report_id: str,
    dossier_version: str,
    dossier_pdf_sha256: str,
    canonical_json_sha256: str,
    evidence_assets: List[Dict[str, Any]],
    ledger_events: List[Dict[str, Any]],
    ledger_head: Optional[Dict[str, Any]],
    storage_region: str = "ap-south-1",
    generated_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Build deterministic `hash_report.json` matching `evidence_ledger` rows 1:1."""
    eff_generated = generated_at or datetime.now(timezone.utc).isoformat()

    # Index evidence asset metadata by both evidence_id and sha256 for enrichment
    asset_by_id: Dict[str, Dict[str, Any]] = {}
    asset_by_sha: Dict[str, Dict[str, Any]] = {}
    for ev in evidence_assets or []:
        ev_id = str(ev.get("id") or ev.get("evidence_id") or "")
        ev_sha = str(ev.get("sha256_hash") or ev.get("sha256") or "").strip().lower()
        if ev_id:
            asset_by_id[ev_id] = ev
        if ev_sha:
            asset_by_sha[ev_sha] = ev

    normalized_ledger_events: List[Dict[str, Any]] = []
    evidence_items: List[Dict[str, Any]] = []

    for row in ledger_events or []:
        payload = row.get("payload_canonical_json") or {}
        if not isinstance(payload, dict):
            payload = {}
        ev_type = str(row.get("event_type") or "")
        ev_sha = str(
            payload.get("sha256")
            or payload.get("pdf_sha256")
            or payload.get("canonical_sha256")
            or ""
        ).strip()
        ev_id = str(payload.get("evidence_id") or payload.get("report_id") or "")
        seq = int(row["seq"])
        entry_hash = str(row["entry_hash"]).strip()
        prev_hash = str(row["prev_entry_hash"]).strip()
        payload_sha256 = str(row["payload_sha256"]).strip()
        recorded_at = str(row.get("recorded_at") or "")

        normalized_ledger_events.append(
            {
                "seq": seq,
                "entry_id": str(row.get("entry_id") or ""),
                "event_type": ev_type,
                "actor_id": str(row.get("actor_id") or ""),
                "evidence_or_report_id": ev_id or None,
                "sha256": ev_sha or None,
                "hash_algorithm": "SHA-256",
                "payload_sha256": payload_sha256,
                "prev_entry_hash": prev_hash,
                "entry_hash": entry_hash,
                "recorded_at": recorded_at,
            }
        )

        # Populate Part A item table for evidence & dossier hash-bearing ledger rows
        if ev_type in ("evidence_captured", "evidence_verdict", "evidence_quarantined", "dossier_generated"):
            matched = asset_by_id.get(ev_id) or (asset_by_sha.get(ev_sha.lower()) if ev_sha else None) or {}
            s3_filename = (
                str(payload.get("storage_key") or "")
                or str(matched.get("storage_key") or "")
                or str(matched.get("filename") or "")
                or str(payload.get("filename") or "")
                or (f"{report_id}.pdf" if ev_type == "dossier_generated" else "N/A")
            )
            captured_at = (
                str(matched.get("uploaded_at") or matched.get("captured_at") or "")
                or recorded_at
            )
            evidence_items.append(
                {
                    "evidence_id": ev_id or f"LEDGER-{seq}",
                    "ledger_event_type": ev_type,
                    "s3_filename": s3_filename,
                    "capture_timestamp": captured_at,
                    "sha256_digest": ev_sha or payload_sha256,
                    "hash_algorithm": "SHA-256",
                    "ledger_seq": seq,
                    "ledger_payload_sha256": payload_sha256,
                    "ledger_entry_hash": entry_hash,
                }
            )

    head_info = {
        "head_id": str(ledger_head.get("head_id")) if ledger_head and ledger_head.get("head_id") else None,
        "head_seq": int(ledger_head["head_seq"]) if ledger_head and ledger_head.get("head_seq") is not None else None,
        "head_hash": str(ledger_head["head_hash"]).strip() if ledger_head and ledger_head.get("head_hash") else None,
        "kms_key_id": str(ledger_head.get("kms_key_id")) if ledger_head and ledger_head.get("kms_key_id") else None,
        "worm_s3_key": str(ledger_head.get("worm_s3_key")) if ledger_head and ledger_head.get("worm_s3_key") else None,
        "signed_at": str(ledger_head.get("signed_at")) if ledger_head and ledger_head.get("signed_at") else None,
    }

    return {
        "schema_version": "bsa-63-4-pack.v1",
        "disclaimer": BSA_63_4_DRAFT_DISCLAIMER,
        "legal_notice": BSA_63_4_LEGAL_NOTICE,
        "claim_id": claim_id,
        "report_id": report_id,
        "dossier_version": dossier_version,
        "generated_at": eff_generated,
        "hash_algorithm": "SHA-256",
        "dossier_pdf_sha256": dossier_pdf_sha256,
        "canonical_json_sha256": canonical_json_sha256,
        "ledger_anchor": head_info,
        "part_a_custodian_declaration": {
            "status": "PRE_FILLED_FROM_EVIDENCE_LEDGER",
            "declarant": {
                "name": customer_name,
                "customer_id": customer_id,
                "organisation_id": organisation_id,
                "policy_reference": policy_reference,
            },
            "device_and_capture_context": {
                "capture_channel": "ClaimSathi AI Verified Intake Platform (Web/Mobile PWA)",
                "storage_region": storage_region,
                "originals_bucket_worm_enabled": True,
                "hash_algorithm": "SHA-256",
                "evidence_asset_count": len(evidence_assets or []),
                "ledger_event_count": len(normalized_ledger_events),
                "generated_at": eff_generated,
            },
            "evidence_items": evidence_items,
        },
        "ledger_events": normalized_ledger_events,
        "part_b_expert_signoff": {
            "status": "BLANK_PENDING_QUALIFIED_EXPERT_SIGNOFF",
            "expert_name": "",
            "designation": "",
            "qualifications": "",
            "laboratory_or_organisation": "",
            "findings": "",
            "signature": "",
            "official_seal": "",
            "date_signed": "",
        },
    }


def render_bsa_section_63_4_pdf_bytes(hash_report: Dict[str, Any]) -> bytes:
    """Render printable A4 `certificate_pack_63_4.pdf` using embedded TrueType fonts."""
    font_reg, font_bold = ensure_embedded_fonts_registered()

    page_w, page_h = A4
    margin_x = 38.0
    margin_top = 40.0
    margin_bottom = 44.0
    content_w = page_w - 2 * margin_x

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4, pageCompression=1, initialFontName=font_reg, initialFontSize=7.2)
    c.setTitle(f"BSA Section 63(4) Draft Certificate Pack - {hash_report.get('claim_id', '')}")
    c.setAuthor("ClaimSathi AI Trust Services")
    c.setCreator("ClaimSathi AI Certificate Pack Generator")

    y = page_h - margin_top
    page_num = 1

    def _draw_footer(pnum: int) -> None:
        c.setFont(font_reg, 6.8)
        c.setFillColor(HexColor("#64748B"))
        c.drawString(
            margin_x,
            22.0,
            f"DRAFT — BSA 2023 Sec 63(4) | Claim {hash_report.get('claim_id', '')} | Report {hash_report.get('report_id', '')}",
        )
        c.drawRightString(page_w - margin_x, 22.0, f"Page {pnum}")

    def _new_page() -> None:
        nonlocal y, page_num
        _draw_footer(page_num)
        c.showPage()
        page_num += 1
        y = page_h - margin_top

    def _ensure_space(needed: float) -> None:
        if y - needed < margin_bottom:
            _new_page()

    def _section_bar(title: str, bg_hex: str = "#1E3A8A") -> None:
        nonlocal y
        _ensure_space(24.0)
        y -= 4.0
        c.setFillColor(HexColor(bg_hex))
        c.rect(margin_x, y - 4.0, content_w, 16.0, fill=1, stroke=0)
        c.setFillColor(HexColor("#FFFFFF"))
        c.setFont(font_bold, 8.8)
        c.drawString(margin_x + 7.0, y + 0.5, _safe_str(title))
        y -= 17.0

    def _kv_row(label: str, value: str, height: float = 14.0) -> None:
        nonlocal y
        label_w = 155.0
        val_lines = _wrap_pt(value, font_reg, 7.2, content_w - label_w - 14.0)
        row_h = max(height, len(val_lines) * 9.5 + 4.0)
        _ensure_space(row_h)
        c.setFillColor(HexColor("#F8FAFC"))
        c.setStrokeColor(HexColor("#CBD5E1"))
        c.setLineWidth(0.5)
        c.rect(margin_x, y - row_h + 4.0, label_w, row_h, fill=1, stroke=1)
        c.setFillColor(HexColor("#FFFFFF"))
        c.rect(margin_x + label_w, y - row_h + 4.0, content_w - label_w, row_h, fill=1, stroke=1)
        c.setFillColor(HexColor("#0F172A"))
        c.setFont(font_bold, 7.2)
        c.drawString(margin_x + 5.0, y - 6.0, _safe_str(label))
        c.setFont(font_reg, 7.2)
        vy = y - 6.0
        for vl in val_lines:
            c.drawString(margin_x + label_w + 5.0, vy, vl)
            vy -= 9.5
        y -= row_h

    # Mandatory Draft Disclaimer Header Banner
    disc_lines = _wrap_pt(BSA_63_4_DRAFT_DISCLAIMER, font_bold, 8.8, content_w - 16.0)
    disc_h = len(disc_lines) * 12.0 + 10.0
    c.setFillColor(HexColor("#FEF2F2"))
    c.setStrokeColor(HexColor("#B91C1C"))
    c.setLineWidth(1.2)
    c.rect(margin_x, y - disc_h + 6.0, content_w, disc_h, fill=1, stroke=1)
    c.setFillColor(HexColor("#991B1B"))
    c.setFont(font_bold, 8.8)
    dy = y - 7.0
    for dl in disc_lines:
        c.drawString(margin_x + 8.0, dy, dl)
        dy -= 12.0
    y -= disc_h + 4.0

    # Title
    c.setFillColor(HexColor("#0F172A"))
    c.setFont(font_bold, 11.2)
    c.drawString(margin_x, y, "BHARATIYA SAKSHYA ADHINIYAM (BSA), 2023 — SECTION 63(4)")
    y -= 13.0
    c.setFont(font_bold, 9.6)
    c.setFillColor(HexColor("#334155"))
    c.drawString(margin_x, y, "DRAFT ELECTRONIC EVIDENCE CERTIFICATE PACK")
    y -= 11.0
    for nline in _wrap_pt(BSA_63_4_LEGAL_NOTICE, font_reg, 6.8, content_w):
        c.setFont(font_reg, 6.8)
        c.setFillColor(HexColor("#475569"))
        c.drawString(margin_x, y, nline)
        y -= 9.0
    y -= 4.0

    # Document & Ledger Anchor Summary
    anchor = hash_report.get("ledger_anchor") or {}
    _section_bar("DOSSIER & APPEND-ONLY LEDGER ANCHOR SUMMARY", "#0F172A")
    _kv_row("Claim ID / Report ID", f"{hash_report.get('claim_id', '')}  |  {hash_report.get('report_id', '')} (v{hash_report.get('dossier_version', '')})")
    _kv_row("Generated At (UTC)", str(hash_report.get("generated_at", "")))
    _kv_row("Hash Algorithm", str(hash_report.get("hash_algorithm", "SHA-256")))
    _kv_row("Signed Dossier PDF SHA-256", str(hash_report.get("dossier_pdf_sha256", "")))
    _kv_row("Canonical JSON SHA-256", str(hash_report.get("canonical_json_sha256", "")))
    _kv_row("Ledger Head Seq / Hash", f"Seq #{anchor.get('head_seq')}  |  {anchor.get('head_hash') or 'N/A'}")
    _kv_row("KMS Anchor ID / Key", f"{anchor.get('head_id') or 'N/A'}  |  {anchor.get('kms_key_id') or 'N/A'}")
    _kv_row("WORM S3 Anchor Key", str(anchor.get("worm_s3_key") or "N/A"))
    y -= 8.0

    # PART A — Pre-Filled Custodian Declaration
    part_a = hash_report.get("part_a_custodian_declaration") or {}
    declarant = part_a.get("declarant") or {}
    ctx = part_a.get("device_and_capture_context") or {}
    _section_bar("PART A — CLAIMANT / CUSTODIAN DECLARANT (PRE-FILLED FROM EVIDENCE LEDGER)", "#1E3A8A")
    _kv_row("Declarant Name / ID", f"{declarant.get('name', '')} ({declarant.get('customer_id', '')})")
    _kv_row("Organisation / Policy Ref", f"{declarant.get('organisation_id', '')}  |  {declarant.get('policy_reference', '')}")
    _kv_row("Capture Platform / Channel", str(ctx.get("capture_channel", "")))
    _kv_row(
        "Storage & WORM Controls",
        f"Region: {ctx.get('storage_region', '')}  |  Originals WORM Lock: {'Enabled' if ctx.get('originals_bucket_worm_enabled') else 'Disabled'}  |  Algorithm: {ctx.get('hash_algorithm', 'SHA-256')}",
    )
    y -= 6.0

    # Evidence & Ledger Hash Table
    _ensure_space(28.0)
    c.setFont(font_bold, 7.6)
    c.setFillColor(HexColor("#1E293B"))
    c.drawString(margin_x, y, "Evidence Inventory & Ledger SHA-256 Attestation Table (1:1 from evidence_ledger):")
    y -= 10.0

    items = part_a.get("evidence_items") or []
    if not items:
        _kv_row("Evidence Items", "No evidence or dossier ledger entries recorded yet.")
    else:
        for item in items:
            item_lines = [
                f"ID: {item.get('evidence_id', '')}  |  Event: {item.get('ledger_event_type', '')}  |  Seq: #{item.get('ledger_seq', '')}  |  Algo: {item.get('hash_algorithm', 'SHA-256')}",
                f"S3/File: {item.get('s3_filename', '')}  |  Timestamp: {item.get('capture_timestamp', '')}",
                f"Content SHA-256: {item.get('sha256_digest', '')}",
                f"Ledger Entry Hash: {item.get('ledger_entry_hash', '')}",
            ]
            wrapped: List[str] = []
            for il in item_lines:
                wrapped.extend(_wrap_pt(il, font_reg, 6.4, content_w - 12.0))
            box_h = len(wrapped) * 8.4 + 6.0
            _ensure_space(box_h + 2.0)
            c.setFillColor(HexColor("#F8FAFC"))
            c.setStrokeColor(HexColor("#CBD5E1"))
            c.setLineWidth(0.5)
            c.rect(margin_x, y - box_h + 4.0, content_w, box_h, fill=1, stroke=1)
            c.setFillColor(HexColor("#0F172A"))
            c.setFont(font_reg, 6.4)
            iy = y - 5.0
            for wl in wrapped:
                c.drawString(margin_x + 6.0, iy, wl)
                iy -= 8.4
            y -= box_h + 2.0

    y -= 8.0

    # PART B — Blank Qualified Expert Sign-Off Block
    _ensure_space(195.0)
    _section_bar("PART B — QUALIFIED EXPERT SIGN-OFF (LEAVE BLANK — FOR QUALIFIED EXPERT ONLY)", "#475569")
    c.setFont(font_reg, 6.9)
    c.setFillColor(HexColor("#475569"))
    c.drawString(
        margin_x,
        y,
        "To be completed and signed exclusively by an independent qualified electronic evidence expert.",
    )
    y -= 11.0

    blank_fields = [
        ("Expert Full Name", 18.0),
        ("Designation", 18.0),
        ("Qualifications / Accreditation", 18.0),
        ("Laboratory / Organisation", 18.0),
        ("Technical Findings / Remarks", 48.0),
        ("Signature", 30.0),
        ("Official Seal / Stamp", 30.0),
        ("Date Signed (DD/MM/YYYY)", 18.0),
    ]
    for label, bh in blank_fields:
        _kv_row(label, "", height=bh)

    _draw_footer(page_num)
    c.save()
    return buf.getvalue()


async def render_bsa_section_63_4_pdf_bytes_async(hash_report: Dict[str, Any]) -> bytes:
    """Render `certificate_pack_63_4.pdf` inside the isolated PDF ProcessPoolExecutor."""
    from .dossier_pdfa import get_pdf_render_semaphore, get_pdf_worker_pool

    pool = get_pdf_worker_pool()
    if pool is not None:
        loop = asyncio.get_running_loop()
        try:
            return await loop.run_in_executor(pool, render_bsa_section_63_4_pdf_bytes, hash_report)
        except Exception:
            pass
    async with get_pdf_render_semaphore():
        return await asyncio.to_thread(render_bsa_section_63_4_pdf_bytes, hash_report)
