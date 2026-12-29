"""Claim State Machine, Transactional Outbox & Signed Insurer Callbacks [S2.5][S2.6][G-09].

Revision ID: 0006_claim_state_machine_outbox
Revises: 0005_evidence_job_queue
Create Date: 2026-12-08
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0006_claim_state_machine_outbox"
down_revision: Union[str, None] = "0005_evidence_job_queue"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        -- 1. Canonical Claim States lookup table (S2.5)
        CREATE TABLE IF NOT EXISTS claim_states (
            state TEXT PRIMARY KEY,
            is_terminal BOOLEAN NOT NULL DEFAULT FALSE,
            display_order INTEGER NOT NULL,
            description TEXT NOT NULL
        );

        INSERT INTO claim_states (state, is_terminal, display_order, description) VALUES
            ('draft', FALSE, 1, 'Initial unconfirmed draft'),
            ('intake_in_progress', FALSE, 2, 'Multilingual voice/text slot capture in progress'),
            ('intake_confirmed', FALSE, 3, 'Customer reviewed and confirmed core claim details'),
            ('evidence_pending', FALSE, 4, 'Awaiting uploaded or guided live-camera evidence'),
            ('verification_in_progress', FALSE, 5, 'Async 5-stage evidence verification executing'),
            ('dossier_ready', FALSE, 6, '9-Section PDF Dossier & Canonical JSON generated'),
            ('queued_for_submission', FALSE, 7, 'Enqueued atomically in transactional outbox for insurer adapter'),
            ('submitted_to_insurer', FALSE, 8, 'Delivered via InsurerAdapter and acknowledged at transport layer'),
            ('acknowledged_by_insurer', FALSE, 9, 'Insurer webhook confirmed receipt & claim reference'),
            ('under_surveyor_review', FALSE, 10, 'Assigned insurer surveyor inspecting evidence & assessment'),
            ('approved_for_settlement', TRUE, 11, 'Insurer approved claim for settlement'),
            ('requires_action', FALSE, 12, 'Human adjuster / claimant / surveyor intervention required'),
            ('closed_declined_human', TRUE, 13, 'Explicitly declined & closed by human adjuster or org_admin'),
            ('withdrawn', TRUE, 14, 'Claim withdrawn or archived by authorized actor')
        ON CONFLICT (state) DO UPDATE SET
            is_terminal = EXCLUDED.is_terminal,
            display_order = EXCLUDED.display_order,
            description = EXCLUDED.description;

        -- Normalize any legacy pre-S2.5 claim statuses before adding FK constraint
        UPDATE claims
        SET status = CASE status
            WHEN 'pending_info' THEN 'intake_in_progress'
            WHEN 'confirmed' THEN 'intake_confirmed'
            WHEN 'screened' THEN 'verification_in_progress'
            WHEN 'report_generated' THEN 'dossier_ready'
            WHEN 'submitted' THEN 'submitted_to_insurer'
            WHEN 'archived' THEN 'withdrawn'
            ELSE status
        END;

        ALTER TABLE claims
            DROP CONSTRAINT IF EXISTS claims_status_fkey;
        ALTER TABLE claims
            ADD CONSTRAINT claims_status_fkey
            FOREIGN KEY (status) REFERENCES claim_states(state) ON DELETE RESTRICT;

        -- Extend claim_status_events for auditability of state transitions
        ALTER TABLE claim_status_events
            ADD COLUMN IF NOT EXISTS from_status TEXT;
        ALTER TABLE claim_status_events
            ADD COLUMN IF NOT EXISTS actor_id TEXT;
        ALTER TABLE claim_status_events
            ADD COLUMN IF NOT EXISTS actor_role TEXT;
        ALTER TABLE claim_status_events
            ADD COLUMN IF NOT EXISTS reason TEXT;

        -- 2. Transactional Outbox Events (S2.6)
        CREATE TABLE IF NOT EXISTS outbox_events (
            outbox_id UUID PRIMARY KEY,
            organisation_id TEXT NOT NULL DEFAULT 'ORG-DEFAULT' REFERENCES organisations(id) ON DELETE RESTRICT,
            aggregate_id TEXT NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
            event_type TEXT NOT NULL DEFAULT 'claim.dossier.submit',
            recipient_adapter TEXT NOT NULL,
            idempotency_key TEXT UNIQUE NOT NULL,
            payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            status TEXT NOT NULL DEFAULT 'pending' CHECK (
                status IN ('pending', 'processing', 'dispatched', 'failed_retryable', 'dead_letter')
            ),
            attempts INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 5,
            next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            locked_by TEXT,
            lease_expires_at TIMESTAMPTZ,
            last_error TEXT,
            submission_id TEXT,
            external_reference TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_outbox_events_ready
            ON outbox_events(status, next_attempt_at, created_at);
        CREATE INDEX IF NOT EXISTS idx_outbox_events_org
            ON outbox_events(organisation_id);
        CREATE INDEX IF NOT EXISTS idx_outbox_events_aggregate
            ON outbox_events(aggregate_id);

        -- 3. Insurer Webhook Callbacks (S2.6 — Replay & Idempotency Store)
        CREATE TABLE IF NOT EXISTS insurer_callbacks (
            callback_id UUID PRIMARY KEY,
            organisation_id TEXT NOT NULL DEFAULT 'ORG-DEFAULT' REFERENCES organisations(id) ON DELETE RESTRICT,
            claim_id TEXT REFERENCES claims(id) ON DELETE SET NULL,
            submission_id TEXT,
            adapter_id TEXT NOT NULL,
            external_event_id TEXT UNIQUE NOT NULL,
            event_status TEXT NOT NULL,
            event_timestamp TIMESTAMPTZ NOT NULL,
            payload_hash TEXT NOT NULL,
            payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            signature_valid BOOLEAN NOT NULL DEFAULT FALSE,
            applied BOOLEAN NOT NULL DEFAULT FALSE,
            rejection_reason TEXT,
            received_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_insurer_callbacks_claim
            ON insurer_callbacks(claim_id);
        CREATE INDEX IF NOT EXISTS idx_insurer_callbacks_submission
            ON insurer_callbacks(submission_id);
        CREATE INDEX IF NOT EXISTS idx_insurer_callbacks_adapter
            ON insurer_callbacks(adapter_id);

        -- 4. RLS & Least-Privilege Grants
        ALTER TABLE outbox_events ENABLE ROW LEVEL SECURITY;
        ALTER TABLE outbox_events FORCE ROW LEVEL SECURITY;
        ALTER TABLE insurer_callbacks ENABLE ROW LEVEL SECURITY;
        ALTER TABLE insurer_callbacks FORCE ROW LEVEL SECURITY;

        DROP POLICY IF EXISTS outbox_events_app_select ON outbox_events;
        CREATE POLICY outbox_events_app_select ON outbox_events
            FOR SELECT TO claimsathi_app
            USING (
                current_app_role() = 'platform_admin'
                OR (
                    organisation_id = current_org_id()
                    AND (
                        current_app_role() IN ('org_admin', 'adjuster', 'surveyor', 'reviewer', 'auditor_readonly')
                        OR (
                            current_app_role() = 'claimant'
                            AND EXISTS (
                                SELECT 1 FROM claims c
                                WHERE c.id = outbox_events.aggregate_id
                                  AND c.customer_id = current_user_id()
                            )
                        )
                    )
                )
            );

        DROP POLICY IF EXISTS outbox_events_app_insert ON outbox_events;
        CREATE POLICY outbox_events_app_insert ON outbox_events
            FOR INSERT TO claimsathi_app
            WITH CHECK (
                current_app_role() = 'platform_admin'
                OR (
                    organisation_id = current_org_id()
                    AND (
                        current_app_role() IN ('org_admin', 'adjuster', 'surveyor', 'reviewer')
                        OR (
                            current_app_role() = 'claimant'
                            AND EXISTS (
                                SELECT 1 FROM claims c
                                WHERE c.id = outbox_events.aggregate_id
                                  AND c.customer_id = current_user_id()
                            )
                        )
                    )
                )
            );

        DROP POLICY IF EXISTS outbox_events_app_update ON outbox_events;
        CREATE POLICY outbox_events_app_update ON outbox_events
            FOR UPDATE TO claimsathi_app
            USING (
                current_app_role() = 'platform_admin'
                OR (
                    organisation_id = current_org_id()
                    AND current_app_role() IN ('org_admin', 'adjuster', 'surveyor', 'reviewer')
                )
            )
            WITH CHECK (
                current_app_role() = 'platform_admin'
                OR (
                    organisation_id = current_org_id()
                    AND current_app_role() IN ('org_admin', 'adjuster', 'surveyor', 'reviewer')
                )
            );

        DROP POLICY IF EXISTS insurer_callbacks_app_select ON insurer_callbacks;
        CREATE POLICY insurer_callbacks_app_select ON insurer_callbacks
            FOR SELECT TO claimsathi_app
            USING (
                current_app_role() = 'platform_admin'
                OR (
                    organisation_id = current_org_id()
                    AND (
                        current_app_role() IN ('org_admin', 'adjuster', 'surveyor', 'reviewer', 'auditor_readonly')
                        OR (
                            current_app_role() = 'claimant'
                            AND EXISTS (
                                SELECT 1 FROM claims c
                                WHERE c.id = insurer_callbacks.claim_id
                                  AND c.customer_id = current_user_id()
                            )
                        )
                    )
                )
            );

        DROP POLICY IF EXISTS insurer_callbacks_app_insert ON insurer_callbacks;
        CREATE POLICY insurer_callbacks_app_insert ON insurer_callbacks
            FOR INSERT TO claimsathi_app
            WITH CHECK (
                current_app_role() = 'platform_admin'
                OR (
                    organisation_id = current_org_id()
                    AND current_app_role() IN ('org_admin', 'adjuster', 'surveyor', 'reviewer')
                )
            );

        GRANT SELECT ON claim_states TO claimsathi_app;
        GRANT SELECT ON claim_states TO authenticated;
        GRANT SELECT, INSERT, UPDATE, DELETE ON outbox_events, insurer_callbacks TO claimsathi_app;
        GRANT SELECT, INSERT, UPDATE, DELETE ON outbox_events, insurer_callbacks TO authenticated;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP POLICY IF EXISTS insurer_callbacks_app_insert ON insurer_callbacks;
        DROP POLICY IF EXISTS insurer_callbacks_app_select ON insurer_callbacks;
        ALTER TABLE insurer_callbacks DISABLE ROW LEVEL SECURITY;

        DROP POLICY IF EXISTS outbox_events_app_update ON outbox_events;
        DROP POLICY IF EXISTS outbox_events_app_insert ON outbox_events;
        DROP POLICY IF EXISTS outbox_events_app_select ON outbox_events;
        ALTER TABLE outbox_events DISABLE ROW LEVEL SECURITY;

        DROP INDEX IF EXISTS idx_insurer_callbacks_adapter;
        DROP INDEX IF EXISTS idx_insurer_callbacks_submission;
        DROP INDEX IF EXISTS idx_insurer_callbacks_claim;
        DROP TABLE IF EXISTS insurer_callbacks CASCADE;

        DROP INDEX IF EXISTS idx_outbox_events_aggregate;
        DROP INDEX IF EXISTS idx_outbox_events_org;
        DROP INDEX IF EXISTS idx_outbox_events_ready;
        DROP TABLE IF EXISTS outbox_events CASCADE;

        ALTER TABLE claim_status_events DROP COLUMN IF EXISTS reason;
        ALTER TABLE claim_status_events DROP COLUMN IF EXISTS actor_role;
        ALTER TABLE claim_status_events DROP COLUMN IF EXISTS actor_id;
        ALTER TABLE claim_status_events DROP COLUMN IF EXISTS from_status;

        ALTER TABLE claims DROP CONSTRAINT IF EXISTS claims_status_fkey;
        DROP TABLE IF EXISTS claim_states CASCADE;
        """
    )
