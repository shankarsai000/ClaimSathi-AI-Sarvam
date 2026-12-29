"""Transactional PostgreSQL Evidence Job Queue, Upload Intents & Single-Verdict Uniqueness [S2.3][G-06].

Revision ID: 0005_evidence_job_queue
Revises: 0004_object_storage_metadata
Create Date: 2026-12-08
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0005_evidence_job_queue"
down_revision: Union[str, None] = "0004_object_storage_metadata"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS evidence_upload_intents (
            evidence_id TEXT PRIMARY KEY,
            organisation_id TEXT NOT NULL DEFAULT 'ORG-DEFAULT' REFERENCES organisations(id) ON DELETE RESTRICT,
            claim_id TEXT REFERENCES claims(id) ON DELETE SET NULL,
            created_by_user_id TEXT NOT NULL DEFAULT 'USR-100001',
            storage_bucket TEXT NOT NULL,
            storage_key TEXT NOT NULL,
            filename TEXT NOT NULL,
            content_type TEXT NOT NULL,
            max_bytes INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'confirmed', 'expired')),
            expires_at TIMESTAMPTZ NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            confirmed_at TIMESTAMPTZ
        );
        CREATE INDEX IF NOT EXISTS idx_evidence_upload_intents_org ON evidence_upload_intents(organisation_id);
        CREATE INDEX IF NOT EXISTS idx_evidence_upload_intents_claim ON evidence_upload_intents(claim_id);

        CREATE TABLE IF NOT EXISTS evidence_jobs (
            job_id UUID PRIMARY KEY,
            organisation_id TEXT NOT NULL DEFAULT 'ORG-DEFAULT' REFERENCES organisations(id) ON DELETE RESTRICT,
            claim_id TEXT REFERENCES claims(id) ON DELETE SET NULL,
            evidence_id TEXT NOT NULL,
            created_by_user_id TEXT NOT NULL DEFAULT 'USR-100001',
            idempotency_key TEXT UNIQUE NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued' CHECK (
                status IN ('queued', 'processing', 'succeeded', 'failed_retryable', 'dead_letter')
            ),
            current_stage TEXT NOT NULL DEFAULT 'queued',
            attempts INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 4,
            run_after TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            locked_by TEXT,
            lease_expires_at TIMESTAMPTZ,
            last_error TEXT,
            payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            result_verification_id TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_evidence_jobs_claim_ready
            ON evidence_jobs(status, run_after, created_at);
        CREATE INDEX IF NOT EXISTS idx_evidence_jobs_lease
            ON evidence_jobs(status, lease_expires_at);
        CREATE INDEX IF NOT EXISTS idx_evidence_jobs_org
            ON evidence_jobs(organisation_id);
        CREATE INDEX IF NOT EXISTS idx_evidence_jobs_evidence_id
            ON evidence_jobs(evidence_id);

        ALTER TABLE evidence_verifications
            ADD COLUMN IF NOT EXISTS evidence_id TEXT;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_evidence_verifications_evidence_id
            ON evidence_verifications(evidence_id)
            WHERE evidence_id IS NOT NULL;

        -- RLS & Grants for evidence_upload_intents and evidence_jobs
        ALTER TABLE evidence_upload_intents ENABLE ROW LEVEL SECURITY;
        ALTER TABLE evidence_upload_intents FORCE ROW LEVEL SECURITY;
        ALTER TABLE evidence_jobs ENABLE ROW LEVEL SECURITY;
        ALTER TABLE evidence_jobs FORCE ROW LEVEL SECURITY;
        """
    )

    for tbl in ("evidence_upload_intents", "evidence_jobs"):
        op.execute(
            f"""
            DROP POLICY IF EXISTS {tbl}_app_select ON {tbl};
            CREATE POLICY {tbl}_app_select ON {tbl}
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

            DROP POLICY IF EXISTS {tbl}_app_insert ON {tbl};
            CREATE POLICY {tbl}_app_insert ON {tbl}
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

            DROP POLICY IF EXISTS {tbl}_app_update ON {tbl};
            CREATE POLICY {tbl}_app_update ON {tbl}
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

            DROP POLICY IF EXISTS {tbl}_app_delete ON {tbl};
            CREATE POLICY {tbl}_app_delete ON {tbl}
                FOR DELETE TO claimsathi_app
                USING (
                    current_app_role() = 'platform_admin'
                    OR (
                        organisation_id = current_org_id()
                        AND (
                            current_app_role() IN ('org_admin', 'adjuster', 'surveyor', 'reviewer')
                            OR (current_app_role() = 'claimant' AND created_by_user_id = current_user_id())
                        )
                    )
                );
            """
        )

    op.execute(
        """
        GRANT SELECT, INSERT, UPDATE, DELETE ON evidence_upload_intents, evidence_jobs TO claimsathi_app;
        GRANT SELECT, INSERT, UPDATE, DELETE ON evidence_upload_intents, evidence_jobs TO authenticated;
        """
    )


def downgrade() -> None:
    for tbl in ("evidence_jobs", "evidence_upload_intents"):
        op.execute(
            f"""
            DROP POLICY IF EXISTS {tbl}_app_delete ON {tbl};
            DROP POLICY IF EXISTS {tbl}_app_update ON {tbl};
            DROP POLICY IF EXISTS {tbl}_app_insert ON {tbl};
            DROP POLICY IF EXISTS {tbl}_app_select ON {tbl};
            ALTER TABLE {tbl} DISABLE ROW LEVEL SECURITY;
            """
        )

    op.execute(
        """
        DROP INDEX IF EXISTS uq_evidence_verifications_evidence_id;
        ALTER TABLE evidence_verifications DROP COLUMN IF EXISTS evidence_id;

        DROP INDEX IF EXISTS idx_evidence_jobs_evidence_id;
        DROP INDEX IF EXISTS idx_evidence_jobs_org;
        DROP INDEX IF EXISTS idx_evidence_jobs_lease;
        DROP INDEX IF EXISTS idx_evidence_jobs_claim_ready;
        DROP TABLE IF EXISTS evidence_jobs CASCADE;

        DROP INDEX IF EXISTS idx_evidence_upload_intents_claim;
        DROP INDEX IF EXISTS idx_evidence_upload_intents_org;
        DROP TABLE IF EXISTS evidence_upload_intents CASCADE;
        """
    )
