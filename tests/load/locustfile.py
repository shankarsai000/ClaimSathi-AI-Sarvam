"""ClaimSathi AI — 50-Session End-to-End Load Test (Locust) [S2.10][G-17].

Usage:
    AUTH_TOKEN=<jwt> locust -f tests/load/locustfile.py --host http://127.0.0.1:8080 --users 50 --spawn-rate 10
"""

from __future__ import annotations

import os
from io import BytesIO
from uuid import uuid4

from locust import HttpUser, between, task


def _minimal_jpeg_bytes() -> bytes:
    return bytes(
        [
            0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, 0x4A, 0x46, 0x49, 0x46, 0x00, 0x01, 0x01, 0x01,
            0x00, 0x48, 0x00, 0x48, 0x00, 0x00, 0xFF, 0xDB, 0x00, 0x43, 0x00, 0x08, 0x06, 0x06,
            0x07, 0x06, 0x05, 0x08, 0x07, 0x07, 0x07, 0x09, 0x09, 0x08, 0x0A, 0x0C, 0x14, 0x0D,
            0x0C, 0x0B, 0x0B, 0x0C, 0x19, 0x12, 0x13, 0x0F, 0x14, 0x1D, 0x1A, 0x1F, 0x1E, 0x1D,
            0x1A, 0x1C, 0x1C, 0x20, 0x24, 0x2E, 0x27, 0x20, 0x22, 0x2C, 0x23, 0x1C, 0x1C, 0x28,
            0x37, 0x29, 0x2C, 0x30, 0x31, 0x34, 0x34, 0x34, 0x1F, 0x27, 0x39, 0x3D, 0x38, 0x32,
            0x3C, 0x2E, 0x33, 0x34, 0x32, 0xFF, 0xC0, 0x00, 0x0B, 0x08, 0x00, 0x01, 0x00, 0x01,
            0x01, 0x01, 0x11, 0x00, 0xFF, 0xC4, 0x00, 0x1F, 0x00, 0x00, 0x01, 0x05, 0x01, 0x01,
            0x01, 0x01, 0x01, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x01, 0x02,
            0x03, 0x04, 0x05, 0x06, 0x07, 0x08, 0x09, 0x0A, 0x0B, 0xFF, 0xDA, 0x00, 0x08, 0x01,
            0x01, 0x00, 0x00, 0x3F, 0x00, 0xFB, 0xD2, 0x8A, 0x28, 0x03, 0xFF, 0xD9,
        ]
    )


class ClaimSathiLoadUser(HttpUser):
    wait_time = between(0.5, 1.5)

    def on_start(self) -> None:
        self.token = os.environ.get("AUTH_TOKEN", "")
        self.headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        self.jpeg_bytes = _minimal_jpeg_bytes()

    @task
    def run_claim_session(self) -> None:
        tag = uuid4().hex[:8]

        # 1. Auth check
        self.client.get("/api/auth/me", headers=self.headers, name="GET /api/auth/me")

        # 2. Voice intake turn
        self.client.post(
            "/api/voice/converse",
            headers=self.headers,
            json={
                "message": "My car had a front bumper dent near Indiranagar yesterday.",
                "language": "en-IN",
                "known_fields": {},
            },
            name="POST /api/voice/converse",
        )

        # 3. Create claim
        claim_resp = self.client.post(
            "/api/claims/",
            headers=self.headers,
            json={
                "policy_reference": f"POL-LOCUST-{tag}",
                "incident_location": "Bengaluru",
                "incident_date": "2026-12-20",
                "vehicle_type": "car",
                "damage_description": "Front bumper dent during Locust load test",
                "transcript": "My car had a front bumper dent near Indiranagar.",
            },
            name="POST /api/claims/",
        )
        if claim_resp.status_code != 201:
            return
        claim_id = claim_resp.json().get("id")

        # 4. Upload intent -> S3 PUT -> confirm
        intent_resp = self.client.post(
            "/api/v1/evidence/upload-intent",
            headers=self.headers,
            json={
                "claim_id": claim_id,
                "filename": f"locust_{tag}.jpg",
                "content_type": "image/jpeg",
                "max_bytes": 5 * 1024 * 1024,
            },
            name="POST /api/v1/evidence/upload-intent",
        )
        if intent_resp.status_code != 200:
            return
        intent = intent_resp.json()
        evidence_id = intent["evidence_id"]
        upload_url = intent.get("upload_url") or intent.get("url")
        if upload_url:
            self.client.put(
                upload_url,
                data=BytesIO(self.jpeg_bytes).getvalue(),
                headers={"Content-Type": "image/jpeg"},
                name="PUT s3-presigned-upload",
            )

        confirm_resp = self.client.post(
            f"/api/v1/evidence/{evidence_id}/confirm",
            headers=self.headers,
            json={"claimed_vehicle_type": "four_wheeler"},
            name="POST /api/v1/evidence/{id}/confirm",
        )
        if confirm_resp.status_code != 202:
            return
        job_id = confirm_resp.json().get("job_id")

        # 5. Job status poll
        self.client.get(
            f"/api/v1/evidence/jobs/{job_id}",
            headers=self.headers,
            name="GET /api/v1/evidence/jobs/{id}",
        )

        # 6. Dossier generation
        self.client.post(
            f"/api/claims/{claim_id}/report",
            headers=self.headers,
            json={},
            name="POST /api/claims/{id}/report",
        )
