#!/usr/bin/env python3
"""Stage 0–4 Commercial Licence & Model Provenance Scanner (S0.3 / G-03).

Usage:
    python scripts/scan_licences.py
        Default Stage 0-3 watchlist mode:
        - Fails (exit 1) on untracked copyleft/non-commercial dependencies,
          unregistered model weights on disk, or SHA-256 mismatches against
          models/MODEL_AND_DATASET_REGISTRY.yaml.
        - Passes (exit 0) when known R&D watchlist items (such as ultralytics
          AGPL-3.0 and baseline CarDD weights) are explicitly tracked in the
          registry and docs/adr/ADR-001-vision-licences.md.

    python scripts/scan_licences.py --strict-commercial
        Stage 4 commercial cutover gate:
        - Fails (exit 1) if ANY AGPL/GPL/non-commercial/unverified dependency,
          weight, or dataset remains anywhere in the repository.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import re
import sys
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REGISTRY_PATH = REPO_ROOT / "models" / "MODEL_AND_DATASET_REGISTRY.yaml"
DEFAULT_REQUIREMENTS_PATH = REPO_ROOT / "backend" / "requirements.txt"
DEFAULT_PACKAGE_LOCK_PATH = REPO_ROOT / "frontend" / "package-lock.json"
DEFAULT_PACKAGE_JSON_PATH = REPO_ROOT / "frontend" / "package.json"

# Fallback licence catalogue for packages listed in backend/requirements.txt
# when running in lightweight CI runners where heavy ML packages (torch, ultralytics)
# are intentionally omitted from the fast test environment.
KNOWN_PYTHON_LICENCES: dict[str, str] = {
    "fastapi": "MIT",
    "uvicorn": "BSD-3-Clause",
    "pydantic": "MIT",
    "pydantic-settings": "MIT",
    "python-dotenv": "BSD-3-Clause",
    "python-multipart": "Apache-2.0",
    "pytest": "MIT",
    "anyio": "MIT",
    "httpx": "BSD-3-Clause",
    "asyncpg": "Apache-2.0",
    "psycopg": "LGPL-3.0",
    "psycopg-binary": "LGPL-3.0",
    "sqlalchemy": "MIT",
    "alembic": "MIT",
    "mako": "MIT",
    "greenlet": "MIT",
    "typing-extensions": "PSF-2.0",
    "pillow": "MIT-CMU",
    "torch": "BSD-3-Clause",
    "torchvision": "BSD-3-Clause",
    "ultralytics": "AGPL-3.0",
    "opencv-python": "Apache-2.0",
    "pytest-asyncio": "Apache-2.0",
    "boto3": "Apache-2.0",
    "botocore": "Apache-2.0",
    "jmespath": "MIT",
    "s3transfer": "Apache-2.0",
    "jsonschema": "MIT",
    "jsonschema-specifications": "MIT",
    "referencing": "MIT",
    "rpds-py": "MIT",
    "attrs": "MIT",
    "hypothesis": "MPL-2.0",
    "sortedcontainers": "Apache-2.0",
    "pyyaml": "MIT",
    "cryptography": "Apache-2.0",
    "opentelemetry-api": "Apache-2.0",
    "opentelemetry-sdk": "Apache-2.0",
    "opentelemetry-semantic-conventions": "Apache-2.0",
    "opentelemetry-instrumentation": "Apache-2.0",
    "opentelemetry-instrumentation-asgi": "Apache-2.0",
    "opentelemetry-instrumentation-fastapi": "Apache-2.0",
    "opentelemetry-instrumentation-httpx": "Apache-2.0",
    "opentelemetry-instrumentation-asyncpg": "Apache-2.0",
    "opentelemetry-util-http": "Apache-2.0",
    "prometheus-client": "Apache-2.0",
    "wrapt": "BSD-2-Clause",
    "asgiref": "BSD-3-Clause",
    "importlib-metadata": "Apache-2.0",
    "zipp": "MIT",
    "reportlab": "BSD-3-Clause",
    "pikepdf": "MPL-2.0",
    "pyhanko": "MIT",
    "pyhanko-certvalidator": "MIT",
    "asn1crypto": "MIT",
    "oscrypto": "MIT",
    "uritools": "MIT",
    "tzlocal": "MIT",
    "lxml": "BSD-3-Clause",
    "aiohttp": "Apache-2.0",
    "aiohappyeyeballs": "PSF-2.0",
    "aiosignal": "Apache-2.0",
    "frozenlist": "Apache-2.0",
}

RESTRICTED_LICENCE_TOKENS = (
    "AGPL",
    "GPL",
    "NON_COMMERCIAL",
    "NON-COMMERCIAL",
    "PROPRIETARY",
    "UNVERIFIED",
)

NON_COMMERCIAL_STATUS_TOKENS = (
    "NON_COMMERCIAL",
    "RETIRE_BEFORE_STAGE4",
    "RETRAIN_ON_CONSENTED_DATA_STAGE4",
    "PROHIBITED",
    "UNVERIFIED",
)

WEIGHT_EXTENSIONS = {".pt", ".pth", ".onnx", ".safetensors", ".gguf"}


def normalize_pkg_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip().lower())


def parse_simple_registry_yaml(text: str) -> dict[str, Any]:
    """Minimal, dependency-free parser for MODEL_AND_DATASET_REGISTRY.yaml."""
    result: dict[str, Any] = {
        "tracked_dependency_watchlist": [],
        "models": [],
        "datasets": [],
    }
    current_section: str | None = None
    current_item: dict[str, str] | None = None

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if indent == 0 and stripped.endswith(":"):
            section = stripped[:-1].strip()
            current_section = section
            current_item = None
            if section not in result:
                result[section] = []
            continue

        if indent == 0 and ":" in stripped:
            key, val = stripped.split(":", 1)
            v = val.strip()
            result[key.strip()] = [] if v == "[]" else v
            current_section = None
            current_item = None
            continue

        if current_section is None:
            continue

        if stripped.startswith("- "):
            current_item = {}
            result[current_section].append(current_item)
            remainder = stripped[2:].strip()
            if ":" in remainder:
                key, val = remainder.split(":", 1)
                current_item[key.strip()] = val.strip()
            continue

        if current_item is not None and ":" in stripped:
            key, val = stripped.split(":", 1)
            current_item[key.strip()] = val.strip()

    return result


def parse_requirements_txt(path: Path) -> list[str]:
    if not path.exists():
        return []
    pkgs: list[str] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        name = re.split(r"[=<>!~;\[]", line, maxsplit=1)[0].strip()
        if name:
            pkgs.append(name)
    return pkgs


def detect_installed_python_licences() -> dict[str, str]:
    found: dict[str, str] = {}
    for dist in importlib.metadata.distributions():
        raw_name = dist.metadata.get("Name")
        if not raw_name:
            continue
        norm = normalize_pkg_name(raw_name)
        licence = (dist.metadata.get("License-Expression") or dist.metadata.get("License") or "").strip()
        if not licence or licence.upper() == "UNKNOWN" or len(licence) > 80:
            classifiers = [
                c.split("::")[-1].strip()
                for c in dist.metadata.get_all("Classifier") or []
                if c.startswith("License ::")
            ]
            if classifiers:
                licence = " / ".join(classifiers)
        if not licence:
            licence = KNOWN_PYTHON_LICENCES.get(norm, "UNKNOWN")
        found[norm] = licence
    return found


def is_restricted_licence(licence_str: str) -> bool:
    upper = licence_str.upper()
    if any(token in upper for token in ("NON_COMMERCIAL", "NON-COMMERCIAL", "PROPRIETARY", "UNVERIFIED", "AGPL")):
        return True
    # Match standalone GPL / GPLv2 / GPLv3 while ignoring LGPL unless explicitly flagged
    if re.search(r"\bGPL(?:[- ]?V?[23])?\b", upper) and "LGPL" not in upper:
        return True
    return False


def is_non_commercial_status(status_str: str) -> bool:
    upper = status_str.upper()
    return any(tok in upper for tok in NON_COMMERCIAL_STATUS_TOKENS)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def scan_python(
    requirements_path: Path,
    watchlist_python: set[str],
    strict_commercial: bool,
) -> tuple[list[dict[str, str]], list[str]]:
    installed = detect_installed_python_licences()
    req_names = [normalize_pkg_name(p) for p in parse_requirements_txt(requirements_path)]
    all_names = sorted(set(req_names) | set(installed.keys()))

    rows: list[dict[str, str]] = []
    violations: list[str] = []

    for name in all_names:
        licence = installed.get(name) or KNOWN_PYTHON_LICENCES.get(name, "UNKNOWN")
        # Override messy verbose SPDX blocks on known packages with crisp canonical identifier
        if name in KNOWN_PYTHON_LICENCES and (licence == "UNKNOWN" or len(licence) > 60):
            licence = KNOWN_PYTHON_LICENCES[name]
        in_reqs = name in req_names
        restricted = is_restricted_licence(licence)
        watchlisted = name in watchlist_python

        status = "OK"
        if restricted:
            if strict_commercial:
                status = "FAIL_STRICT_COMMERCIAL"
                violations.append(f"Python package '{name}' has restricted licence '{licence}' (--strict-commercial).")
            elif watchlisted and in_reqs:
                status = "WATCHLIST_R_AND_D"
            elif watchlisted:
                status = "WATCHLIST_R_AND_D"
            else:
                status = "FAIL_UNTRACKED_RESTRICTED"
                violations.append(f"Python package '{name}' has untracked restricted licence '{licence}'.")

        if in_reqs or restricted:
            rows.append(
                {
                    "name": name,
                    "source": "requirements.txt" if in_reqs else "venv-transitive",
                    "licence": licence,
                    "status": status,
                }
            )

    return rows, violations


def scan_frontend(
    package_json_path: Path,
    package_lock_path: Path,
    strict_commercial: bool,
) -> tuple[list[dict[str, str]], list[str]]:
    rows: list[dict[str, str]] = []
    violations: list[str] = []
    direct_names: set[str] = set()

    if package_json_path.exists():
        pkg_data = json.loads(package_json_path.read_text(encoding="utf-8"))
        for section in ("dependencies", "devDependencies"):
            direct_names.update(pkg_data.get(section, {}).keys())

    if package_lock_path.exists():
        lock_data = json.loads(package_lock_path.read_text(encoding="utf-8"))
        packages = lock_data.get("packages", {})
        seen: set[str] = set()
        for pkg_key, meta in packages.items():
            if not pkg_key or not isinstance(meta, dict):
                continue
            pkg_name = meta.get("name") or pkg_key.split("node_modules/")[-1]
            if pkg_name in seen:
                continue
            seen.add(pkg_name)
            licence = str(meta.get("license") or "UNKNOWN")
            restricted = is_restricted_licence(licence)
            if restricted:
                status = "FAIL_STRICT_COMMERCIAL" if strict_commercial else "FAIL_UNTRACKED_RESTRICTED"
                violations.append(f"Frontend package '{pkg_name}' has restricted licence '{licence}'.")
            else:
                status = "OK"
            if pkg_name in direct_names or restricted:
                rows.append(
                    {
                        "name": pkg_name,
                        "source": "package.json" if pkg_name in direct_names else "package-lock-transitive",
                        "licence": licence,
                        "status": status,
                    }
                )

    return rows, violations


def scan_registry(
    repo_root: Path,
    registry_path: Path,
    strict_commercial: bool,
) -> tuple[list[dict[str, str]], list[dict[str, str]], list[str]]:
    violations: list[str] = []
    if not registry_path.exists():
        return [], [], [f"Missing model/dataset registry: {registry_path}"]

    registry = parse_simple_registry_yaml(registry_path.read_text(encoding="utf-8"))
    model_rows: list[dict[str, str]] = []
    dataset_rows: list[dict[str, str]] = []

    registered_paths: set[str] = set()
    for entry in registry.get("models", []):
        rel_path = entry.get("path", "").strip()
        if not rel_path:
            violations.append(f"Model registry entry missing 'path': {entry}")
            continue
        registered_paths.add(rel_path)
        abs_path = repo_root / rel_path
        expected_sha = entry.get("sha256", "").strip().lower()
        expected_size = entry.get("size_bytes", "").strip()
        runtime_licence = entry.get("runtime_licence", "UNKNOWN").strip()
        commercial_status = entry.get("commercial_status", "UNKNOWN").strip()

        disk_state = "MISSING_ON_DISK"
        if abs_path.exists():
            actual_sha = sha256_file(abs_path)
            actual_size = str(abs_path.stat().st_size)
            if expected_sha and actual_sha != expected_sha:
                disk_state = "SHA256_MISMATCH"
                violations.append(
                    f"Model SHA-256 mismatch for '{rel_path}': expected {expected_sha}, got {actual_sha}."
                )
            elif expected_size and actual_size != expected_size:
                disk_state = "SIZE_MISMATCH"
                violations.append(
                    f"Model byte-size mismatch for '{rel_path}': expected {expected_size}, got {actual_size}."
                )
            else:
                disk_state = "SHA256_VERIFIED"
        else:
            # Weight files (.pt/.pth/.onnx/.gguf) are gitignored and intentionally absent on CI.
            if abs_path.suffix.lower() in WEIGHT_EXTENSIONS:
                disk_state = "GITIGNORED_NOT_PRESENT"
            else:
                disk_state = "MISSING_TRACKED_FILE"
                violations.append(f"Tracked non-weight model artifact missing on disk: '{rel_path}'.")

        restricted = is_restricted_licence(runtime_licence) or is_non_commercial_status(commercial_status)
        if restricted and strict_commercial:
            violations.append(
                f"Model '{entry.get('id', rel_path)}' violates --strict-commercial "
                f"(runtime_licence={runtime_licence}, commercial_status={commercial_status})."
            )

        model_rows.append(
            {
                "id": entry.get("id", rel_path),
                "path": rel_path,
                "runtime_licence": runtime_licence,
                "commercial_status": commercial_status,
                "disk_state": disk_state,
            }
        )

    # Detect any unregistered model weights physically present under models/
    models_dir = repo_root / "models"
    if models_dir.exists():
        for candidate in models_dir.rglob("*"):
            if candidate.is_file() and candidate.suffix.lower() in WEIGHT_EXTENSIONS:
                rel = candidate.relative_to(repo_root).as_posix()
                if rel not in registered_paths:
                    violations.append(f"Unregistered model weight on disk not in registry: '{rel}'.")

    for ds in registry.get("datasets", []):
        ds_id = ds.get("id", "unknown")
        licence = ds.get("licence", "UNKNOWN")
        commercial_use = ds.get("commercial_use", "UNKNOWN")
        restricted = is_restricted_licence(licence) or is_non_commercial_status(commercial_use)
        if strict_commercial and restricted:
            violations.append(
                f"Dataset '{ds_id}' violates --strict-commercial "
                f"(licence={licence}, commercial_use={commercial_use})."
            )
        dataset_rows.append(
            {
                "id": ds_id,
                "licence": licence,
                "commercial_use": commercial_use,
                "status": "BLOCKED_STAGE4" if restricted else "OK",
            }
        )

    return model_rows, dataset_rows, violations


def run_scan(
    repo_root: Path = REPO_ROOT,
    registry_path: Path | None = None,
    requirements_path: Path | None = None,
    package_json_path: Path | None = None,
    package_lock_path: Path | None = None,
    strict_commercial: bool = False,
) -> dict[str, Any]:
    reg_path = registry_path or (repo_root / "models" / "MODEL_AND_DATASET_REGISTRY.yaml")
    req_path = requirements_path or (repo_root / "backend" / "requirements.txt")
    pkg_json = package_json_path or (repo_root / "frontend" / "package.json")
    pkg_lock = package_lock_path or (repo_root / "frontend" / "package-lock.json")

    registry = (
        parse_simple_registry_yaml(reg_path.read_text(encoding="utf-8"))
        if reg_path.exists()
        else {"tracked_dependency_watchlist": []}
    )
    watchlist_python = {
        normalize_pkg_name(item["name"])
        for item in registry.get("tracked_dependency_watchlist", [])
        if item.get("ecosystem", "").lower() == "python" and item.get("name")
    }

    py_rows, py_violations = scan_python(req_path, watchlist_python, strict_commercial)
    fe_rows, fe_violations = scan_frontend(pkg_json, pkg_lock, strict_commercial)
    model_rows, dataset_rows, reg_violations = scan_registry(repo_root, reg_path, strict_commercial)

    violations = py_violations + fe_violations + reg_violations
    return {
        "mode": "strict-commercial" if strict_commercial else "stage0-3-watchlist",
        "python": py_rows,
        "frontend": fe_rows,
        "models": model_rows,
        "datasets": dataset_rows,
        "violations": violations,
        "passed": len(violations) == 0,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ClaimSathi AI Commercial Licence & Model Provenance Scanner")
    parser.add_argument(
        "--strict-commercial",
        action="store_true",
        help="Stage 4 commercial cutover gate: fail on ANY AGPL/GPL/non-commercial package, weight, or dataset.",
    )
    parser.add_argument(
        "--registry",
        type=Path,
        default=DEFAULT_REGISTRY_PATH,
        help="Path to MODEL_AND_DATASET_REGISTRY.yaml",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    report = run_scan(
        repo_root=REPO_ROOT,
        registry_path=args.registry,
        requirements_path=DEFAULT_REQUIREMENTS_PATH,
        package_json_path=DEFAULT_PACKAGE_JSON_PATH,
        package_lock_path=DEFAULT_PACKAGE_LOCK_PATH,
        strict_commercial=args.strict_commercial,
    )

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"=== ClaimSathi AI Licence & Provenance Scan ({report['mode']}) ===")
        print(f"Python tracked entries   : {len(report['python'])}")
        for row in report["python"]:
            if row["status"] != "OK" or row["source"] == "requirements.txt":
                print(f"  - {row['name']} ({row['source']}): {row['licence']} [{row['status']}]")
        print(f"Frontend direct entries  : {len(report['frontend'])}")
        for row in report["frontend"]:
            if row["status"] != "OK" or row["source"] == "package.json":
                print(f"  - {row['name']} ({row['source']}): {row['licence']} [{row['status']}]")
        print(f"Registered models        : {len(report['models'])}")
        for row in report["models"]:
            print(
                f"  - {row['id']}: runtime={row['runtime_licence']}, "
                f"status={row['commercial_status']}, disk={row['disk_state']}"
            )
        print(f"Registered datasets      : {len(report['datasets'])}")
        for row in report["datasets"]:
            print(f"  - {row['id']}: licence={row['licence']}, status={row['status']}")
        if report["violations"]:
            print("\nVIOLATIONS:")
            for v in report["violations"]:
                print(f"  [FAIL] {v}")
        else:
            print("\nPASS: No untracked licence or provenance violations found.")

    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
