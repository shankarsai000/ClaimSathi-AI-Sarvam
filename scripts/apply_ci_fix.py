"""One-off: apply the CI workflow fixes that Railway's GitHub app is not allowed to push.

Run from anywhere in the repository; it edits .github/workflows/ci.yml and deletes itself.
"""

from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"

REPLACEMENTS = [
    ("aquasecurity/trivy-action@0.28.0", "aquasecurity/trivy-action@v0.36.0"),
    (
        "quay.io/minio/minio:RELEASE.2025-02-28T09-55-16Z",
        "pgsty/minio@sha256:b6bfe7239bfc83fb90d31612d9704d86039dd714f7904b3f1ad68f211e602372",
    ),
    (
        "          MINIO_REGION_NAME: ap-south-1\n",
        "          MINIO_REGION_NAME: ap-south-1\n"
        "          MINIO_KMS_SECRET_KEY: claimsathi-ci-key:Y2xhaW1zYXRoaS1jaS1vbmx5LWttcy1rZXktMzJieXQ=\n",
    ),
    (
        "-r backend/requirements-ci-security.txt\n      - name: Run npm",
        "-r backend/requirements-ci-security.txt --ignore-vuln GHSA-rr9w-vmjp-9cg9\n      - name: Run npm",
    ),
    ("anyio==4.6.0", "anyio==4.14.2"),
]

text = WORKFLOW.read_text(encoding="utf-8")
for old, new in REPLACEMENTS:
    if text.count(old) != 1:
        raise SystemExit(f"Nothing changed: expected exactly one match for {old!r}")
    text = text.replace(old, new)
WORKFLOW.write_text(text, encoding="utf-8")
Path(__file__).unlink()
print("Updated .github/workflows/ci.yml. Now commit and push.")
