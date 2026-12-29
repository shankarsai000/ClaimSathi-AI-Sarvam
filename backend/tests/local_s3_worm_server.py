"""Pure-stdlib S3-compatible local HTTP server enforcing real SigV4 & Object Lock (WORM).

Used by pytest when no external MinIO container is running on TEST_S3_ENDPOINT_URL.
Enforces:
- Unauthenticated GET / HEAD / PUT / DELETE -> 403 AccessDenied
- AWS SigV4 Header & Presigned Query-String verification with real clock expiry -> 403 AccessDenied
- Bucket Versioning, SSE-AES256 headers, PublicAccessBlock, and Object Lock WORM protection:
  * If-None-Match: * overwrite attempt -> 412 PreconditionFailed
  * DeleteObject on locked original -> 403 AccessDenied (ObjectLockCompliance)
"""

from __future__ import annotations

import hashlib
import hmac
import re
import threading
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, quote, unquote, urlparse
from uuid import uuid4


def _sigv4_sign(secret_key: str, date_stamp: str, region: str, service: str, string_to_sign: str) -> str:
    k_date = hmac.new(("AWS4" + secret_key).encode("utf-8"), date_stamp.encode("utf-8"), hashlib.sha256).digest()
    k_region = hmac.new(k_date, region.encode("utf-8"), hashlib.sha256).digest()
    k_service = hmac.new(k_region, service.encode("utf-8"), hashlib.sha256).digest()
    k_signing = hmac.new(k_service, b"aws4_request", hashlib.sha256).digest()
    return hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()


def _s3_quote(val: str, safe: str = "/") -> str:
    return quote(val, safe=safe)


def _xml_error(code: str, message: str, resource: str = "") -> bytes:
    root = ET.Element("Error")
    ET.SubElement(root, "Code").text = code
    ET.SubElement(root, "Message").text = message
    ET.SubElement(root, "Resource").text = resource
    ET.SubElement(root, "RequestId").text = uuid4().hex
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


@dataclass
class _StoredVersion:
    version_id: str
    data: bytes
    content_type: str
    etag: str
    last_modified: datetime
    sse_algorithm: str = "AES256"
    lock_mode: Optional[str] = None
    retain_until: Optional[datetime] = None


@dataclass
class _BucketState:
    name: str
    object_lock_enabled: bool = False
    versioning_enabled: bool = False
    default_lock_mode: Optional[str] = None
    default_lock_days: int = 365
    sse_algorithm: str = "AES256"
    public_access_blocked: bool = False
    objects: Dict[str, List[_StoredVersion]] = field(default_factory=dict)


class _S3Store:
    def __init__(self, access_key: str, secret_key: str, region: str = "ap-south-1") -> None:
        self.access_key = access_key
        self.secret_key = secret_key
        self.region = region
        self.lock = threading.Lock()
        self.buckets: Dict[str, _BucketState] = {}


