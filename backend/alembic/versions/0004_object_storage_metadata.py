"""Object Storage WORM Metadata & Dual-Bucket Columns [S2.4][G-08].

Revision ID: 0004_object_storage_metadata
Revises: 0003_org_tenancy_and_app_rls
Create Date: 2026-12-08
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0004_object_storage_metadata"
down_revision: Union[str, None] = "0003_org_tenancy_and_app_rls"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE evidence_assets
            ADD COLUMN IF NOT EXISTS storage_bucket TEXT,
            ADD COLUMN IF NOT EXISTS storage_key TEXT,
            ADD COLUMN IF NOT EXISTS object_version_id TEXT,
            ADD COLUMN IF NOT EXISTS object_lock_mode TEXT,
            ADD COLUMN IF NOT EXISTS object_lock_retain_until TEXT,
            ADD COLUMN IF NOT EXISTS server_sha256 TEXT,
            ADD COLUMN IF NOT EXISTS erasure_status TEXT NOT NULL DEFAULT 'active',
            ADD COLUMN IF NOT EXISTS erased_at TEXT;

        CREATE INDEX IF NOT EXISTS idx_evidence_assets_storage_key ON evidence_assets(storage_key);

        ALTER TABLE reports
            ADD COLUMN IF NOT EXISTS storage_bucket TEXT,
            ADD COLUMN IF NOT EXISTS storage_key TEXT,
            ADD COLUMN IF NOT EXISTS object_version_id TEXT;

        CREATE INDEX IF NOT EXISTS idx_reports_storage_key ON reports(storage_key);

        ALTER TABLE evidence_verifications
            ADD COLUMN IF NOT EXISTS storage_bucket TEXT,
            ADD COLUMN IF NOT EXISTS storage_key TEXT,
            ADD COLUMN IF NOT EXISTS object_version_id TEXT,
            ADD COLUMN IF NOT EXISTS object_lock_mode TEXT,
            ADD COLUMN IF NOT EXISTS object_lock_retain_until TEXT,
            ADD COLUMN IF NOT EXISTS erasure_status TEXT NOT NULL DEFAULT 'active',
            ADD COLUMN IF NOT EXISTS erased_at TEXT;

        CREATE INDEX IF NOT EXISTS idx_evidence_verifications_storage_key ON evidence_verifications(storage_key);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP INDEX IF EXISTS idx_evidence_verifications_storage_key;
        ALTER TABLE evidence_verifications
            DROP COLUMN IF EXISTS erased_at,
            DROP COLUMN IF EXISTS erasure_status,
            DROP COLUMN IF EXISTS object_lock_retain_until,
            DROP COLUMN IF EXISTS object_lock_mode,
            DROP COLUMN IF EXISTS object_version_id,
            DROP COLUMN IF EXISTS storage_key,
            DROP COLUMN IF EXISTS storage_bucket;

        DROP INDEX IF EXISTS idx_reports_storage_key;
        ALTER TABLE reports
            DROP COLUMN IF EXISTS object_version_id,
            DROP COLUMN IF EXISTS storage_key,
            DROP COLUMN IF EXISTS storage_bucket;

        DROP INDEX IF EXISTS idx_evidence_assets_storage_key;
        ALTER TABLE evidence_assets
            DROP COLUMN IF EXISTS erased_at,
            DROP COLUMN IF EXISTS erasure_status,
            DROP COLUMN IF EXISTS server_sha256,
            DROP COLUMN IF EXISTS object_lock_retain_until,
            DROP COLUMN IF EXISTS object_lock_mode,
            DROP COLUMN IF EXISTS object_version_id,
            DROP COLUMN IF EXISTS storage_key,
            DROP COLUMN IF EXISTS storage_bucket;
        """
    )
