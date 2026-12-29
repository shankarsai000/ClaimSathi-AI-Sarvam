"""Claim Cost Ledger, W3C Trace Context Columns & Atomic Claim ID Sequence [S2.10][G-17].

Revision ID: 0009_cost_ledger_and_tracing
Revises: 0008_auth_hardening
Create Date: 2026-12-20
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0009_cost_ledger_and_tracing"
down_revision: Union[str, None] = "0008_auth_hardening"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        -- 1. W3C Trace Context propagation columns on async worker & outbox tables
        ALTER TABLE evidence_jobs
            ADD COLUMN IF NOT EXISTS trace_context JSONB NOT NULL DEFAULT '{}'::jsonb;
        ALTER TABLE outbox_events
            ADD COLUMN IF NOT EXISTS trace_context JSONB NOT NULL DEFAULT '{}'::jsonb;

        -- 2. Atomic PostgreSQL sequence for CS-2026-XXXXXX claim IDs (safe under 50x concurrency)
        CREATE SEQUENCE IF NOT EXISTS cs_claim_id_seq START WITH 124 INCREMENT BY 1;

        DO $$
        DECLARE
            max_existing INTEGER;
        BEGIN
            SELECT COALESCE(MAX(
                CASE
                    WHEN id ~ '^CS-2026-[0-9]+$' THEN CAST(SPLIT_PART(id, '-', 3) AS INTEGER)
                    ELSE 0
                END
            ), 0) INTO max_existing
            FROM claims;

            IF max_existing >= 124 THEN
                PERFORM setval('cs_claim_id_seq', max_existing + 1, false);
            END IF;
        END $$;

        -- 3. Per-Claim Cost Ledger table
        CREATE TABLE IF NOT EXISTS claim_cost_ledger (
            entry_id TEXT PRIMARY KEY,
            organisation_id TEXT NOT NULL DEFAULT 'ORG-DEFAULT' REFERENCES organisations(id) ON DELETE RESTRICT,
            claim_id TEXT REFERENCES claims(id) ON DELETE SET NULL,
            stage TEXT NOT NULL CHECK (
                stage IN ('stt', 'llm_slots', 'tts', 'vision_worker', 'storage', 'sms_whatsapp', 'digilocker')
            ),
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            units DOUBLE PRECISION NOT NULL DEFAULT 0 CHECK (units >= 0),
            unit_cost_inr NUMERIC(12, 6) NOT NULL DEFAULT 0 CHECK (unit_cost_inr >= 0),
            total_cost_inr NUMERIC(12, 6) NOT NULL DEFAULT 0 CHECK (total_cost_inr >= 0),
            trace_id TEXT,
            recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE INDEX IF NOT EXISTS idx_claim_cost_ledger_org_recorded
            ON claim_cost_ledger (organisation_id, recorded_at DESC);
        CREATE INDEX IF NOT EXISTS idx_claim_cost_ledger_claim
            ON claim_cost_ledger (claim_id, recorded_at DESC);
        CREATE INDEX IF NOT EXISTS idx_claim_cost_ledger_stage
            ON claim_cost_ledger (stage, recorded_at DESC);
        CREATE INDEX IF NOT EXISTS idx_claim_cost_ledger_trace
            ON claim_cost_ledger (trace_id) WHERE trace_id IS NOT NULL;

        -- 4. RLS & Least-Privilege Grants
        ALTER TABLE claim_cost_ledger ENABLE ROW LEVEL SECURITY;
        ALTER TABLE claim_cost_ledger FORCE ROW LEVEL SECURITY;

        DROP POLICY IF EXISTS claim_cost_ledger_app_select ON claim_cost_ledger;
        CREATE POLICY claim_cost_ledger_app_select ON claim_cost_ledger
            FOR SELECT TO claimsathi_app
            USING (
                current_app_role() = 'platform_admin'
                OR (
                    organisation_id = current_org_id()
                    AND current_app_role() IN ('org_admin', 'adjuster', 'surveyor', 'reviewer', 'auditor_readonly')
                )
            );

        DROP POLICY IF EXISTS claim_cost_ledger_app_insert ON claim_cost_ledger;
        CREATE POLICY claim_cost_ledger_app_insert ON claim_cost_ledger
            FOR INSERT TO claimsathi_app
            WITH CHECK (
                current_app_role() = 'platform_admin'
                OR organisation_id = current_org_id()
            );

        DROP POLICY IF EXISTS claim_cost_ledger_app_delete ON claim_cost_ledger;
        CREATE POLICY claim_cost_ledger_app_delete ON claim_cost_ledger
            FOR DELETE TO claimsathi_app
            USING (
                current_app_role() = 'platform_admin'
                OR (
                    organisation_id = current_org_id()
                    AND current_app_role() = 'org_admin'
                )
            );

        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'claimsathi_app') THEN
                GRANT SELECT, INSERT, DELETE ON TABLE claim_cost_ledger TO claimsathi_app;
                GRANT USAGE, SELECT ON SEQUENCE cs_claim_id_seq TO claimsathi_app;
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                GRANT SELECT, INSERT, DELETE ON TABLE claim_cost_ledger TO authenticated;
                GRANT USAGE, SELECT ON SEQUENCE cs_claim_id_seq TO authenticated;
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP POLICY IF EXISTS claim_cost_ledger_app_delete ON claim_cost_ledger;
        DROP POLICY IF EXISTS claim_cost_ledger_app_insert ON claim_cost_ledger;
        DROP POLICY IF EXISTS claim_cost_ledger_app_select ON claim_cost_ledger;
        ALTER TABLE claim_cost_ledger DISABLE ROW LEVEL SECURITY;

        DROP INDEX IF EXISTS idx_claim_cost_ledger_trace;
        DROP INDEX IF EXISTS idx_claim_cost_ledger_stage;
        DROP INDEX IF EXISTS idx_claim_cost_ledger_claim;
        DROP INDEX IF EXISTS idx_claim_cost_ledger_org_recorded;
        DROP TABLE IF EXISTS claim_cost_ledger CASCADE;

        DROP SEQUENCE IF EXISTS cs_claim_id_seq;

        ALTER TABLE outbox_events DROP COLUMN IF EXISTS trace_context;
        ALTER TABLE evidence_jobs DROP COLUMN IF EXISTS trace_context;
        """
    )