def _verify_sigv4_request(
    *,
    method: str,
    raw_path: str,
    headers: Dict[str, str],
    body: bytes,
    store: _S3Store,
) -> Tuple[bool, str]:
    parsed = urlparse(raw_path)
    canonical_uri = _s3_quote(unquote(parsed.path) or "/", safe="/~")
    raw_query_pairs = parse_qsl(parsed.query, keep_blank_values=True)
    query_map = dict(raw_query_pairs)

    lower_headers = {k.lower(): " ".join(v.strip().split()) for k, v in headers.items()}

    # Case 1: Presigned Query-String Authentication
    if "X-Amz-Signature" in query_map or "X-Amz-Algorithm" in query_map:
        algo = query_map.get("X-Amz-Algorithm", "")
        cred = query_map.get("X-Amz-Credential", "")
        amz_date = query_map.get("X-Amz-Date", "")
        expires_raw = query_map.get("X-Amz-Expires", "0")
        signed_hdrs_raw = query_map.get("X-Amz-SignedHeaders", "")
        provided_sig = query_map.get("X-Amz-Signature", "")

        if algo != "AWS4-HMAC-SHA256" or not cred or not amz_date or not provided_sig:
            return False, "Invalid presigned signature parameters."

        parts = cred.split("/")
        if len(parts) != 5:
            return False, "Malformed X-Amz-Credential."
        akid, date_stamp, region, service, req_type = parts
        if akid != store.access_key or service != "s3" or req_type != "aws4_request":
            return False, "Access key or scope mismatch."

        try:
            signed_dt = datetime.strptime(amz_date, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            ttl_sec = int(expires_raw)
        except Exception:
            return False, "Malformed X-Amz-Date or X-Amz-Expires."

        if datetime.now(timezone.utc) > signed_dt + timedelta(seconds=ttl_sec):
            return False, "Request has expired."

        canon_query = "&".join(
            f"{_s3_quote(k, safe='-_.~')}={_s3_quote(v, safe='-_.~')}"
            for k, v in sorted(raw_query_pairs)
            if k != "X-Amz-Signature"
        )
        signed_hdr_list = [h.strip().lower() for h in signed_hdrs_raw.split(";") if h.strip()]
        canon_headers = "".join(f"{h}:{lower_headers.get(h, '')}\n" for h in signed_hdr_list)
        payload_hash = "UNSIGNED-PAYLOAD"
        canon_req = (
            f"{method}\n{canonical_uri}\n{canon_query}\n{canon_headers}\n"
            f"{';'.join(signed_hdr_list)}\n{payload_hash}"
        )
        scope = f"{date_stamp}/{region}/s3/aws4_request"
        string_to_sign = (
            f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n"
            f"{hashlib.sha256(canon_req.encode('utf-8')).hexdigest()}"
        )
        expected_sig = _sigv4_sign(store.secret_key, date_stamp, region, "s3", string_to_sign)
        if not hmac.compare_digest(expected_sig, provided_sig):
            return False, "Presigned signature mismatch."
        return True, ""

    # Case 2: Standard Authorization Header SigV4
    auth = lower_headers.get("authorization", "")
    if not auth.startswith("AWS4-HMAC-SHA256 "):
        return False, "Anonymous access blocked: missing SigV4 authorization."

    m = re.match(
        r"AWS4-HMAC-SHA256\s+Credential=([^,]+),\s*SignedHeaders=([^,]+),\s*Signature=([0-9a-fA-F]+)",
        auth,
    )
    if not m:
        return False, "Malformed AWS4 Authorization header."

    cred, signed_hdrs_raw, provided_sig = m.group(1), m.group(2), m.group(3)
    parts = cred.split("/")
    if len(parts) != 5:
        return False, "Malformed Credential scope."
    akid, date_stamp, region, service, req_type = parts
    if akid != store.access_key or service != "s3" or req_type != "aws4_request":
        return False, "Unknown access key or invalid scope."

    amz_date = lower_headers.get("x-amz-date", "")
    if not amz_date:
        return False, "Missing x-amz-date header."

    canon_query = "&".join(
        f"{_s3_quote(k, safe='-_.~')}={_s3_quote(v, safe='-_.~')}"
        for k, v in sorted(raw_query_pairs)
    )
    signed_hdr_list = [h.strip().lower() for h in signed_hdrs_raw.split(";") if h.strip()]
    canon_headers = "".join(f"{h}:{lower_headers.get(h, '')}\n" for h in signed_hdr_list)
    payload_hash = lower_headers.get("x-amz-content-sha256") or hashlib.sha256(body).hexdigest()
    canon_req = (
        f"{method}\n{canonical_uri}\n{canon_query}\n{canon_headers}\n"
        f"{';'.join(signed_hdr_list)}\n{payload_hash}"
    )
    scope = f"{date_stamp}/{region}/s3/aws4_request"
    string_to_sign = (
        f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n"
        f"{hashlib.sha256(canon_req.encode('utf-8')).hexdigest()}"
    )
    expected_sig = _sigv4_sign(store.secret_key, date_stamp, region, "s3", string_to_sign)
    if not hmac.compare_digest(expected_sig, provided_sig.lower()):
        return False, "SigV4 signature mismatch."
    return True, ""


def _make_handler(store: _S3Store):
    class _S3Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def log_message(self, format: str, *args) -> None:
            return

        def _read_body(self) -> bytes:
            if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                chunks = []
                while True:
                    line = self.rfile.readline().strip()
                    if not line:
                        break
                    size = int(line.split(b";", 1)[0], 16)
                    if size == 0:
                        self.rfile.readline()
                        break
                    chunks.append(self.rfile.read(size))
                    self.rfile.read(2)
                return b"".join(chunks)
            cl_raw = self.headers.get("Content-Length")
            length = int(cl_raw) if cl_raw else 0
            return self.rfile.read(length) if length > 0 else b""

        def _send(
            self,
            status: int,
            body: bytes = b"",
            headers: Optional[Dict[str, str]] = None,
            content_length: Optional[int] = None,
        ) -> None:
            self.send_response(status)
            hdrs = headers or {}
            declared_len = content_length if content_length is not None else len(body)
            self.send_header("Content-Length", str(declared_len))
            self.send_header("Server", "ClaimSathi-S3-WORM")
            for k, v in hdrs.items():
                self.send_header(k, v)
            self.end_headers()
            if body and self.command != "HEAD":
                self.wfile.write(body)

        def _parse_bucket_key(self) -> Tuple[str, str, Dict[str, str]]:
            parsed = urlparse(self.path)
            trimmed = unquote(parsed.path).lstrip("/")
            if "/" in trimmed:
                bucket, key = trimmed.split("/", 1)
            else:
                bucket, key = trimmed, ""
            q = dict(parse_qsl(parsed.query, keep_blank_values=True))
            return bucket, key, q

        def _dispatch(self, method: str) -> None:
            if method == "GET" and urlparse(self.path).path == "/minio/health/live":
                self._send(HTTPStatus.OK, b"ok\n", {"Content-Type": "text/plain"})
                return
            body = self._read_body()
            ok, err_msg = _verify_sigv4_request(
                method=method,
                raw_path=self.path,
                headers=dict(self.headers.items()),
                body=body,
                store=store,
            )
            if not ok:
                err_xml = _xml_error("AccessDenied", err_msg, self.path)
                self._send(HTTPStatus.FORBIDDEN, err_xml, {"Content-Type": "application/xml"})
                return

            bucket, key, q = self._parse_bucket_key()
            with store.lock:
                if not key:
                    self._handle_bucket_op(method, bucket, q, body)
                else:
                    self._handle_object_op(method, bucket, key, q, body)

        def _handle_bucket_op(self, method: str, bucket: str, q: Dict[str, str], body: bytes) -> None:
            if not bucket:
                self._send(HTTPStatus.NOT_FOUND, _xml_error("NoSuchBucket", "Bucket missing"))
                return

            if method == "HEAD":
                if bucket not in store.buckets:
                    self._send(HTTPStatus.NOT_FOUND)
                else:
                    self._send(HTTPStatus.OK)
                return

            if method == "PUT":
                if "versioning" in q:
                    b = store.buckets.get(bucket)
                    if not b:
                        self._send(HTTPStatus.NOT_FOUND, _xml_error("NoSuchBucket", bucket))
                        return
                    b.versioning_enabled = b"Enabled" in body
                    self._send(HTTPStatus.OK)
                    return
                if "encryption" in q:
                    b = store.buckets.get(bucket)
                    if not b:
                        self._send(HTTPStatus.NOT_FOUND, _xml_error("NoSuchBucket", bucket))
                        return
                    b.sse_algorithm = "aws:kms" if b"aws:kms" in body else "AES256"
                    self._send(HTTPStatus.OK)
                    return
                if "publicAccessBlock" in q:
                    b = store.buckets.get(bucket)
                    if not b:
                        self._send(HTTPStatus.NOT_FOUND, _xml_error("NoSuchBucket", bucket))
                        return
                    b.public_access_blocked = True
                    self._send(HTTPStatus.OK)
                    return
                if "object-lock" in q:
                    b = store.buckets.get(bucket)
                    if not b:
                        self._send(HTTPStatus.NOT_FOUND, _xml_error("NoSuchBucket", bucket))
                        return
                    if not b.object_lock_enabled:
                        self._send(
                            HTTPStatus.CONFLICT,
                            _xml_error("InvalidBucketState", "Object Lock not enabled on bucket", bucket),
                        )
                        return
                    b.default_lock_mode = "GOVERNANCE" if b"GOVERNANCE" in body else "COMPLIANCE"
                    self._send(HTTPStatus.OK)
                    return

                lock_hdr = (self.headers.get("x-amz-bucket-object-lock-enabled") or "").lower() == "true"
                if bucket not in store.buckets:
                    store.buckets[bucket] = _BucketState(
                        name=bucket,
                        object_lock_enabled=lock_hdr,
                        versioning_enabled=lock_hdr,
                    )
                self._send(HTTPStatus.OK)
                return

            if method == "GET":
                b = store.buckets.get(bucket)
                if not b:
                    self._send(HTTPStatus.NOT_FOUND, _xml_error("NoSuchBucket", bucket))
                    return
                prefix = q.get("prefix", "")
                root = ET.Element("ListBucketResult", {"xmlns": "http://s3.amazonaws.com/doc/2006-03-01/"})
                ET.SubElement(root, "Name").text = bucket
                ET.SubElement(root, "Prefix").text = prefix
                matching_keys = sorted(k for k in b.objects.keys() if k.startswith(prefix) and b.objects[k])
                ET.SubElement(root, "KeyCount").text = str(len(matching_keys))
                ET.SubElement(root, "IsTruncated").text = "false"
                for obj_key in matching_keys:
                    latest = b.objects[obj_key][-1]
                    contents = ET.SubElement(root, "Contents")
                    ET.SubElement(contents, "Key").text = obj_key
                    ET.SubElement(contents, "LastModified").text = latest.last_modified.strftime("%Y-%m-%dT%H:%M:%S.000Z")
                    ET.SubElement(contents, "ETag").text = latest.etag
                    ET.SubElement(contents, "Size").text = str(len(latest.data))
                self._send(
                    HTTPStatus.OK,
                    ET.tostring(root, encoding="utf-8", xml_declaration=True),
                    {"Content-Type": "application/xml"},
                )
                return

            self._send(HTTPStatus.METHOD_NOT_ALLOWED)

        def _handle_object_op(self, method: str, bucket: str, key: str, q: Dict[str, str], body: bytes) -> None:
            b = store.buckets.get(bucket)
            if not b:
                self._send(HTTPStatus.NOT_FOUND, _xml_error("NoSuchBucket", bucket))
                return

            if method == "PUT":
                versions = b.objects.get(key, [])
                if self.headers.get("If-None-Match") == "*" and versions:
                    self._send(
                        HTTPStatus.PRECONDITION_FAILED,
                        _xml_error("PreconditionFailed", "Object already exists; overwrite forbidden", key),
                        {"Content-Type": "application/xml"},
                    )
                    return

                lock_mode = self.headers.get("x-amz-object-lock-mode") or (
                    b.default_lock_mode if b.object_lock_enabled else None
                )
                retain_raw = self.headers.get("x-amz-object-lock-retain-until-date")
                retain_dt: Optional[datetime] = None
                if retain_raw:
                    retain_dt = datetime.fromisoformat(retain_raw.replace("Z", "+00:00"))
                elif b.object_lock_enabled:
                    retain_dt = datetime.now(timezone.utc) + timedelta(days=b.default_lock_days)

                if b.object_lock_enabled and versions:
                    # Locked original key cannot be overwritten cleanly via put_object in COMPLIANCE mode
                    latest = versions[-1]
                    if latest.lock_mode == "COMPLIANCE" and latest.retain_until and latest.retain_until > datetime.now(timezone.utc):
                        if self.headers.get("If-None-Match") == "*":
                            self._send(HTTPStatus.PRECONDITION_FAILED, _xml_error("PreconditionFailed", "Locked key", key))
                            return

                version_id = uuid4().hex
                etag = f'"{hashlib.md5(body).hexdigest()}"'
                sse = self.headers.get("x-amz-server-side-encryption") or b.sse_algorithm
                ver = _StoredVersion(
                    version_id=version_id,
                    data=body,
                    content_type=self.headers.get("Content-Type", "application/octet-stream"),
                    etag=etag,
                    last_modified=datetime.now(timezone.utc),
                    sse_algorithm=sse,
                    lock_mode=lock_mode,
                    retain_until=retain_dt,
                )
                b.objects.setdefault(key, []).append(ver)
                self._send(
                    HTTPStatus.OK,
                    b"",
                    {
                        "ETag": etag,
                        "x-amz-version-id": version_id,
                        "x-amz-server-side-encryption": sse,
                    },
                )
                return

            if method in ("GET", "HEAD"):
                versions = b.objects.get(key)
                if not versions:
                    self._send(HTTPStatus.NOT_FOUND, _xml_error("NoSuchKey", key), {"Content-Type": "application/xml"})
                    return
                req_ver = q.get("versionId")
                target: Optional[_StoredVersion] = None
                if req_ver:
                    for v in versions:
                        if v.version_id == req_ver:
                            target = v
                            break
                else:
                    target = versions[-1]
                if not target:
                    self._send(HTTPStatus.NOT_FOUND, _xml_error("NoSuchVersion", key), {"Content-Type": "application/xml"})
                    return
                resp_hdrs = {
                    "Content-Type": target.content_type,
                    "ETag": target.etag,
                    "x-amz-version-id": target.version_id,
                    "x-amz-server-side-encryption": target.sse_algorithm,
                }
                if target.lock_mode:
                    resp_hdrs["x-amz-object-lock-mode"] = target.lock_mode
                if target.retain_until:
                    resp_hdrs["x-amz-object-lock-retain-until-date"] = target.retain_until.isoformat()
                self._send(
                    HTTPStatus.OK,
                    target.data if method == "GET" else b"",
                    resp_hdrs,
                    content_length=len(target.data),
                )
                return

            if method == "DELETE":
                versions = b.objects.get(key)
                if not versions:
                    self._send(HTTPStatus.NO_CONTENT)
                    return
                req_ver = q.get("versionId")
                now = datetime.now(timezone.utc)
                for v in versions:
                    if req_ver and v.version_id != req_ver:
                        continue
                    if b.object_lock_enabled and v.lock_mode and v.retain_until and v.retain_until > now:
                        self._send(
                            HTTPStatus.FORBIDDEN,
                            _xml_error(
                                "AccessDenied",
                                f"Access Denied: Object Lock ({v.lock_mode}) active until {v.retain_until.isoformat()}",
                                key,
                            ),
                            {"Content-Type": "application/xml"},
                        )
                        return
                if req_ver:
                    b.objects[key] = [v for v in versions if v.version_id != req_ver]
                    if not b.objects[key]:
                        b.objects.pop(key, None)
                else:
                    b.objects.pop(key, None)
                self._send(HTTPStatus.NO_CONTENT)
                return

            self._send(HTTPStatus.METHOD_NOT_ALLOWED)

        def do_HEAD(self) -> None:
            self._dispatch("HEAD")

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_PUT(self) -> None:
            self._dispatch("PUT")

        def do_DELETE(self) -> None:
            self._dispatch("DELETE")

    return _S3Handler


class _LargeBacklogHTTPServer(ThreadingHTTPServer):
    request_queue_size = 128
    daemon_threads = True


class LocalS3WormServer:
    """Thread-backed local S3 WORM server for offline pytest execution."""

    def __init__(
        self,
        access_key: str = "claimsathi",
        secret_key: str = "claimsathi_minio_dev",
        region: str = "ap-south-1",
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        self.store = _S3Store(access_key=access_key, secret_key=secret_key, region=region)
        self.httpd = _LargeBacklogHTTPServer((host, port), _make_handler(self.store))
        self.host = host
        self.port = int(self.httpd.server_address[1])
        self._thread: Optional[threading.Thread] = None

    @property
    def endpoint_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> "LocalS3WormServer":
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        if self._thread:
            self._thread.join(timeout=2)


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="ClaimSathi Local S3 WORM Test Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--access-key", default="claimsathi")
    parser.add_argument("--secret-key", default="claimsathi_minio_dev")
    parser.add_argument("--region", default="ap-south-1")
    args = parser.parse_args()

    server = LocalS3WormServer(
        access_key=args.access_key,
        secret_key=args.secret_key,
        region=args.region,
        host=args.host,
        port=args.port,
    )
    try:
        server.httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.httpd.server_close()


if __name__ == "__main__":
    main()
