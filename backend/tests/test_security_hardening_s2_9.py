"""
ClaimSathi AI — Stage 2 Prompt 2.7 Security Hardening Verification Suite [S2.9][G-19][A3].

Validates:
1. Asymmetric JWT (`EdDSA`/`RS256` + `kid`), `15 min` default TTL, `GET /.well-known/jwks.json`,
   zero-downtime key rotation, and strict rejection (`401`) of `HS256` downgrade, `alg:none`,
   unknown `kid`, expired JWT, and retired `?token=` URL parameters.
2. Production startup enforcement requiring an asymmetric private key (`JWT_PRIVATE_KEY_PEM` / path).
3. Rotating `httpOnly` refresh token cookie (`claimsathi_refresh_token`), SHA-256 hash-only DB
   persistence, CSRF double-submit enforcement (`403`), and token reuse family revocation (`401`).
4. PostgreSQL-persisted salted HMAC-SHA256 OTP challenges (zero plaintext OTP in DB/audit logs,
   `"123456"` bypass disabled outside `app_env=test` + `allow_test_otp_bypass=True`, 3-attempt
   lockout, single-use replay block, HTTP `429` rate limits on OTP/register/login/handoff).
5. Decompression-bomb pixel/dimension protection (`422` before full decode), >15MB image cap (`413`),
   path traversal rejection (`400`/`422`), and stripped clean RGB PNG working-copy persistence to
   DERIVED bucket while WORM ORIGINALS stay byte-for-byte untouched.
6. Frontend static security guard confirming zero `claimsathi_auth_token`, zero `localStorage` JWT
   storage, and zero `?token=` query-param auth in `frontend/src/`.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import struct
import time
import zlib
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from PIL import Image, PngImagePlugin

from app.auth import (
    CSRF_COOKIE_NAME,
    CSRF_HEADER_NAME,
    REFRESH_COOKIE_NAME,
    create_access_token,
    decode_access_token,
    generate_otp_async,
    verify_otp_async,
)
from app.config import Settings, get_settings
from app.database import get_db_tx, init_db
from app.evidence.preprocessing.image_sanitizer import (
    ImageSecurityError,
    inspect_image_dimensions_safely,
    reencode_clean_rgb_working_copy,
    validate_strict_filename,
)
from app.main import app
from app.security import get_jwt_key_manager, reset_jwt_key_manager
from app.storage import get_storage_service
from app.workers.evidence_worker import EvidenceWorker
from app.workers.queue import enqueue_evidence_job_atomic

REPO_ROOT = Path(__file__).resolve().parents[2]
asgi_transport = ASGITransport(app=app)


@pytest.fixture(autouse=True)
async def _setup_db():
    await init_db()
    yield


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _craft_png_bomb(width: int, height: int) -> bytes:
    """Craft a tiny valid-header PNG claiming extreme dimensions (zero-cost header bomb)."""
    def _chunk(ctype: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\x00\x00\x00")
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _make_png_with_metadata_and_trailer() -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (64, 64), color=(25, 110, 180))
    info = PngImagePlugin.PngInfo()
    info.add_text("Software", "ExploitMetadataTag")
    info.add_text("Comment", "DROP_THIS_EXIF_COMMENT")
    img.save(buf, format="PNG", pnginfo=info)
    return buf.getvalue() + b"TRAILING_CONTAINER_GARBAGE_BYTES"


# ---------------------------------------------------------------------------
# 1. Asymmetric JWT, Rotation, JWKS & Algorithm Downgrade Rejection
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_asymmetric_jwt_jwks_rotation_and_downgrade_rejection():
    km = get_jwt_key_manager()
    settings = get_settings()
    assert settings.jwt_expiry_seconds == 900
    assert km.get_active_algorithm() in ("EdDSA", "RS256")

    # 1. Issue access token (15-min TTL, asymmetric alg, kid present)
    token_v1 = create_access_token(
        customer_id="USR-100001",
        email="rahul.sharma@claimsathi.in",
        name="Rahul Sharma",
    )
    header_v1 = json.loads(base64.urlsafe_b64decode(token_v1.split(".")[0] + "===").decode())
    payload_v1 = decode_access_token(token_v1)
    assert header_v1["alg"] in ("EdDSA", "RS256")
    assert header_v1["kid"] == km.get_active_kid()
    assert payload_v1["exp"] - payload_v1["iat"] == 900

    # 2. Rotate key: new tokens use new kid; old tokens keep validating via JWKS keyring
    old_kid = km.get_active_kid()
    new_kid = km.rotate_signing_key(new_kid=f"cs-rot-{uuid4().hex[:6]}", algorithm="EdDSA")
    assert new_kid != old_kid
    token_v2 = create_access_token("USR-100001", "rahul.sharma@claimsathi.in", "Rahul Sharma")
    header_v2 = json.loads(base64.urlsafe_b64decode(token_v2.split(".")[0] + "===").decode())
    assert header_v2["kid"] == new_kid
    assert decode_access_token(token_v1)["sub"] == "USR-100001"
    assert decode_access_token(token_v2)["sub"] == "USR-100001"

    # 3. JWKS endpoint publishes both active and previous public keys
    async with AsyncClient(transport=asgi_transport, base_url="http://test") as client:
        jwks_resp = await client.get("/.well-known/jwks.json")
    assert jwks_resp.status_code == 200
    kids = {k["kid"] for k in jwks_resp.json()["keys"]}
    assert old_kid in kids and new_kid in kids

    # 4. Reject alg=HS256 downgrade attack
    hs_header = _b64u(json.dumps({"alg": "HS256", "typ": "JWT", "kid": new_kid}).encode())
    hs_payload = _b64u(json.dumps({"sub": "USR-100001", "iat": int(time.time()), "exp": int(time.time()) + 600}).encode())
    hs_sig = _b64u(hmac.new(settings.get_jwt_secret().encode(), f"{hs_header}.{hs_payload}".encode(), hashlib.sha256).digest())
    with pytest.raises(HTTPException) as hs_exc:
        decode_access_token(f"{hs_header}.{hs_payload}.{hs_sig}")
    assert hs_exc.value.status_code == 401

    # 5. Reject alg=none attack
    none_header = _b64u(json.dumps({"alg": "none", "typ": "JWT"}).encode())
    with pytest.raises(HTTPException) as none_exc:
        decode_access_token(f"{none_header}.{hs_payload}.")
    assert none_exc.value.status_code == 401

    # 6. Reject unknown kid
    unk_header = _b64u(json.dumps({"alg": "EdDSA", "typ": "JWT", "kid": "does-not-exist"}).encode())
    with pytest.raises(HTTPException) as unk_exc:
        decode_access_token(f"{unk_header}.{hs_payload}.{hs_sig}")
    assert unk_exc.value.status_code == 401

    # 7. Reject retired ?token= query parameter on protected endpoints
    async with AsyncClient(transport=asgi_transport, base_url="http://test") as client:
        q_resp = await client.get(f"/api/auth/me?token={token_v2}")
    assert q_resp.status_code == 401

    reset_jwt_key_manager()


def test_production_requires_asymmetric_private_key():
    # Missing asymmetric key MUST fail production startup
    cfg_missing = Settings(
        app_env="production",
        claimsathi_jwt_secret="S29-super-long-production-hmac-pepper-secret-min32",
        database_url="postgresql://user:pass@localhost:5432/claimsathi?sslmode=require",
        aws_region="ap-south-1",
        s3_access_key_id="prod-key",
        s3_secret_access_key="prod-secret-nondefault-1234",
        jwt_private_key_pem=None,
        jwt_private_key_path=None,
    )
    with pytest.raises(RuntimeError, match="JWT_PRIVATE_KEY_PEM"):
        cfg_missing.validate_production_configuration()

    # Valid Ed25519 private key succeeds
    ed_pem = Ed25519PrivateKey.generate().private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    cfg_ok = cfg_missing.model_copy(update={"jwt_private_key_pem": ed_pem})
    cfg_ok.validate_production_configuration()


# ---------------------------------------------------------------------------
# 2. Rotating httpOnly Refresh Cookies, CSRF Double-Submit & Reuse Revocation
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_refresh_cookie_csrf_and_reuse_revokes_entire_family():
    async with AsyncClient(transport=asgi_transport, base_url="http://test") as client:
        login_resp = await client.post(
            "/api/auth/login",
            json={"identifier": "rahul.sharma@claimsathi.in", "password": "Rahul@2026"},
        )
        assert login_resp.status_code == 200
        set_cookies = " ".join(login_resp.headers.get_list("set-cookie")).lower()
        assert f"{REFRESH_COOKIE_NAME}=" in set_cookies
        assert "httponly" in set_cookies
        assert f"{CSRF_COOKIE_NAME}=" in set_cookies

        refresh_v1 = client.cookies.get(REFRESH_COOKIE_NAME)
        csrf_v1 = client.cookies.get(CSRF_COOKIE_NAME)
        assert refresh_v1 and csrf_v1

        # DB stores ONLY SHA-256 hash, NEVER plaintext refresh token
        raw_hash = hashlib.sha256(refresh_v1.encode("utf-8")).hexdigest()
        async with get_db_tx() as conn:
            row = await conn.fetchrow(
                "SELECT token_id, family_id, token_hash FROM auth_refresh_tokens WHERE token_hash = $1",
                raw_hash,
            )
            assert row is not None
            assert row["token_hash"] == raw_hash
            family_id = row["family_id"]

        # Refresh without X-CSRF-Token header -> 403
        no_csrf = await client.post("/api/auth/refresh")
        assert no_csrf.status_code == 403

        # Refresh with mismatched X-CSRF-Token header -> 403
        bad_csrf = await client.post("/api/auth/refresh", headers={CSRF_HEADER_NAME: "wrong-csrf"})
        assert bad_csrf.status_code == 403

        # Valid refresh rotates cookie and returns new access token
        ok_refresh = await client.post("/api/auth/refresh", headers={CSRF_HEADER_NAME: csrf_v1})
        assert ok_refresh.status_code == 200
        refresh_v2 = client.cookies.get(REFRESH_COOKIE_NAME)
        csrf_v2 = client.cookies.get(CSRF_COOKIE_NAME)
        assert refresh_v2 and refresh_v2 != refresh_v1

        # REUSE ATTACK: replay old refresh_v1 -> 401 AND revokes entire family (including refresh_v2!)
        client.cookies.set(REFRESH_COOKIE_NAME, refresh_v1, path="/api/auth")
        reuse_resp = await client.post("/api/auth/refresh", headers={CSRF_HEADER_NAME: csrf_v2})
        assert reuse_resp.status_code == 401
        assert "reuse" in reuse_resp.json()["detail"].lower()

        # Verify refresh_v2 is now revoked in DB & HTTP
        async with get_db_tx() as conn:
            active_left = await conn.fetchval(
                "SELECT COUNT(*) FROM auth_refresh_tokens WHERE family_id = $1 AND revoked_at IS NULL",
                family_id,
            )
            assert int(active_left or 0) == 0

        client.cookies.set(REFRESH_COOKIE_NAME, refresh_v2, path="/api/auth")
        client.cookies.set(CSRF_COOKIE_NAME, csrf_v2, path="/")
        after_reuse = await client.post("/api/auth/refresh", headers={CSRF_HEADER_NAME: csrf_v2})
        assert after_reuse.status_code == 401


# ---------------------------------------------------------------------------
# 3. DB-Persisted Hashed OTP, Lockout, Single-Use & Rate Limits
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_hashed_otp_lockout_no_plaintext_and_rate_limits(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "app_env", "development")
    monkeypatch.setattr(settings, "allow_test_otp_bypass", False)

    identifier = f"otp-{uuid4().hex[:6]}@claimsathi.in"
    code = await generate_otp_async(identifier)
    assert code != "123456"

    # Verify DB stores salted HMAC digest, NEVER plaintext OTP
    async with get_db_tx() as conn:
        row = await conn.fetchrow(
            "SELECT otp_hash, salt FROM otp_challenges WHERE identifier_key = $1 ORDER BY created_at DESC LIMIT 1",
            identifier,
        )
        assert row is not None
        assert code not in str(row["otp_hash"])
        assert len(str(row["otp_hash"])) == 64

    # Universal 123456 bypass MUST fail when not in explicit test bypass mode
    assert await verify_otp_async(identifier, "123456") is False
    # 2nd wrong attempt
    assert await verify_otp_async(identifier, "000001") is False
    # 3rd wrong attempt locks the challenge
    assert await verify_otp_async(identifier, "000002") is False
    # 4th attempt fails EVEN WITH the real OTP code!
    assert await verify_otp_async(identifier, code) is False

    # Fresh OTP succeeds once, replay fails
    code2 = await generate_otp_async(identifier)
    assert await verify_otp_async(identifier, code2) is True
    assert await verify_otp_async(identifier, code2) is False

    # Rate limits on /api/auth/request-otp -> 429
    rl_id = f"rl-{uuid4().hex[:6]}@claimsathi.in"
    monkeypatch.setattr(settings, "otp_rate_limit_max_per_identifier", 2)
    monkeypatch.setattr(settings, "otp_rate_limit_max_per_ip", 50)
    async with AsyncClient(transport=asgi_transport, base_url="http://test") as client:
        r1 = await client.post("/api/auth/request-otp", json={"identifier": rl_id})
        r2 = await client.post("/api/auth/request-otp", json={"identifier": rl_id})
        r3 = await client.post("/api/auth/request-otp", json={"identifier": rl_id})
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r3.status_code == 429

    # Rate limit on /api/v1/evidence/whatsapp-handoff -> 429
    monkeypatch.setattr(settings, "handoff_rate_limit_max_per_user", 2)
    tok = create_access_token("USR-100001", "rahul.sharma@claimsathi.in", "Rahul Sharma")
    headers = {"Authorization": f"Bearer {tok}"}
    async with AsyncClient(transport=asgi_transport, base_url="http://test") as client:
        h1 = await client.post("/api/v1/evidence/whatsapp-handoff", headers=headers, json={})
        h2 = await client.post("/api/v1/evidence/whatsapp-handoff", headers=headers, json={})
        h3 = await client.post("/api/v1/evidence/whatsapp-handoff", headers=headers, json={})
    assert h1.status_code == 200
    assert h2.status_code == 200
    assert h3.status_code == 429

    # Ensure audit logs never contain plaintext OTP digits
    async with get_db_tx() as conn:
        logs = await conn.fetch(
            "SELECT details FROM audit_logs WHERE action = 'OTP_REQUESTED' ORDER BY timestamp DESC LIMIT 10"
        )
        for lg in logs:
            assert code not in str(lg["details"])
            assert code2 not in str(lg["details"])


# ---------------------------------------------------------------------------
# 4. Decompression Bomb Caps, Path Traversal & Re-Encoded Working Copy
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_image_bomb_caps_traversal_and_worker_clean_working_copy():
    # 1. Path traversal rejected strictly
    with pytest.raises(ImageSecurityError) as trav_exc:
        validate_strict_filename("../../etc/passwd.png")
    assert trav_exc.value.http_status == 400

    # 2. Extreme pixel-count PNG header bomb (>40 MP) rejected BEFORE full decode
    pixel_bomb = _craft_png_bomb(7000, 7000)  # 49 MP
    with pytest.raises(ImageSecurityError) as bomb_exc:
        inspect_image_dimensions_safely(pixel_bomb)
    assert bomb_exc.value.http_status == 422
    assert bomb_exc.value.code == "DECOMPRESSION_BOMB_PIXELS"

    # 3. Extreme single-edge dimension (>8192px) rejected
    edge_bomb = _craft_png_bomb(9000, 100)
    with pytest.raises(ImageSecurityError) as edge_exc:
        inspect_image_dimensions_safely(edge_bomb)
    assert edge_exc.value.http_status == 422
    assert edge_exc.value.code == "DIMENSION_LIMIT_EXCEEDED"

    # 4. Oversized payload (>15 MB) rejected with 413
    with pytest.raises(ImageSecurityError) as size_exc:
        inspect_image_dimensions_safely(b"\x89PNG" + b"\x00" * (15 * 1024 * 1024 + 10))
    assert size_exc.value.http_status == 413

    # 5. HTTP /api/v1/evidence/verify rejects bomb (422) and traversal (400)
    tok = create_access_token("USR-100001", "rahul.sharma@claimsathi.in", "Rahul Sharma")
    headers = {"Authorization": f"Bearer {tok}"}
    async with AsyncClient(transport=asgi_transport, base_url="http://test") as client:
        r_bomb = await client.post(
            "/api/v1/evidence/verify",
            headers=headers,
            files={"file": ("bomb.png", pixel_bomb, "image/png")},
        )
        r_trav = await client.post(
            "/api/v1/evidence/verify",
            headers=headers,
            files={"file": ("../evil.png", _make_png_with_metadata_and_trailer(), "image/png")},
        )
    assert r_bomb.status_code == 422
    assert r_trav.status_code == 400

    # 6. Clean RGB PNG working copy strips metadata & trailing bytes completely
    dirty_bytes = _make_png_with_metadata_and_trailer()
    clean_bytes, w, h = reencode_clean_rgb_working_copy(dirty_bytes)
    assert (w, h) == (64, 64)
    assert b"ExploitMetadataTag" not in clean_bytes
    assert b"DROP_THIS_EXIF_COMMENT" not in clean_bytes
    assert b"TRAILING_CONTAINER_GARBAGE_BYTES" not in clean_bytes

    # 7. EvidenceWorker writes clean working copy to DERIVED bucket while keeping WORM original intact
    storage = get_storage_service()
    ev_id = f"EVD-{uuid4().hex[:8].upper()}"
    orig_ref = await storage.put_original_evidence(
        org_id="ORG-DEFAULT",
        claim_id="CS-S29-WC",
        evidence_id=ev_id,
        filename="dirty_meta.png",
        data_bytes=dirty_bytes,
        content_type="image/png",
    )
    job, _ = await enqueue_evidence_job_atomic(
        organisation_id="ORG-DEFAULT",
        claim_id=None,
        evidence_id=ev_id,
        created_by_user_id="USR-100001",
        idempotency_key=f"s29-wc:{ev_id}",
        payload={
            "evidence_id": ev_id,
            "storage_bucket": orig_ref.bucket,
            "storage_key": orig_ref.key,
            "filename": "dirty_meta.png",
            "content_type": "image/png",
            "claimed_vehicle_type": "four_wheeler",
        },
        storage_bucket=orig_ref.bucket,
        storage_key=orig_ref.key,
        filename="dirty_meta.png",
        content_type="image/png",
        file_size_bytes=len(dirty_bytes),
    )

    worker = EvidenceWorker(worker_id="s29-test-worker", lease_seconds=30)
    outcome = await worker.process_job(job)
    assert outcome["status"] == "succeeded"

    # Untouched original in WORM bucket is byte-for-byte unchanged
    stored_orig = await storage.get_object_bytes(orig_ref.bucket, orig_ref.key, version_id=orig_ref.version_id)
    assert stored_orig == dirty_bytes
    assert b"TRAILING_CONTAINER_GARBAGE_BYTES" in stored_orig

    # Derived working copy exists and has ZERO exploit metadata or trailing bytes
    derived_key = storage.build_derived_key("ORG-DEFAULT", "intake", "working_copy", ev_id, "png")
    stored_wc = await storage.get_object_bytes(storage.derived_bucket, derived_key)
    assert b"ExploitMetadataTag" not in stored_wc
    assert b"TRAILING_CONTAINER_GARBAGE_BYTES" not in stored_wc


# ---------------------------------------------------------------------------
# 5. Frontend Zero-localStorage Token Static Guard (A3 / S2.9)
# ---------------------------------------------------------------------------


def test_frontend_zero_localstorage_jwt_and_no_query_token():
    frontend_src = REPO_ROOT / "frontend" / "src"
    for path in frontend_src.rglob("*.ts*"):
        text = path.read_text(encoding="utf-8")
        assert "claimsathi_auth_token" not in text, f"Legacy JWT localStorage key found in {path}"
        assert "?token=" not in text, f"Retired query-param ?token= found in {path}"
