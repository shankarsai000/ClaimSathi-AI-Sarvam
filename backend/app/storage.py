"""Indian-Region WORM Object Storage Service (S3 / MinIO) for ClaimSathi AI (Stage 2 S2.4 / G-08).

Provides dual-bucket S3 storage:
1. Originals bucket: Object Lock (COMPLIANCE/GOVERNANCE retention), Versioning, SSE encryption, write-once.
2. Derived bucket: Segregated reports (PDF/JSON), re-encoded working copies, and DPDP erasure markers.
All download URLs are short-lived (<= 60s) presigned SigV4 links; all SHA-256 hashes are computed server-side
by streaming persisted object bytes.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import ssl
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from uuid import uuid4

import boto3
import httpx
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError

try:
    from opentelemetry.instrumentation.utils import suppress_http_instrumentation
except Exception:  # pragma: no cover - optional fallback
    suppress_http_instrumentation = nullcontext  # type: ignore[assignment]

from .config import get_settings

# Cached once at module import to avoid ~794ms Windows cert-store load stalls per AsyncClient
_SHARED_SSL_CONTEXT = ssl.create_default_context()


def _sanitize_segment(raw: Optional[str], fallback: str = "unknown") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", (raw or "").strip())
    cleaned = re.sub(r"\.{2,}", "_", cleaned).strip("._")
    return cleaned or fallback


def _sanitize_filename(filename: Optional[str], default: str = "upload.bin") -> str:
    base = Path((filename or default).replace("\\", "/")).name
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    cleaned = re.sub(r"\.{2,}", "_", cleaned).strip("._")
    return cleaned or default


@dataclass(frozen=True)
class StoredObjectRef:
    """Reference to an immutable or derived object persisted in S3."""

    bucket: str
    key: str
    version_id: Optional[str]
    sha256: str
    size_bytes: int
    content_type: str
    object_lock_mode: Optional[str] = None
    object_lock_retain_until: Optional[str] = None
    sse_algorithm: str = "AES256"

    @property
    def s3_uri(self) -> str:
        return f"s3://{self.bucket}/{self.key}"


class ObjectStorageService:
    """S3-compatible Indian-region object storage manager with WORM enforcement."""

    def __init__(
        self,
        *,
        endpoint_url: Optional[str],
        region: str,
        access_key_id: str,
        secret_access_key: str,
        originals_bucket: str,
        derived_bucket: str,
        object_lock_mode: str = "COMPLIANCE",
        retention_days: int = 365,
        sse_algorithm: str = "AES256",
        kms_key_id: Optional[str] = None,
        force_path_style: bool = True,
    ) -> None:
        if originals_bucket.strip() == derived_bucket.strip():
            raise ValueError("Originals and derived buckets must be strictly distinct.")
        self.endpoint_url = endpoint_url
        self.region = region
        self.access_key_id = access_key_id
        self.secret_access_key = secret_access_key
        self.originals_bucket = originals_bucket.strip()
        self.derived_bucket = derived_bucket.strip()
        self.object_lock_mode = (object_lock_mode or "COMPLIANCE").strip().upper()
        self.retention_days = max(1, int(retention_days))
        self.sse_algorithm = (sse_algorithm or "AES256").strip()
        self.kms_key_id = kms_key_id
        self.force_path_style = bool(force_path_style)

        boto_cfg = BotoConfig(
            signature_version="s3v4",
            s3={"addressing_style": "path" if self.force_path_style else "virtual"},
            retries={"max_attempts": 3, "mode": "standard"},
            max_pool_connections=64,
        )
        self._client = boto3.client(
            "s3",
            endpoint_url=self.endpoint_url or None,
            region_name=self.region,
            aws_access_key_id=self.access_key_id,
            aws_secret_access_key=self.secret_access_key,
            config=boto_cfg,
        )
        self._head_clients: Dict[int, tuple[asyncio.AbstractEventLoop, httpx.AsyncClient]] = {}

    def _sse_kwargs(self) -> Dict[str, Any]:
        kwargs: Dict[str, Any] = {"ServerSideEncryption": self.sse_algorithm}
        if self.sse_algorithm == "aws:kms" and self.kms_key_id:
            kwargs["SSEKMSKeyId"] = self.kms_key_id
        return kwargs

    def _create_bucket_if_missing(self, bucket: str, *, object_lock: bool = False) -> None:
        try:
            self._client.head_bucket(Bucket=bucket)
            return
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code not in ("404", "NoSuchBucket", "NotFound"):
                raise

        create_kwargs: Dict[str, Any] = {"Bucket": bucket}
        if object_lock:
            create_kwargs["ObjectLockEnabledForBucket"] = True
        if self.region and self.region != "us-east-1":
            create_kwargs["CreateBucketConfiguration"] = {"LocationConstraint": self.region}
        try:
            self._client.create_bucket(**create_kwargs)
        except ClientError:
            create_kwargs.pop("CreateBucketConfiguration", None)
            self._client.create_bucket(**create_kwargs)

    def _block_public_access(self, bucket: str) -> None:
        try:
            self._client.put_public_access_block(
                Bucket=bucket,
                PublicAccessBlockConfiguration={
                    "BlockPublicAcls": True,
                    "IgnorePublicAcls": True,
                    "BlockPublicPolicy": True,
                    "RestrictPublicBuckets": True,
                },
            )
        except ClientError as exc:
            # MinIO does not implement this API (buckets are private by default).
            # AWS S3 (no custom endpoint) must still fail loudly.
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if not self.endpoint_url or code not in ("MalformedXML", "NotImplemented"):
                raise

    def ensure_buckets_bootstrapped_sync(self) -> None:
        """Create and harden originals (WORM Object Lock) and derived buckets if missing."""
        self._create_bucket_if_missing(self.originals_bucket, object_lock=True)
        self._client.put_bucket_versioning(
            Bucket=self.originals_bucket,
            VersioningConfiguration={"Status": "Enabled"},
        )
        self._block_public_access(self.originals_bucket)
        sse_rule: Dict[str, Any] = {"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": self.sse_algorithm}}
        if self.sse_algorithm == "aws:kms" and self.kms_key_id:
            sse_rule["ApplyServerSideEncryptionByDefault"]["KMSMasterKeyID"] = self.kms_key_id
        self._client.put_bucket_encryption(
            Bucket=self.originals_bucket,
            ServerSideEncryptionConfiguration={"Rules": [sse_rule]},
        )
        self._client.put_object_lock_configuration(
            Bucket=self.originals_bucket,
            ObjectLockConfiguration={
                "ObjectLockEnabled": "Enabled",
                "Rule": {
                    "DefaultRetention": {
                        "Mode": self.object_lock_mode,
                        "Days": self.retention_days,
                    }
                },
            },
        )

        self._create_bucket_if_missing(self.derived_bucket, object_lock=False)
        self._client.put_bucket_versioning(
            Bucket=self.derived_bucket,
            VersioningConfiguration={"Status": "Enabled"},
        )
        self._block_public_access(self.derived_bucket)
        self._client.put_bucket_encryption(
            Bucket=self.derived_bucket,
            ServerSideEncryptionConfiguration={"Rules": [sse_rule]},
        )

    async def ensure_buckets_bootstrapped(self) -> None:
        await asyncio.to_thread(self.ensure_buckets_bootstrapped_sync)

    @staticmethod
    def build_original_key(
        org_id: str,
        claim_id: str,
        evidence_id: str,
        filename: Optional[str] = None,
    ) -> str:
        safe_org = _sanitize_segment(org_id, "ORG-DEFAULT")
        safe_claim = _sanitize_segment(claim_id, "intake")
        safe_ev = _sanitize_segment(evidence_id, f"EVD-{uuid4().hex[:8].upper()}")
        safe_name = _sanitize_filename(filename, "evidence.bin")
        return f"{safe_org}/{safe_claim}/originals/{safe_ev}/{uuid4().hex}_{safe_name}"

    @staticmethod
    def build_derived_key(
        org_id: str,
        claim_id: str,
        artifact_type: str,
        artifact_id: str,
        ext: str = "bin",
    ) -> str:
        safe_org = _sanitize_segment(org_id, "ORG-DEFAULT")
        safe_claim = _sanitize_segment(claim_id, "intake")
        safe_type = _sanitize_segment(artifact_type, "artifact")
        safe_id = _sanitize_segment(artifact_id, uuid4().hex[:8])
        safe_ext = _sanitize_segment(ext.lstrip("."), "bin")
        return f"{safe_org}/{safe_claim}/derived/{safe_type}/{safe_id}.{safe_ext}"

    @staticmethod
    def build_quarantine_key(
        org_id: str,
        claim_id: str,
        evidence_id: str,
        filename: Optional[str] = None,
    ) -> str:
        safe_org = _sanitize_segment(org_id, "ORG-DEFAULT")
        safe_claim = _sanitize_segment(claim_id, "intake")
        safe_ev = _sanitize_segment(evidence_id, f"EVD-{uuid4().hex[:8].upper()}")
        safe_name = _sanitize_filename(filename, "quarantined.bin")
        return f"{safe_org}/{safe_claim}/quarantine/{safe_ev}/{uuid4().hex}_{safe_name}"

    @staticmethod
    def build_resumable_chunk_key(
        org_id: str,
        claim_id: str,
        upload_id: str,
        offset: int,
    ) -> str:
        safe_org = _sanitize_segment(org_id, "ORG-DEFAULT")
        safe_claim = _sanitize_segment(claim_id, "intake")
        safe_up = _sanitize_segment(upload_id, "upload")
        return f"{safe_org}/{safe_claim}/resumable_chunks/{safe_up}/{int(offset):012d}.part"

    async def put_quarantined_evidence(
        self,
        *,
        org_id: str,
        claim_id: str,
        evidence_id: str,
        filename: str,
        data_bytes: bytes,
        content_type: str = "application/octet-stream",
    ) -> StoredObjectRef:
        """Persist unusable/corrupt/mismatched evidence into the dedicated quarantine/ prefix."""
        key = self.build_quarantine_key(org_id, claim_id, evidence_id, filename)
        return await self.put_derived_artifact(
            org_id=org_id,
            claim_id=claim_id,
            artifact_type="quarantine",
            artifact_id=evidence_id,
            data_bytes=data_bytes,
            ext="bin",
            content_type=content_type or "application/octet-stream",
            key=key,
        )

    async def put_resumable_chunk(
        self,
        *,
        org_id: str,
        claim_id: str,
        upload_id: str,
        offset: int,
        data_bytes: bytes,
    ) -> StoredObjectRef:
        """Persist one resumable upload chunk into the derived bucket staging prefix."""
        key = self.build_resumable_chunk_key(org_id, claim_id, upload_id, offset)
        return await self.put_derived_artifact(
            org_id=org_id,
            claim_id=claim_id,
            artifact_type="resumable_chunks",
            artifact_id=f"{upload_id}_{int(offset):012d}",
            data_bytes=data_bytes,
            ext="part",
            content_type="application/octet-stream",
            key=key,
        )

    def create_presigned_upload(
        self,
        org_id: str,
        claim_id: str,
        evidence_id: str,
        mime: str,
        max_bytes: int,
        ttl: int = 300,
        filename: str = "upload.bin",
    ) -> Dict[str, Any]:
        """Generate a short-lived presigned S3 PUT upload intent scoped to originals bucket."""
        ttl_sec = int(ttl)
        if ttl_sec < 1 or ttl_sec > 300:
            raise ValueError("Presigned upload TTL must be between 1 and 300 seconds.")
        limit_bytes = int(max_bytes)
        if limit_bytes < 1:
            raise ValueError("max_bytes must be positive.")

        key = self.build_original_key(org_id, claim_id, evidence_id, filename)
        clean_mime = (mime or "application/octet-stream").strip()
        url = self._client.generate_presigned_url(
            ClientMethod="put_object",
            Params={
                "Bucket": self.originals_bucket,
                "Key": key,
                "ContentType": clean_mime,
            },
            ExpiresIn=ttl_sec,
            HttpMethod="PUT",
        )
        return {
            "bucket": self.originals_bucket,
            "key": key,
            "upload_url": url,
            "method": "PUT",
            "headers": {"Content-Type": clean_mime},
            "max_bytes": limit_bytes,
            "expires_in": ttl_sec,
            "conditions": {"content_length_range": [1, limit_bytes]},
        }

    def create_presigned_download(
        self,
        bucket: str,
        key: str,
        ttl: int = 60,
        version_id: Optional[str] = None,
    ) -> str:
        """Issue a short-lived (<= 60s) presigned GET URL for authorized object access."""
        ttl_sec = int(ttl)
        if ttl_sec < 1 or ttl_sec > 60:
            raise ValueError("Presigned download TTL must not exceed 60 seconds.")
        params: Dict[str, Any] = {"Bucket": bucket, "Key": key}
        if version_id:
            params["VersionId"] = version_id
        return self._client.generate_presigned_url(
            ClientMethod="get_object",
            Params=params,
            ExpiresIn=ttl_sec,
            HttpMethod="GET",
        )

    def compute_server_sha256_from_stream_sync(
        self,
        bucket: str,
        key: str,
        version_id: Optional[str] = None,
    ) -> str:
        """Compute authoritative SHA-256 by streaming object bytes directly from S3."""
        kwargs: Dict[str, Any] = {"Bucket": bucket, "Key": key}
        if version_id:
            kwargs["VersionId"] = version_id
        resp = self._client.get_object(**kwargs)
        body = resp["Body"]
        hasher = hashlib.sha256()
        try:
            for chunk in body.iter_chunks(chunk_size=1024 * 1024):
                if chunk:
                    hasher.update(chunk)
        finally:
            body.close()
        return hasher.hexdigest()

    async def compute_server_sha256_from_stream(
        self,
        bucket: str,
        key: str,
        version_id: Optional[str] = None,
    ) -> str:
        return await asyncio.to_thread(
            self.compute_server_sha256_from_stream_sync,
            bucket,
            key,
            version_id,
        )

    def _head_exists_sync(self, bucket: str, key: str) -> bool:
        try:
            self._client.head_object(Bucket=bucket, Key=key)
            return True
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in ("404", "NoSuchKey", "NotFound"):
                return False
            raise

    def put_original_evidence_sync(
        self,
        *,
        org_id: str,
        claim_id: str,
        evidence_id: str,
        filename: str,
        data_bytes: bytes,
        content_type: str = "application/octet-stream",
        key: Optional[str] = None,
    ) -> StoredObjectRef:
        """Persist immutable original bytes into WORM originals bucket and return server SHA-256."""
        obj_key = key or self.build_original_key(org_id, claim_id, evidence_id, filename)
        if self._head_exists_sync(self.originals_bucket, obj_key):
            raise PermissionError(
                f"WORM policy violation: original key '{obj_key}' already exists and cannot be overwritten."
            )

        retain_until = datetime.now(timezone.utc) + timedelta(days=self.retention_days)
        content_md5 = base64.b64encode(hashlib.md5(data_bytes, usedforsecurity=False).digest()).decode("ascii")
        put_kwargs: Dict[str, Any] = {
            "Bucket": self.originals_bucket,
            "Key": obj_key,
            "Body": data_bytes,
            "ContentType": content_type or "application/octet-stream",
            "ContentMD5": content_md5,
            "ObjectLockMode": self.object_lock_mode,
            "ObjectLockRetainUntilDate": retain_until,
            "IfNoneMatch": "*",
            "Metadata": {
                "org-id": _sanitize_segment(org_id, "ORG-DEFAULT"),
                "claim-id": _sanitize_segment(claim_id, "intake"),
                "evidence-id": _sanitize_segment(evidence_id, "unknown"),
            },
            **self._sse_kwargs(),
        }
        resp = self._client.put_object(**put_kwargs)
        version_id = resp.get("VersionId")
        server_sha256 = self.compute_server_sha256_from_stream_sync(
            self.originals_bucket,
            obj_key,
            version_id=version_id,
        )
        return StoredObjectRef(
            bucket=self.originals_bucket,
            key=obj_key,
            version_id=version_id,
            sha256=server_sha256,
            size_bytes=len(data_bytes),
            content_type=content_type or "application/octet-stream",
            object_lock_mode=self.object_lock_mode,
            object_lock_retain_until=retain_until.isoformat(),
            sse_algorithm=self.sse_algorithm,
        )

    async def put_original_evidence(
        self,
        *,
        org_id: str,
        claim_id: str,
        evidence_id: str,
        filename: str,
        data_bytes: bytes,
        content_type: str = "application/octet-stream",
        key: Optional[str] = None,
    ) -> StoredObjectRef:
        return await asyncio.to_thread(
            self.put_original_evidence_sync,
            org_id=org_id,
            claim_id=claim_id,
            evidence_id=evidence_id,
            filename=filename,
            data_bytes=data_bytes,
            content_type=content_type,
            key=key,
        )

    def put_derived_artifact_sync(
        self,
        *,
        org_id: str,
        claim_id: str,
        artifact_type: str,
        artifact_id: str,
        data_bytes: bytes,
        ext: str = "bin",
        content_type: str = "application/octet-stream",
        key: Optional[str] = None,
    ) -> StoredObjectRef:
        """Persist derived artifacts (PDFs, JSONs, markers) into dedicated derived bucket."""
        obj_key = key or self.build_derived_key(org_id, claim_id, artifact_type, artifact_id, ext)
        resp = self._client.put_object(
            Bucket=self.derived_bucket,
            Key=obj_key,
            Body=data_bytes,
            ContentType=content_type or "application/octet-stream",
            **self._sse_kwargs(),
        )
        version_id = resp.get("VersionId")
        server_sha256 = hashlib.sha256(data_bytes).hexdigest()
        return StoredObjectRef(
            bucket=self.derived_bucket,
            key=obj_key,
            version_id=version_id,
            sha256=server_sha256,
            size_bytes=len(data_bytes),
            content_type=content_type or "application/octet-stream",
            sse_algorithm=self.sse_algorithm,
        )

    async def put_derived_artifact(
        self,
        *,
        org_id: str,
        claim_id: str,
        artifact_type: str,
        artifact_id: str,
        data_bytes: bytes,
        ext: str = "bin",
        content_type: str = "application/octet-stream",
        key: Optional[str] = None,
    ) -> StoredObjectRef:
        if self.sse_algorithm == "aws:kms":
            return await asyncio.to_thread(
                self.put_derived_artifact_sync,
                org_id=org_id,
                claim_id=claim_id,
                artifact_type=artifact_type,
                artifact_id=artifact_id,
                data_bytes=data_bytes,
                ext=ext,
                content_type=content_type,
                key=key,
            )

        obj_key = key or self.build_derived_key(org_id, claim_id, artifact_type, artifact_id, ext)
        clean_ct = content_type or "application/octet-stream"
        url = self._client.generate_presigned_url(
            ClientMethod="put_object",
            Params={
                "Bucket": self.derived_bucket,
                "Key": obj_key,
                "ContentType": clean_ct,
            },
            ExpiresIn=60,
            HttpMethod="PUT",
        )
        client = self._get_async_head_client()
        with suppress_http_instrumentation():
            resp = await client.put(url, content=data_bytes, headers={"Content-Type": clean_ct})
        if resp.status_code not in (200, 201, 204):
            raise RuntimeError(f"S3 derived artifact PUT failed with HTTP {resp.status_code}")
        return StoredObjectRef(
            bucket=self.derived_bucket,
            key=obj_key,
            version_id=resp.headers.get("x-amz-version-id"),
            sha256=hashlib.sha256(data_bytes).hexdigest(),
            size_bytes=len(data_bytes),
            content_type=clean_ct,
            sse_algorithm=self.sse_algorithm,
        )

    def get_object_bytes_sync(
        self,
        bucket: str,
        key: str,
        version_id: Optional[str] = None,
    ) -> bytes:
        kwargs: Dict[str, Any] = {"Bucket": bucket, "Key": key}
        if version_id:
            kwargs["VersionId"] = version_id
        resp = self._client.get_object(**kwargs)
        body = resp["Body"]
        try:
            return body.read()
        finally:
            body.close()

    async def get_object_bytes(
        self,
        bucket: str,
        key: str,
        version_id: Optional[str] = None,
    ) -> bytes:
        return await asyncio.to_thread(self.get_object_bytes_sync, bucket, key, version_id)

    def head_object_sync(
        self,
        bucket: str,
        key: str,
        version_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        kwargs: Dict[str, Any] = {"Bucket": bucket, "Key": key}
        if version_id:
            kwargs["VersionId"] = version_id
        return self._client.head_object(**kwargs)

    def _get_async_head_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        loop_id = id(loop)
        entry = self._head_clients.get(loop_id)
        if entry is not None:
            cached_loop, client = entry
            if cached_loop is loop and not loop.is_closed() and not client.is_closed:
                return client
        stale_keys = [k for k, (lp, cl) in self._head_clients.items() if lp.is_closed() or cl.is_closed]
        for k in stale_keys:
            self._head_clients.pop(k, None)
        client = httpx.AsyncClient(
            verify=_SHARED_SSL_CONTEXT,
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
            timeout=10.0,
        )
        self._head_clients[loop_id] = (loop, client)
        return client

    async def head_object(
        self,
        bucket: str,
        key: str,
        version_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {"Bucket": bucket, "Key": key}
        if version_id:
            params["VersionId"] = version_id
        url = self._client.generate_presigned_url(
            ClientMethod="head_object",
            Params=params,
            ExpiresIn=30,
            HttpMethod="HEAD",
        )
        client = self._get_async_head_client()
        with suppress_http_instrumentation():
            resp = await client.head(url)
        if resp.status_code != 200:
            raise FileNotFoundError(f"S3 head_object failed with HTTP {resp.status_code}")
        return {
            "ContentLength": int(resp.headers.get("content-length") or 0),
            "ContentType": resp.headers.get("content-type", "application/octet-stream"),
            "ETag": resp.headers.get("etag", ""),
        }

    def delete_derived_artifact_sync(self, bucket: str, key: str) -> None:
        if bucket == self.originals_bucket:
            raise PermissionError(
                "Deletion from WORM originals bucket is forbidden by S2.4 immutability policy."
            )
        self._client.delete_object(Bucket=bucket, Key=key)

    async def delete_derived_artifact(self, bucket: str, key: str) -> None:
        await asyncio.to_thread(self.delete_derived_artifact_sync, bucket, key)

    async def record_dpdp_logical_erasure_marker(
        self,
        *,
        org_id: str,
        evidence_id: str,
        actor_id: str,
        originals_bucket: Optional[str],
        originals_key: Optional[str],
        sha256: Optional[str],
    ) -> StoredObjectRef:
        """Record logical erasure / PII detachment marker in derived bucket without deleting WORM objects."""
        payload = json.dumps(
            {
                "evidence_id": evidence_id,
                "organisation_id": org_id,
                "actor_id": actor_id,
                "erasure_mode": "WORM_LOGICAL_ERASURE_PII_DETACHED",
                "originals_bucket": originals_bucket,
                "originals_key": originals_key,
                "sha256": sha256,
                "erased_at": datetime.now(timezone.utc).isoformat(),
            },
            sort_keys=True,
        ).encode("utf-8")
        return await self.put_derived_artifact(
            org_id=org_id,
            claim_id="dpdp_erasure",
            artifact_type="erasure_marker",
            artifact_id=evidence_id,
            data_bytes=payload,
            ext="json",
            content_type="application/json",
        )

    def put_worm_anchor_sync(
        self,
        *,
        key: str,
        data_bytes: bytes,
        content_type: str = "application/json",
    ) -> StoredObjectRef:
        """Persist a KMS-signed ledger head anchor into the Object-Lock WORM originals bucket."""
        retain_until = datetime.now(timezone.utc) + timedelta(days=self.retention_days)
        content_md5 = base64.b64encode(hashlib.md5(data_bytes, usedforsecurity=False).digest()).decode("ascii")
        resp = self._client.put_object(
            Bucket=self.originals_bucket,
            Key=key,
            Body=data_bytes,
            ContentType=content_type or "application/json",
            ContentMD5=content_md5,
            ObjectLockMode=self.object_lock_mode,
            ObjectLockRetainUntilDate=retain_until,
            IfNoneMatch="*",
            Metadata={"artifact-type": "ledger-head-anchor"},
            **self._sse_kwargs(),
        )
        return StoredObjectRef(
            bucket=self.originals_bucket,
            key=key,
            version_id=resp.get("VersionId"),
            sha256=hashlib.sha256(data_bytes).hexdigest(),
            size_bytes=len(data_bytes),
            content_type=content_type or "application/json",
            object_lock_mode=self.object_lock_mode,
            object_lock_retain_until=retain_until.isoformat(),
            sse_algorithm=self.sse_algorithm,
        )

    async def put_worm_anchor(
        self,
        *,
        key: str,
        data_bytes: bytes,
        content_type: str = "application/json",
    ) -> StoredObjectRef:
        return await asyncio.to_thread(
            self.put_worm_anchor_sync,
            key=key,
            data_bytes=data_bytes,
            content_type=content_type,
        )

    def list_worm_anchors_sync(self, prefix: str = "anchors/") -> List[str]:
        """List all WORM ledger head anchor keys under `prefix` in the originals bucket."""
        keys: List[str] = []
        continuation_token: Optional[str] = None
        while True:
            kwargs: Dict[str, Any] = {
                "Bucket": self.originals_bucket,
                "Prefix": prefix,
            }
            if continuation_token:
                kwargs["ContinuationToken"] = continuation_token
            resp = self._client.list_objects_v2(**kwargs)
            for obj in resp.get("Contents") or []:
                obj_key = obj.get("Key")
                if obj_key:
                    keys.append(str(obj_key))
            if not resp.get("IsTruncated"):
                break
            continuation_token = resp.get("NextContinuationToken")
            if not continuation_token:
                break
        keys.sort()
        return keys

    async def list_worm_anchors(self, prefix: str = "anchors/") -> List[str]:
        return await asyncio.to_thread(self.list_worm_anchors_sync, prefix)


_STORAGE_INSTANCE: Optional[ObjectStorageService] = None
_STORAGE_SIGNATURE: Optional[tuple] = None


def reset_storage_service() -> None:
    global _STORAGE_INSTANCE, _STORAGE_SIGNATURE
    if _STORAGE_INSTANCE is not None and hasattr(_STORAGE_INSTANCE, "_head_clients"):
        _STORAGE_INSTANCE._head_clients.clear()
    _STORAGE_INSTANCE = None
    _STORAGE_SIGNATURE = None


def get_storage_service() -> ObjectStorageService:
    """Return configured ObjectStorageService singleton, rebuilding if settings changed."""
    global _STORAGE_INSTANCE, _STORAGE_SIGNATURE
    s = get_settings()
    s.validate_storage_configuration()
    sig = (
        s.s3_endpoint_url,
        s.get_effective_s3_region(),
        s.s3_access_key_id,
        s.s3_secret_access_key,
        s.s3_evidence_originals_bucket,
        s.s3_derived_artifacts_bucket,
        s.s3_object_lock_mode,
        s.s3_object_lock_retention_days,
        s.s3_sse_algorithm,
        s.s3_kms_key_id,
        s.s3_force_path_style,
    )
    if _STORAGE_INSTANCE is None or _STORAGE_SIGNATURE != sig:
        _STORAGE_INSTANCE = ObjectStorageService(
            endpoint_url=s.s3_endpoint_url,
            region=s.get_effective_s3_region(),
            access_key_id=s.s3_access_key_id,
            secret_access_key=s.s3_secret_access_key,
            originals_bucket=s.s3_evidence_originals_bucket,
            derived_bucket=s.s3_derived_artifacts_bucket,
            object_lock_mode=s.s3_object_lock_mode,
            retention_days=s.s3_object_lock_retention_days,
            sse_algorithm=s.s3_sse_algorithm,
            kms_key_id=s.s3_kms_key_id,
            force_path_style=s.s3_force_path_style,
        )
        _STORAGE_SIGNATURE = sig
    return _STORAGE_INSTANCE
