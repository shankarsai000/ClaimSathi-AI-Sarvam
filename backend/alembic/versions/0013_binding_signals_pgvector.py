"""Multi-Modal Fraud Binding Signals & Multi-Hash + pgvector Near-Duplicate Table [S3.6][S3.7][G-12].

Revision ID: 0013_binding_signals_pgvector
Revises: 0012_capture_shots_quarantine
Create Date: 2026-12-21
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0013_binding_signals_pgvector"
down_revision: Union[str, None] = "0012_capture_shots_quarantine"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _pgvector_available() -> bool:
    conn = op.get_bind()
    found = conn.execute(
        sa.text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector' LIMIT 1")
    ).scalar()
    return bool(found)


def upgrade() -> None:
    op.add_column(
        "organisations",
        sa.Column(
            "cross_org_duplicate_sharing_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )

    has_vector = _pgvector_available()
    if has_vector:
        op.execute("CREATE EXTENSION IF NOT EXISTS vector;")
        embedding_col_sql = "vector(512)"
    else:
        # Local Windows PostgreSQL without pgvector DLL falls back cleanly to DOUBLE PRECISION[]
        # while CI (pgvector/pgvector:pg16) and production use native vector(512) + HNSW cosine index.
        embedding_col_sql = "DOUBLE PRECISION[]"

    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS evidence_fingerprints (
            evidence_id TEXT PRIMARY KEY,
            organisation_id TEXT NOT NULL DEFAULT 'ORG-DEFAULT' REFERENCES organisations(id) ON DELETE RESTRICT,
            claim_id TEXT REFERENCES claims(id) ON DELETE SET NULL,
            sha256 CHAR(64) NOT NULL,
            phash CHAR(16),
            dhash CHAR(16),
            whash CHAR(16),
            phash_mirrored CHAR(16),
            dhash_mirrored CHAR(16),
            whash_mirrored CHAR(16),
            embedding {embedding_col_sql},
            embedding_mirrored {embedding_col_sql},
            embedding_model TEXT NOT NULL DEFAULT 'claimsathi-mscale-rgb-grad-512-v1',
            device_fingerprint_hash TEXT,
            device_make TEXT,
            device_model TEXT,
            device_user_agent TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE INDEX IF NOT EXISTS idx_evidence_fingerprints_org_sha256
            ON evidence_fingerprints (organisation_id, sha256);
        CREATE INDEX IF NOT EXISTS idx_evidence_fingerprints_org_claim
            ON evidence_fingerprints (organisation_id, claim_id);
        CREATE INDEX IF NOT EXISTS idx_evidence_fingerprints_org_phash
            ON evidence_fingerprints (organisation_id, phash);
        """
    )

    if has_vector:
        op.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_evidence_fingerprints_embedding_hnsw
                ON evidence_fingerprints USING hnsw (embedding vector_cosine_ops);
            CREATE INDEX IF NOT EXISTS idx_evidence_fingerprints_embedding_mirrored_hnsw
                ON evidence_fingerprints USING hnsw (embedding_mirrored vector_cosine_ops);
            """
        )

    op.execute(
        """
        ALTER TABLE evidence_fingerprints ENABLE ROW LEVEL SECURITY;
        ALTER TABLE evidence_fingerprints FORCE ROW LEVEL SECURITY;

        DROP POLICY IF EXISTS evidence_fingerprints_app_select ON evidence_fingerprints;
        CREATE POLICY evidence_fingerprints_app_select ON evidence_fingerprints
            FOR SELECT TO claimsathi_app
            USING (
                current_app_role() = 'platform_admin'
                OR organisation_id = current_org_id()
            );

        DROP POLICY IF EXISTS evidence_fingerprints_app_insert ON evidence_fingerprints;
        CREATE POLICY evidence_fingerprints_app_insert ON evidence_fingerprints
            FOR INSERT TO claimsathi_app
            WITH CHECK (
                current_app_role() = 'platform_admin'
                OR organisation_id = current_org_id()
            );

        DROP POLICY IF EXISTS evidence_fingerprints_app_update ON evidence_fingerprints;
        CREATE POLICY evidence_fingerprints_app_update ON evidence_fingerprints
            FOR UPDATE TO claimsathi_app
            USING (
                current_app_role() = 'platform_admin'
                OR organisation_id = current_org_id()
            )
            WITH CHECK (
                current_app_role() = 'platform_admin'
                OR organisation_id = current_org_id()
            );

        DROP POLICY IF EXISTS evidence_fingerprints_app_delete ON evidence_fingerprints;
        CREATE POLICY evidence_fingerprints_app_delete ON evidence_fingerprints
            FOR DELETE TO claimsathi_app
            USING (
                current_app_role() = 'platform_admin'
                OR organisation_id = current_org_id()
            );

        GRANT SELECT, INSERT, UPDATE, DELETE ON evidence_fingerprints TO claimsathi_app;
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS evidence_fingerprints;")
    op.drop_column("organisations", "cross_org_duplicate_sharing_enabled")
