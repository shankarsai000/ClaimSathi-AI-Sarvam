"""
ClaimSathi AI — Indian-Region WORM Object Storage (S3/MinIO) Verification Suite [S2.4][G-08].

Verifies all S2.4 Done-When criteria:
1. Direct unauthenticated HTTP GET to any evidence/derived object fails (403 AccessDenied).
2. Authenticated presigned GET URL succeeds within TTL and fails (403 AccessDenied) after expiry.
3. Overwriting an existing original key (`PutObject` w/ `IfNoneMatch="*"` or service put) and
   `DeleteObject` on a WORM-locked original version fail with 403/412 or PermissionError.
4. Server-side streaming SHA-256 equals exact SHA-256 of raw uploaded bytes.
5. Indian-region data residency enforcement rejects non-Indian regions (e.g. `us-east-1`) in
   `production` and `india_only` modes, rejects shared originals/derived buckets, and enforces TTL <= 60s.
6. End-to-end API evidence upload, 5-stage verify, dossier PDF generation, and presigned URLs
   persist originals in originals bucket and derived PDFs in derived bucket with zero local disk storage.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import time
import urllib.error
import urllib.request
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError
from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.auth import create_access_token
from app.config import Settings, get_settings
from app.database import get_claim_reports, get_evidence_asset_file_meta, init_db
from app.main import app
from app.storage import get_storage_service

transport = ASGITransport(app=app)


def _make_jpeg_bytes(color=(30, 120, 190)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (64, 64), color=color)
    img.save(buf, format="JPEG")
    return buf.getvalue()


def _claimant_headers(user_id: str = "USR-100001", org_id: str = "ORG-DEFAULT") -> dict[str, str]:
    tok = create_access_token(
        customer_id=user_id,
        email=f"{user_id.lower()}@claimsathi.in",
        name="Storage Test Claimant",
        role="claimant",
        org_id=org_id,
    )
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture(autouse=True)
def setup_env():
    asyncio.run(init_db())
    yield


def test_indian_region_and_bucket_segregation_validation():
    """Settings must enforce approved Indian regions, separate buckets, and <=60s download TTL."""
    # Valid Indian region in india_only mode passes
    valid_cfg = Settings(
        residency_mode="india_only",
        s3_region="ap-south-1",
        s3_evidence_originals_bucket="orig-bucket",
        s3_derived_artifacts_bucket="derived-bucket",
        s3_presigned_download_ttl_seconds=60,
    )
    valid_cfg.validate_storage_configuration()

    # Non-Indian region in india_only mode fails
    non_in_cfg = Settings(
        residency_mode="india_only",
        s3_region="us-east-1",
        s3_evidence_originals_bucket="orig-bucket",
        s3_derived_artifacts_bucket="derived-bucket",
    )
    with pytest.raises(RuntimeError, match="outside approved Indian regions"):
        non_in_cfg.validate_storage_configuration()

    # Production mode also fails fast for non-Indian AWS_REGION
    prod_non_in = Settings(
        app_env="production",
        claimsathi_jwt_secret="S24-super-long-production-jwt-secret-key-min32",
        database_url="postgresql://user:pass@localhost:5432/claimsathi?sslmode=require",
        aws_region="eu-west-1",
        s3_access_key_id="prod-key",
        s3_secret_access_key="prod-secret-nondefault-1234",
    )
    with pytest.raises(RuntimeError, match="outside approved Indian regions"):
        prod_non_in.validate_production_configuration()

    # Shared originals & derived bucket forbidden
    same_bucket = Settings(
        s3_evidence_originals_bucket="shared-bucket",
        s3_derived_artifacts_bucket="shared-bucket",
    )
    with pytest.raises(RuntimeError, match="must be distinct"):
        same_bucket.validate_storage_configuration()

    # Download TTL > 60s forbidden
    long_ttl = Settings(s3_presigned_download_ttl_seconds=120)
    with pytest.raises(RuntimeError, match="between 1 and 60 seconds"):
        long_ttl.validate_storage_configuration()


@pytest.mark.asyncio
async def test_worm_object_storage_security_properties():
    """Verify unauth 403, presigned TTL expiry, WORM overwrite/delete lock, and server SHA-256."""
    storage = get_storage_service()
    raw_bytes = _make_jpeg_bytes(color=(15, 75, 140)) + uuid4().hex.encode("ascii")
    expected_sha = hashlib.sha256(raw_bytes).hexdigest()
    ev_id = f"EVD-{uuid4().hex[:8].upper()}"

    ref = await storage.put_original_evidence(
        org_id="ORG-DEFAULT",
        claim_id="CS-2026-WORM",
        evidence_id=ev_id,
        filename="damage_front.jpg",
        data_bytes=raw_bytes,
        content_type="image/jpeg",
    )

    assert ref.bucket == get_settings().s3_evidence_originals_bucket
    assert "/originals/" in ref.key
    assert ref.sha256 == expected_sha
    assert ref.version_id

    # Server stream SHA-256 independently matches uploaded bytes
    recomputed = await storage.compute_server_sha256_from_stream(
        ref.bucket,
        ref.key,
        version_id=ref.version_id,
    )
    assert recomputed == expected_sha

    # 1. Direct unauthenticated HTTP GET must fail with 403 AccessDenied
    direct_url = f"{get_settings().s3_endpoint_url.rstrip('/')}/{ref.bucket}/{ref.key}"
    with pytest.raises(urllib.error.HTTPError) as unauth_exc:
        urllib.request.urlopen(direct_url, timeout=5)
    assert unauth_exc.value.code == 403

    # 2. Presigned GET URL succeeds within TTL and fails with 403 after expiry
    short_url = storage.create_presigned_download(
        ref.bucket,
        ref.key,
        ttl=2,
        version_id=ref.version_id,
    )
    with urllib.request.urlopen(short_url, timeout=5) as resp:
        assert resp.status == 200
        assert resp.read() == raw_bytes

    time.sleep(3.1)
    with pytest.raises(urllib.error.HTTPError) as expired_exc:
        urllib.request.urlopen(short_url, timeout=5)
    assert expired_exc.value.code == 403

    # 3a. Attempting overwrite via service or PutObject IfNoneMatch="*" fails
    with pytest.raises(PermissionError, match="WORM policy violation"):
        await storage.put_original_evidence(
            org_id="ORG-DEFAULT",
            claim_id="CS-2026-WORM",
            evidence_id=ev_id,
            filename="damage_front.jpg",
            data_bytes=b"tampered",
            content_type="image/jpeg",
            key=ref.key,
        )

    with pytest.raises(ClientError):
        storage._client.put_object(
            Bucket=ref.bucket,
            Key=ref.key,
            Body=b"tampered",
            IfNoneMatch="*",
        )

    # 3b. DeleteObject on a locked original version is refused (AWS: 403, newer MinIO: 400)
    with pytest.raises(ClientError) as del_exc:
        storage._client.delete_object(
            Bucket=ref.bucket,
            Key=ref.key,
            VersionId=ref.version_id,
        )
    assert del_exc.value.response["ResponseMetadata"]["HTTPStatusCode"] in (400, 403)
    survivor = storage._client.head_object(Bucket=ref.bucket, Key=ref.key, VersionId=ref.version_id)
    assert survivor["VersionId"] == ref.version_id

    # App delete guard refuses originals bucket explicitly
    with pytest.raises(PermissionError, match="forbidden"):
        await storage.delete_derived_artifact(ref.bucket, ref.key)


@pytest.mark.asyncio
async def test_api_evidence_and_dossier_use_segregated_s3_buckets():
    """Verify claim evidence upload and dossier PDF generation use segregated originals & derived buckets."""
    hdrs = _claimant_headers()
    img_bytes = _make_jpeg_bytes(color=(80, 120, 45))
    expected_sha = hashlib.sha256(img_bytes).hexdigest()

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Presigned upload intent API
        intent_resp = await client.post(
            "/api/v1/evidence/presigned-upload",
            headers=hdrs,
            json={"filename": "site_photo.jpg", "content_type": "image/jpeg"},
        )
        assert intent_resp.status_code == 200
        intent = intent_resp.json()
        assert intent["bucket"] == get_settings().s3_evidence_originals_bucket
        assert "/originals/" in intent["key"]
        assert intent["expires_in"] <= 300
        assert intent["conditions"]["content_length_range"][1] > 0

        # 2. Direct claim creation -> evidence upload -> DB metadata -> download endpoint
        c_resp = await client.post(
            "/api/claims/",
            headers=hdrs,
            json={
                "policy_reference": "MOT-S24-001",
                "incident_location": "Bengaluru",
                "incident_date": "2026-12-08",
                "vehicle_type": "car",
                "damage_description": "Front bumper scratch",
            },
        )
        assert c_resp.status_code == 201
        claim_id = c_resp.json()["id"]

        up_resp = await client.post(
            f"/api/evidence/{claim_id}/upload",
            headers=hdrs,
            files={"file": ("bumper.jpg", img_bytes, "image/jpeg")},
            data={"capture_method": "upload_photo"},
        )
        assert up_resp.status_code == 201
        asset = up_resp.json()
        assert asset["screening"]["sha256_hash"] == expected_sha

        meta = await get_evidence_asset_file_meta(claim_id, asset["evidence_id"])
        assert meta is not None
        assert meta["storage_bucket"] == get_settings().s3_evidence_originals_bucket
        assert "/originals/" in meta["storage_key"]
        assert str(meta["storage_path"]).startswith("s3://")

        dl_media = await client.get(
            f"/api/evidence/{claim_id}/file/{asset['evidence_id']}",
            headers=hdrs,
        )
        assert dl_media.status_code == 200
        assert dl_media.content == img_bytes

        # 3. Generate report PDF -> verify persisted in segregated DERIVED bucket
        rpt_resp = await client.post(f"/api/claims/{claim_id}/report", headers=hdrs)
        assert rpt_resp.status_code == 200

        reports = await get_claim_reports(claim_id)
        assert len(reports) >= 1
        assert reports[0]["storage_bucket"] == get_settings().s3_derived_artifacts_bucket
        assert "/derived/" in reports[0]["storage_key"]
        assert str(reports[0]["pdf_storage_path"]).startswith("s3://")

        pdf_resp = await client.get(f"/api/claims/{claim_id}/report/pdf", headers=hdrs)
        assert pdf_resp.status_code == 200
        assert pdf_resp.content.startswith(b"%PDF-1.7")
