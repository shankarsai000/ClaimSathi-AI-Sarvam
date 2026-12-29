"""Guided Live Capture Shots, Quarantine Policy & Resumable Uploads [S3.4][S3.5][S3.11].

Revision ID: 0012_capture_shots_quarantine
Revises: 0011_signed_dossier_cert_pack
Create Date: 2026-12-21
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0012_capture_shots_quarantine"
down_revision: Union[str, None] = "0011_signed_dossier_cert_pack"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_EVIDENCE_ASSET_COLUMNS = (
    ("shot_role", sa.Text(), None),
    ("parent_wide_evidence_id", sa.Text(), None),
    ("capture_source", sa.Text(), "'gallery_upload'"),
    ("captured_at_client", sa.DateTime(timezone=True), None),
    ("received_at_server", sa.DateTime(timezone=True), None),
    ("client_sha256", sa.CHAR(64), None),
    ("delayed_upload", sa.Boolean(), "false"),
    ("upload_delay_seconds", sa.Integer(), None),
    ("client_geo_lat", sa.Float(), None),
    ("client_geo_lon", sa.Float(), None),
    ("quarantined", sa.Boolean(), "false"),
    ("quarantine_reason_code", sa.Text(), None),
    ("quarantine_storage_key", sa.Text(), None),
    ("fast_track_eligible", sa.Boolean(), "true"),
)


def upgrade() -> None:
    for col_name, col_type, server_default in _EVIDENCE_ASSET_COLUMNS:
        kwargs = {"nullable": server_default is None}
        if server_default is not None:
            kwargs["server_default"] = sa.text(server_default)
        op.add_column("evidence_assets", sa.Column(col_name, col_type, **kwargs))

    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_evidence_assets_quarantined
            ON evidence_assets (organisation_id, quarantined)
            WHERE quarantined = TRUE;

        CREATE TABLE IF NOT EXISTS evidence_resumable_uploads (
            upload_id TEXT PRIMARY KEY,
            evidence_id TEXT NOT NULL,
            organisation_id TEXT NOT NULL DEFAULT 'ORG-DEFAULT' REFERENCES organisations(id) ON DELETE RESTRICT,
            claim_id TEXT REFERENCES claims(id) ON DELETE SET NULL,
            created_by_user_id TEXT NOT NULL,
            filename TEXT NOT NULL,
            content_type TEXT NOT NULL,
            total_bytes BIGINT NOT NULL,
            chunk_size_bytes INTEGER NOT NULL,
            uploaded_offset BIGINT NOT NULL DEFAULT 0,
            received_parts_json JSONB NOT NULL DEFAULT '[]'::jsonb,
            storage_bucket TEXT NOT NULL,
            storage_key TEXT NOT NULL,
            client_sha256 CHAR(64),
            shot_role TEXT,
            parent_wide_evidence_id TEXT,
            capture_source TEXT NOT NULL DEFAULT 'live_camera',
            capture_session_id TEXT,
            captured_at_client TIMESTAMPTZ,
            client_geo_lat DOUBLE PRECISION,
            client_geo_lon DOUBLE PRECISION,
            status TEXT NOT NULL DEFAULT 'in_progress',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_resumable_uploads_org_claim
            ON evidence_resumable_uploads (organisation_id, claim_id, status);

        ALTER TABLE evidence_resumable_uploads ENABLE ROW LEVEL SECURITY;
        ALTER TABLE evidence_resumable_uploads FORCE ROW LEVEL SECURITY;

        DROP POLICY IF EXISTS evidence_resumable_uploads_app_select ON evidence_resumable_uploads;
        CREATE POLICY evidence_resumable_uploads_app_select ON evidence_resumable_uploads
            FOR SELECT TO claimsathi_app
            USING (
                current_app_role() = 'platform_admin'
                OR (
                    organisation_id = current_org_id()
                    AND (
                        current_app_role() IN ('org_admin', 'adjuster', 'surveyor', 'reviewer', 'auditor_readonly')
                        OR (current_app_role() = 'claimant' AND created_by_user_id = current_user_id())
                    )
                )
            );

        DROP POLICY IF EXISTS evidence_resumable_uploads_app_insert ON evidence_resumable_uploads;
        CREATE POLICY evidence_resumable_uploads_app_insert ON evidence_resumable_uploads
            FOR INSERT TO claimsathi_app
            WITH CHECK (
                current_app_role() = 'platform_admin'
                OR (
                    organisation_id = current_org_id()
                    AND (
                        current_app_role() IN ('org_admin', 'adjuster', 'surveyor', 'reviewer')
                        OR (current_app_role() = 'claimant' AND created_by_user_id = current_user_id())
                    )
                )
            );

        DROP POLICY IF EXISTS evidence_resumable_uploads_app_update ON evidence_resumable_uploads;
        CREATE POLICY evidence_resumable_uploads_app_update ON evidence_resumable_uploads
            FOR UPDATE TO claimsathi_app
            USING (
                current_app_role() = 'platform_admin'
                OR (
                    organisation_id = current_org_id()
                    AND (
                        current_app_role() IN ('org_admin', 'adjuster', 'surveyor', 'reviewer')
                        OR (current_app_role() = 'claimant' AND created_by_user_id = current_user_id())
                    )
                )
            )
            WITH CHECK (
                current_app_role() = 'platform_admin'
                OR (
                    organisation_id = current_org_id()
                    AND (
                        current_app_role() IN ('org_admin', 'adjuster', 'surveyor', 'reviewer')
                        OR (current_app_role() = 'claimant' AND created_by_user_id = current_user_id())
                    )
                )
            );

        DROP POLICY IF EXISTS evidence_resumable_uploads_app_delete ON evidence_resumable_uploads;
        CREATE POLICY evidence_resumable_uploads_app_delete ON evidence_resumable_uploads
            FOR DELETE TO claimsathi_app
            USING (
                current_app_role() = 'platform_admin'
                OR (
                    organisation_id = current_org_id()
                    AND (
                        current_app_role() IN ('org_admin', 'reviewer')
                        OR (current_app_role() = 'claimant' AND created_by_user_id = current_user_id())
                    )
                )
            );

        GRANT SELECT, INSERT, UPDATE, DELETE ON evidence_resumable_uploads TO claimsathi_app;
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS evidence_resumable_uploads;")
    op.execute("DROP INDEX IF EXISTS idx_evidence_assets_quarantined;")
    for col_name, _, _ in reversed(_EVIDENCE_ASSET_COLUMNS):
        op.drop_column("evidence_assets", col_name)
