"""Session-scoped PostgreSQL test fixture (supports CI service container or local PG17 cluster)."""

from __future__ import annotations

import asyncio
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Iterator
from urllib.request import urlopen

import psycopg
import pytest
from alembic import command
from alembic.config import Config

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def _find_pg_bin_dir() -> Path | None:
    """Locate PostgreSQL client/server binaries (PATH or Windows standard install dirs)."""
    pg_ctl_on_path = shutil.which("pg_ctl")
    if pg_ctl_on_path:
        return Path(pg_ctl_on_path).parent
    for ver in ("17", "16", "18", "15"):
        candidate = Path(rf"C:\Program Files\PostgreSQL\{ver}\bin")
        if (candidate / "initdb.exe").exists() and (candidate / "postgres.exe").exists():
            return candidate
    return None


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _can_connect(dsn: str) -> bool:
    try:
        with psycopg.connect(dsn, connect_timeout=2) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
        return True
    except Exception:
        return False


def _run_alembic_head(database_url: str) -> None:
    os.environ["DATABASE_URL"] = database_url
    os.environ["CLAIMSATHI_DATABASE_URL"] = database_url
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    command.upgrade(cfg, "head")


def _tail_log(path: Path, max_lines: int = 30) -> str:
    if not path.exists():
        return "<no log file>"
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(lines[-max_lines:])


