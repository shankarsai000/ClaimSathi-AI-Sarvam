"""Append-Only Hash-Chained Evidence Ledger & KMS-Signed WORM Heads [S3.1][G-08][A8].

Revision ID: 0010_evidence_ledger
Revises: 0009_cost_ledger_and_tracing
Create Date: 2026-12-21
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0010_evidence_ledger"
down_revision: Union[str, None] = "0009_cost_ledger_and_tracing"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        -- 1. Append-only hash-chained evidence_ledger
        CREATE TABLE IF NOT EXISTS evidence_ledger (
            seq BIGSERIAL PRIMARY KEY,
            entry_id UUID NOT NULL UNIQUE,
            organisation_id TEXT NOT NULL DEFAULT 'ORG-DEFAULT' REFERENCES organisations(id) ON DELETE RESTRICT,
            claim_id TEXT REFERENCES claims(id) ON DELETE SET NULL,
            event_type TEXT NOT NULL CHECK (
                event_type IN (
                    'evidence_captured',
                    'evidence_quarantined',
                    'evidence_verdict',
                    'statement_recorded',
                    'statement_confirmed',
                    'consent_recorded',
                    'consent_withdrawn',
                    'dossier_generated',
                    'manual_override'
                )
            ),
            actor_id TEXT NOT NULL,
            payload_canonical_json JSONB NOT NULL,
            payload_sha256 CHAR(64) NOT NULL,
            prev_entry_hash CHAR(64) NOT NULL,
            entry_hash CHAR(64) NOT NULL UNIQUE,
            recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE INDEX IF NOT EXISTS idx_evidence_ledger_org_seq
            ON evidence_ledger (organisation_id, seq DESC);
        CREATE INDEX IF NOT EXISTS idx_evidence_ledger_claim_seq
            ON evidence_ledger (claim_id, seq DESC);
        CREATE INDEX IF NOT EXISTS idx_evidence_ledger_event_type
            ON evidence_ledger (event_type, recorded_at DESC);

        -- 2. KMS-signed ledger head anchors mirrored to WORM S3
        CREATE TABLE IF NOT EXISTS evidence_ledger_heads (
            head_id UUID PRIMARY KEY,
            head_seq BIGINT NOT NULL REFERENCES evidence_ledger(seq) ON DELETE RESTRICT,
            head_hash CHAR(64) NOT NULL,
            kms_key_id TEXT NOT NULL,
            signature_b64 TEXT NOT NULL,
            tsa_token_b64 TEXT,
            worm_s3_key TEXT NOT NULL UNIQUE,
            signed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE INDEX IF NOT EXISTS idx_evidence_ledger_heads_seq
            ON evidence_ledger_heads (head_seq DESC);

        -- 3. Hard DB-level immutability triggers (reject UPDATE/DELETE/TRUNCATE even for owner/DBA)
        CREATE OR REPLACE FUNCTION prevent_evidence_ledger_mutation()
        RETURNS TRIGGER AS $$
        BEGIN
            RAISE EXCEPTION 'evidence_ledger is strictly append-only; UPDATE, DELETE, and TRUNCATE are forbidden'
                USING ERRCODE = '42501';
        END;
        $$ LANGUAGE plpgsql;

        DROP TRIGGER IF EXISTS trg_block_evidence_ledger_mutation ON evidence_ledger;
        CREATE TRIGGER trg_block_evidence_ledger_mutation
            BEFORE UPDATE OR DELETE ON evidence_ledger
            FOR EACH ROW EXECUTE FUNCTION prevent_evidence_ledger_mutation();

        DROP TRIGGER IF EXISTS trg_block_evidence_ledger_truncate ON evidence_ledger;
        CREATE TRIGGER trg_block_evidence_ledger_truncate
            BEFORE TRUNCATE ON evidence_ledger
            FOR EACH STATEMENT EXECUTE FUNCTION prevent_evidence_ledger_mutation();

        DROP TRIGGER IF EXISTS trg_block_evidence_ledger_heads_mutation ON evidence_ledger_heads;
        CREATE TRIGGER trg_block_evidence_ledger_heads_mutation
            BEFORE UPDATE OR DELETE ON evidence_ledger_heads
            FOR EACH ROW EXECUTE FUNCTION prevent_evidence_ledger_mutation();

        DROP TRIGGER IF EXISTS trg_block_evidence_ledger_heads_truncate ON evidence_ledger_heads;
        CREATE TRIGGER trg_block_evidence_ledger_heads_truncate
            BEFORE TRUNCATE ON evidence_ledger_heads
            FOR EACH STATEMENT EXECUTE FUNCTION prevent_evidence_ledger_mutation();

        -- 4. Force RLS & Least-Privilege Grants (NO UPDATE / DELETE / TRUNCATE)
        ALTER TABLE evidence_ledger ENABLE ROW LEVEL SECURITY;
        ALTER TABLE evidence_ledger FORCE ROW LEVEL SECURITY;
        ALTER TABLE evidence_ledger_heads ENABLE ROW LEVEL SECURITY;
        ALTER TABLE evidence_ledger_heads FORCE ROW LEVEL SECURITY;

        DROP POLICY IF EXISTS evidence_ledger_app_select ON evidence_ledger;
        CREATE POLICY evidence_ledger_app_select ON evidence_ledger
            FOR SELECT TO claimsathi_app
            USING (
                current_app_role() = 'platform_admin'
                OR (
                    organisation_id = current_org_id()
                    AND (
                        current_app_role() IN ('org_admin', 'adjuster', 'surveyor', 'reviewer', 'auditor_readonly')
                        OR (
                            current_app_role() = 'claimant'
                            AND (
                                actor_id = current_user_id()
                                OR EXISTS (
                                    SELECT 1 FROM claims c
                                    WHERE c.id = evidence_ledger.claim_id
                                      AND c.customer_id = current_user_id()
                                )
                            )
                        )
                    )
                )
            );

        DROP POLICY IF EXISTS evidence_ledger_app_insert ON evidence_ledger;
        CREATE POLICY evidence_ledger_app_insert ON evidence_ledger
            FOR INSERT TO claimsathi_app
            WITH CHECK (
                current_app_role() = 'platform_admin'
                OR organisation_id = current_org_id()
            );

        DROP POLICY IF EXISTS evidence_ledger_heads_app_select ON evidence_ledger_heads;
        CREATE POLICY evidence_ledger_heads_app_select ON evidence_ledger_heads
            FOR SELECT TO claimsathi_app
            USING (TRUE);

        DROP POLICY IF EXISTS evidence_ledger_heads_app_insert ON evidence_ledger_heads;
        CREATE POLICY evidence_ledger_heads_app_insert ON evidence_ledger_heads
            FOR INSERT TO claimsathi_app
            WITH CHECK (TRUE);

        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'claimsathi_app') THEN
                REVOKE ALL ON TABLE evidence_ledger, evidence_ledger_heads FROM claimsathi_app;
                GRANT SELECT, INSERT ON TABLE evidence_ledger, evidence_ledger_heads TO claimsathi_app;
                GRANT USAGE, SELECT ON SEQUENCE evidence_ledger_seq_seq TO claimsathi_app;
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                REVOKE ALL ON TABLE evidence_ledger, evidence_ledger_heads FROM authenticated;
                GRANT SELECT, INSERT ON TABLE evidence_ledger, evidence_ledger_heads TO authenticated;
                GRANT USAGE, SELECT ON SEQUENCE evidence_ledger_seq_seq TO authenticated;
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TRIGGER IF EXISTS trg_block_evidence_ledger_heads_truncate ON evidence_ledger_heads;
        DROP TRIGGER IF EXISTS trg_block_evidence_ledger_heads_mutation ON evidence_ledger_heads;
        DROP TRIGGER IF EXISTS trg_block_evidence_ledger_truncate ON evidence_ledger;
        DROP TRIGGER IF EXISTS trg_block_evidence_ledger_mutation ON evidence_ledger;
        DROP FUNCTION IF EXISTS prevent_evidence_ledger_mutation();

        DROP POLICY IF EXISTS evidence_ledger_heads_app_insert ON evidence_ledger_heads;
        DROP POLICY IF EXISTS evidence_ledger_heads_app_select ON evidence_ledger_heads;
        ALTER TABLE evidence_ledger_heads DISABLE ROW LEVEL SECURITY;

        DROP POLICY IF EXISTS evidence_ledger_app_insert ON evidence_ledger;
        DROP POLICY IF EXISTS evidence_ledger_app_select ON evidence_ledger;
        ALTER TABLE evidence_ledger DISABLE ROW LEVEL SECURITY;

        DROP INDEX IF EXISTS idx_evidence_ledger_heads_seq;
        DROP TABLE IF EXISTS evidence_ledger_heads CASCADE;

        DROP INDEX IF EXISTS idx_evidence_ledger_event_type;
        DROP INDEX IF EXISTS idx_evidence_ledger_claim_seq;
        DROP INDEX IF EXISTS idx_evidence_ledger_org_seq;
        DROP TABLE IF EXISTS evidence_ledger CASCADE;
        """
    )
