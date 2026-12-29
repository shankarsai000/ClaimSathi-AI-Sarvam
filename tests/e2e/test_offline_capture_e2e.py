"""Real Headless-Chrome Playwright E2E Test — Offline Store-and-Forward Capture Queue [S3.11][G-20].

Verifies end-to-end against live ephemeral PostgreSQL + Local S3 WORM + FastAPI + built Vite frontend:
1. Opens Guided Live Capture Wizard (Step 2) inside headless Chrome.
2. Switches browser context offline (`context.set_offline(True)`).
3. Snaps ordered shots (`wide_with_plate` -> `damaged_side` -> `close_up`) with simulated delayed timestamp.
4. Queries IndexedDB (`claimsathi_offline_capture_v1`) directly and asserts 3 pending frames with 64-hex SHA-256.
5. Restores connectivity (`context.set_offline(False)`), dispatches `online`, waits for automatic resumable drain.
6. Verifies close-up linked to uploaded wide shot, dossier surfaces `delayed_upload=true` & blocks fast-track,
   and every uploaded frame has an immutable `evidence_captured` row in PostgreSQL `evidence_ledger`.

Run:
    <sec-tools-venv>\\Scripts\\python.exe tests/e2e/test_offline_capture_e2e.py
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen
from uuid import uuid4

import httpx
import psycopg
from alembic import command
from alembic.config import Config
from playwright.sync_api import sync_playwright

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
DIST_DIR = REPO_ROOT / "frontend" / "dist"
BACKEND_PYTHON = BACKEND_DIR / "venv" / "Scripts" / "python.exe"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _find_pg_bin() -> Path:
    for ver in ("17", "16", "18", "15"):
        cand = Path(rf"C:\Program Files\PostgreSQL\{ver}\bin")
        if (cand / "initdb.exe").exists():
            return cand
    raise RuntimeError("PostgreSQL binaries not found on Windows host.")


def _wait_http(url: str, timeout_s: float = 25.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urlopen(url, timeout=2) as resp:
                if resp.status < 500:
                    return
        except Exception:
            time.sleep(0.25)
    raise TimeoutError(f"Timed out waiting for {url}")


class _SpaProxyHandler(SimpleHTTPRequestHandler):
    api_base = "http://127.0.0.1:8080"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(DIST_DIR), **kwargs)

    def log_message(self, format, *args):
        return

    def _proxy(self):
        length = int(self.headers.get("Content-Length") or "0")
        body = self.rfile.read(length) if length > 0 else None
        fwd_headers = {
            k: v
            for k, v in self.headers.items()
            if k.lower() not in ("host", "content-length", "connection")
        }
        target_url = f"{self.api_base}{self.path}"
        with httpx.Client(timeout=30.0) as client:
            resp = client.request(self.command, target_url, headers=fwd_headers, content=body)
        self.send_response(resp.status_code)
        for hk, hv in resp.headers.multi_items():
            if hk.lower() in ("transfer-encoding", "content-encoding", "content-length", "connection"):
                continue
            self.send_header(hk, hv)
        self.send_header("Content-Length", str(len(resp.content)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(resp.content)

    def do_GET(self):
        if self.path.startswith("/api/"):
            return self._proxy()
        local_path = (DIST_DIR / self.path.split("?", 1)[0].lstrip("/")).resolve()
        if not local_path.exists() or local_path.is_dir():
            self.path = "/index.html"
        return super().do_GET()

    def do_POST(self):
        return self._proxy()

    def do_PATCH(self):
        return self._proxy()

    def do_HEAD(self):
        if self.path.startswith("/api/"):
            return self._proxy()
        return super().do_HEAD()

    def do_PUT(self):
        return self._proxy()


def main() -> int:
    assert DIST_DIR.exists(), f"frontend/dist missing — run npm run build first: {DIST_DIR}"
    pg_bin = _find_pg_bin()
    tmp_root = Path(tempfile.mkdtemp(prefix="claimsathi_e2e_"))
    pg_data = tmp_root / "pgdata"
    s3_data = tmp_root / "s3data"
    s3_data.mkdir(parents=True, exist_ok=True)
    pg_port = _free_port()
    s3_port = _free_port()
    api_port = _free_port()
    web_port = _free_port()
    db_url = f"postgresql://claimsathi:claimsathi_test@127.0.0.1:{pg_port}/claimsathi_test"
    admin_url = f"postgresql://claimsathi:claimsathi_test@127.0.0.1:{pg_port}/postgres"

    s3_proc = None
    api_proc = None
    httpd = None
    try:
        # 1. Start ephemeral PostgreSQL cluster
        subprocess.run(
            [str(pg_bin / "initdb.exe"), "-D", str(pg_data), "-U", "claimsathi", "--auth=trust", "--encoding=UTF8"],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        subprocess.run(
            [
                str(pg_bin / "pg_ctl.exe"),
                "-D", str(pg_data),
                "-o", f"-p {pg_port} -h 127.0.0.1 -c timezone=UTC",
                "-l", str(tmp_root / "pg.log"),
                "start",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        with psycopg.connect(admin_url, autocommit=True) as conn:
            conn.execute("CREATE DATABASE claimsathi_test;")

        env = {
            **os.environ,
            "DATABASE_URL": db_url,
            "CLAIMSATHI_DATABASE_URL": db_url,
            "S3_ENDPOINT_URL": f"http://127.0.0.1:{s3_port}",
            "S3_REGION": "ap-south-1",
            "S3_ACCESS_KEY_ID": "claimsathi",
            "S3_SECRET_ACCESS_KEY": "claimsathi_minio_test",
            "SARVAM_API_KEY": "",
            "MAX_FAST_TRACK_UPLOAD_DELAY_SEC": "300",
        }

        # 2. Start local WORM S3 emulator (isolated-GIL subprocess matching conftest.py)
        s3_proc = subprocess.Popen(
            [
                str(BACKEND_PYTHON),
                "-m",
                "tests.local_s3_worm_server",
                "--host", "127.0.0.1",
                "--port", str(s3_port),
                "--access-key", "claimsathi",
                "--secret-key", "claimsathi_minio_test",
                "--region", "ap-south-1",
            ],
            cwd=str(BACKEND_DIR),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        _wait_http(f"http://127.0.0.1:{s3_port}/minio/health/live")

        # Bootstrap originals & derived buckets in local S3 emulator
        subprocess.run(
            [
                str(BACKEND_PYTHON),
                "-c",
                "from app.storage import get_storage_service, reset_storage_service; reset_storage_service(); get_storage_service().ensure_buckets_bootstrapped_sync()",
            ],
            cwd=str(BACKEND_DIR),
            env=env,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        # 3. Migrate DB to head via backend python
        subprocess.run(
            [str(BACKEND_PYTHON), "-m", "alembic", "upgrade", "head"],
            cwd=str(BACKEND_DIR),
            env=env,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        # 4. Start live FastAPI server
        api_proc = subprocess.Popen(
            [
                str(BACKEND_PYTHON),
                "-m",
                "uvicorn",
                "app.main:app",
                "--host", "127.0.0.1",
                "--port", str(api_port),
            ],
            cwd=str(BACKEND_DIR),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        _wait_http(f"http://127.0.0.1:{api_port}/api/health")

        # 5. Start SPA + /api reverse-proxy server serving frontend/dist
        _SpaProxyHandler.api_base = f"http://127.0.0.1:{api_port}"
        httpd = ThreadingHTTPServer(("127.0.0.1", web_port), _SpaProxyHandler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

        # 6. Register user & create claim via live HTTP API
        base_url = f"http://127.0.0.1:{web_port}"
        email = f"e2e-{uuid4().hex[:8]}@example.test"
        with httpx.Client(timeout=20.0) as client:
            reg = client.post(
                f"{base_url}/api/auth/register",
                json={
                    "name": "Offline E2E Claimant",
                    "email": email,
                    "phone": "+91-9800000999",
                    "password": "StrongPassword!123",
                    "declared_insurer": "Bharat General Insurance",
                    "consents": {
                        "data_processing_consent": True,
                        "evidence_screening_consent": True,
                        "retention_policy_acknowledged": True,
                    },
                },
            )
            assert reg.status_code in (200, 201), reg.text
            token = reg.json()["access_token"]
            user = reg.json()["user"]
            headers = {"Authorization": f"Bearer {token}"}
            c_resp = client.post(
                f"{base_url}/api/claims/",
                headers=headers,
                json={
                    "insurance_type": "motor",
                    "policy_reference": f"POL-E2E-{uuid4().hex[:6]}",
                    "claimed_registration": "KA01E2E123",
                    "insurer_name": "Bharat General Insurance",
                    "incident_location": "Bengaluru",
                    "incident_date": "2026-12-20",
                    "vehicle_type": "car",
                    "damage_description": "Offline delayed capture bumper test",
                    "transcript": "Offline delayed capture test.",
                    "customer_confirmation": True,
                },
            )
            assert c_resp.status_code == 201, c_resp.text
            claim_id = c_resp.json()["id"]

            cap_resp = client.post(
                f"{base_url}/api/evidence/capture-session",
                headers=headers,
                json={"claim_id": claim_id, "capture_type": "guided_video_and_photo"},
            )
            assert cap_resp.status_code == 201, cap_resp.text
            session_id = cap_resp.json()["session_id"]

        old_ts = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()

        # 7. Drive real headless Chrome via Playwright
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context()
            page = context.new_page()

            # Authenticate through the browser context (HttpOnly cookies + CSRF, matching S2.9!)
            page.add_init_script(f"window.__claimsathiSimulatedCaptureTs = {json.dumps(old_ts)};")
            login_resp = context.request.post(
                f"{base_url}/api/auth/login",
                data={"identifier": email, "password": "StrongPassword!123"},
            )
            assert login_resp.status == 200, login_resp.text()
            page.goto(
                f"{base_url}/claims/new?step=2&capture_session_id={session_id}&claim_id={claim_id}",
                wait_until="networkidle",
            )
            page.wait_for_selector('[data-testid="guided-wizard-open"]', timeout=15000)

            # Go OFFLINE (simulate dead zone)
            context.set_offline(True)
            page.evaluate("window.dispatchEvent(new Event('offline'))")
            page.wait_for_selector('[data-testid="guided-offline-badge"]:has-text("Offline")', timeout=5000)

            # Snap all 3 ordered guided shots offline, waiting for each IndexedDB write
            for expected_idx in range(1, 4):
                page.click('[data-testid="guided-snap-btn"]')
                page.wait_for_selector(
                    f'[data-testid="guided-queue-count"]:has-text("Pending: {expected_idx}")',
                    timeout=8000,
                )

            # Inspect real browser IndexedDB directly
            stored_offline = page.evaluate(
                """async () => {
                    return await window.__claimsathiOfflineQueue.listFrames(new URLSearchParams(location.search).get('claim_id'));
                }"""
            )
            assert len(stored_offline) == 3, f"Expected 3 offline IndexedDB frames, got {len(stored_offline)}"
            assert all(f["status"] == "pending" for f in stored_offline), stored_offline
            assert all(len(f["clientSha256"]) == 64 for f in stored_offline), stored_offline
            assert [f["shotRole"] for f in stored_offline] == ["wide_with_plate", "damaged_side", "close_up"]

            # Restore connectivity & trigger automatic drain
            context.set_offline(False)
            page.evaluate("window.dispatchEvent(new Event('online'))")
            page.wait_for_selector('[data-testid="guided-drain-status"]:has-text("synced")', timeout=25000)

            synced_frames = page.evaluate(
                """async () => {
                    return await window.__claimsathiOfflineQueue.listFrames(new URLSearchParams(location.search).get('claim_id'));
                }"""
            )
            assert len(synced_frames) == 3
            assert all(f["status"] == "uploaded" for f in synced_frames), synced_frames
            wide_ev_id = synced_frames[0]["serverEvidenceId"]
            assert wide_ev_id
            assert synced_frames[2]["parentWideEvidenceId"] == wide_ev_id
            assert all(f["delayedUpload"] is True for f in synced_frames), synced_frames
            assert all(f["fastTrackEligible"] is False for f in synced_frames), synced_frames

            browser.close()

        # 8. Assert dossier reflects delayed_upload=true & blocks fast-track + ledger has all 3 rows
        with httpx.Client(timeout=30.0) as client:
            rpt = client.post(f"{base_url}/api/claims/{claim_id}/report", headers=headers)
            assert rpt.status_code == 200, rpt.text
            canon = rpt.json()["canonical_schema"]
            imgs = canon["evidence"]["images"]
            assert len(imgs) == 3
            assert all(i["delayed_upload"] is True for i in imgs), imgs
            assert canon["validation"]["fast_track_eligible"] is False
            assert "DELAYED_UPLOAD_EXCEEDS_THRESHOLD" in canon["validation"]["fast_track_block_reasons"]

        with psycopg.connect(db_url) as conn:
            ledger_cnt = conn.execute(
                "SELECT COUNT(*) FROM evidence_ledger WHERE claim_id = %s AND event_type = 'evidence_captured'",
                (claim_id,),
            ).fetchone()[0]
        assert ledger_cnt == 3, f"Expected 3 evidence_captured ledger rows, got {ledger_cnt}"

        print(json.dumps({"status": "PASS", "claim_id": claim_id, "offline_frames_synced": 3, "ledger_rows": ledger_cnt}))
        return 0
    finally:
        if httpd is not None:
            httpd.shutdown()
        for proc in (api_proc, s3_proc):
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
        if (pg_data / "postmaster.pid").exists():
            subprocess.run(
                [str(pg_bin / "pg_ctl.exe"), "-D", str(pg_data), "stop", "-m", "immediate"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