@pytest.fixture(scope="session", autouse=True)
def postgres_test_database() -> Iterator[str]:
    """Provision a real PostgreSQL test database for the entire pytest session."""
    from app.config import get_settings
    from app.database import init_db

    external_dsn = (os.environ.get("TEST_DATABASE_URL") or "").strip()
    temp_root: Path | None = None
    pg_ctl_exe: str | None = None
    data_dir: Path | None = None
    pg_proc: subprocess.Popen[bytes] | None = None
    log_fh = None

    if external_dsn and _can_connect(external_dsn):
        active_dsn = external_dsn
    else:
        bin_dir = _find_pg_bin_dir()
        if not bin_dir:
            raise RuntimeError(
                "No TEST_DATABASE_URL set and local PostgreSQL binaries (initdb/postgres) not found."
            )
        ext = ".exe" if os.name == "nt" else ""
        initdb_exe = str(bin_dir / f"initdb{ext}")
        postgres_exe = str(bin_dir / f"postgres{ext}")
        pg_ctl_exe = str(bin_dir / f"pg_ctl{ext}")

        temp_root = Path(tempfile.mkdtemp(prefix="claimsathi_pg_session_"))
        data_dir = temp_root / "pgdata"
        log_file = temp_root / "postgres.log"
        port = _find_free_port()

        subprocess.run(
            [
                initdb_exe,
                "-D",
                str(data_dir),
                "-U",
                "claimsathi",
                "-A",
                "trust",
                "-E",
                "UTF8",
                "--locale=C",
            ],
            check=True,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
        pg_conf = data_dir / "postgresql.conf"
        with pg_conf.open("a", encoding="utf-8") as fh:
            fh.write(f"\nport = {port}\nlisten_addresses = '127.0.0.1'\ntimezone = 'UTC'\nfsync = off\n")

        log_fh = log_file.open("wb")
        # Launch postgres directly with file-backed stdout/stderr so no pipes hang on Windows.
        pg_proc = subprocess.Popen(
            [postgres_exe, "-D", str(data_dir)],
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
        )

        admin_dsn = f"postgresql://claimsathi@127.0.0.1:{port}/postgres"
        ready = False
        for _ in range(80):
            if pg_proc.poll() is not None:
                log_fh.flush()
                raise RuntimeError(
                    f"Ephemeral postgres.exe exited early (code={pg_proc.returncode}):\n{_tail_log(log_file)}"
                )
            if _can_connect(admin_dsn):
                ready = True
                break
            time.sleep(0.25)

        if not ready:
            log_fh.flush()
            raise TimeoutError(f"Ephemeral PostgreSQL did not accept connections:\n{_tail_log(log_file)}")

        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("CREATE DATABASE claimsathi_test OWNER claimsathi;")

        active_dsn = f"postgresql://claimsathi@127.0.0.1:{port}/claimsathi_test"

    os.environ["DATABASE_URL"] = active_dsn
    os.environ["CLAIMSATHI_DATABASE_URL"] = active_dsn
    get_settings().database_url = active_dsn

    _run_alembic_head(active_dsn)
    asyncio.run(init_db())

    try:
        yield active_dsn
    finally:
        if pg_ctl_exe and data_dir and data_dir.exists():
            subprocess.run(
                [pg_ctl_exe, "-D", str(data_dir), "-m", "immediate", "stop"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=10,
            )
        if pg_proc is not None and pg_proc.poll() is None:
            try:
                pg_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pg_proc.terminate()
                pg_proc.wait(timeout=5)
        if log_fh is not None:
            log_fh.close()
        if temp_root and temp_root.exists():
            shutil.rmtree(temp_root, ignore_errors=True)


@pytest.fixture(scope="session", autouse=True)
def s3_worm_storage() -> Iterator[str]:
    """Provision a real MinIO S3 endpoint (CI) or isolated-GIL SigV4 WORM S3 subprocess (local)."""
    from app.config import get_settings
    from app.storage import get_storage_service, reset_storage_service

    external_endpoint = (os.environ.get("TEST_S3_ENDPOINT_URL") or "").strip()
    s3_proc: subprocess.Popen[bytes] | None = None
    settings = get_settings()

    def _s3_reachable(url: str) -> bool:
        try:
            with urlopen(f"{url.rstrip('/')}/minio/health/live", timeout=2) as resp:
                return resp.status == 200
        except Exception:
            return False

    if external_endpoint and _s3_reachable(external_endpoint):
        active_endpoint = external_endpoint
        access_key = os.environ.get("S3_ACCESS_KEY_ID") or settings.s3_access_key_id
        secret_key = os.environ.get("S3_SECRET_ACCESS_KEY") or settings.s3_secret_access_key
    else:
        access_key = settings.s3_access_key_id
        secret_key = settings.s3_secret_access_key
        port = _find_free_port()
        active_endpoint = f"http://127.0.0.1:{port}"
        s3_proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "tests.local_s3_worm_server",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--access-key",
                access_key,
                "--secret-key",
                secret_key,
                "--region",
                settings.get_effective_s3_region(),
            ],
            cwd=str(BACKEND_DIR),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        ready = False
        for _ in range(40):
            if s3_proc.poll() is not None:
                raise RuntimeError(
                    f"Local S3 WORM subprocess exited early (code={s3_proc.returncode})."
                )
            if _s3_reachable(active_endpoint):
                ready = True
                break
            time.sleep(0.15)
        if not ready:
            s3_proc.terminate()
            s3_proc.wait(timeout=5)
            raise TimeoutError(f"Local S3 WORM subprocess did not become healthy at {active_endpoint}.")

    os.environ["S3_ENDPOINT_URL"] = active_endpoint
    os.environ["CLAIMSATHI_S3_ENDPOINT_URL"] = active_endpoint
    os.environ["S3_ACCESS_KEY_ID"] = access_key
    os.environ["S3_SECRET_ACCESS_KEY"] = secret_key

    settings.s3_endpoint_url = active_endpoint
    settings.s3_access_key_id = access_key
    settings.s3_secret_access_key = secret_key
    settings.s3_force_path_style = True

    reset_storage_service()
    storage = get_storage_service()
    storage.ensure_buckets_bootstrapped_sync()

    try:
        yield active_endpoint
    finally:
        reset_storage_service()
        if s3_proc is not None and s3_proc.poll() is None:
            s3_proc.terminate()
            try:
                s3_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                s3_proc.kill()
                s3_proc.wait(timeout=5)


@pytest.fixture(scope="session")
def anyio_backend() -> str:
    return "asyncio"
