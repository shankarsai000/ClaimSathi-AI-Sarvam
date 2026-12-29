"""Zero-Bypass Customer RLS Policies & Least-Privilege App Role [S2.1][G-07].

Revision ID: 0002_rls_zero_bypass
Revises: 0001_baseline_schema
Create Date: 2026-12-06
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0002_rls_zero_bypass"
down_revision: Union[str, None] = "0001_baseline_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

RLS_TABLES = (
    "users",
    "user_consents",
    "conversations",
    "claims",
    "claim_fields",
    "timeline_events",
    "evidence_assets",
    "evidence_checks",
    "reports",
    "claim_status_events",
    "capture_sessions",
    "insurer_submissions",
    "audit_logs",
)


def upgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                CREATE ROLE authenticated NOLOGIN;
            END IF;
        END
        $$;

        CREATE OR REPLACE FUNCTION current_customer_id() RETURNS TEXT AS $$
        BEGIN
            RETURN COALESCE(
                NULLIF(current_setting('app.current_customer_id', true), ''),
                NULLIF(current_setting('request.jwt.claim.sub', true), ''),
                (NULLIF(current_setting('request.jwt.claims', true), '')::jsonb ->> 'sub')
            );
        EXCEPTION WHEN OTHERS THEN
            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql STABLE;
        """
    )

    for tbl in RLS_TABLES:
        op.execute(
            f"""
            ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY;
            ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY;
            """
        )

    op.execute(
        """
        DROP POLICY IF EXISTS users_isolation_policy ON users;
        CREATE POLICY users_isolation_policy ON users
            FOR ALL TO authenticated
            USING (customer_id = current_customer_id())
            WITH CHECK (customer_id = current_customer_id());

        DROP POLICY IF EXISTS user_consents_isolation_policy ON user_consents;
        CREATE POLICY user_consents_isolation_policy ON user_consents
            FOR ALL TO authenticated
            USING (user_id = current_customer_id())
            WITH CHECK (user_id = current_customer_id());

        DROP POLICY IF EXISTS conversations_isolation_policy ON conversations;
        CREATE POLICY conversations_isolation_policy ON conversations
            FOR ALL TO authenticated
            USING (user_id = current_customer_id())
            WITH CHECK (user_id = current_customer_id());

        DROP POLICY IF EXISTS claims_isolation_policy ON claims;
        CREATE POLICY claims_isolation_policy ON claims
            FOR ALL TO authenticated
            USING (customer_id = current_customer_id())
            WITH CHECK (customer_id = current_customer_id());

        DROP POLICY IF EXISTS claim_fields_isolation_policy ON claim_fields;
        CREATE POLICY claim_fields_isolation_policy ON claim_fields
            FOR ALL TO authenticated
            USING (EXISTS (SELECT 1 FROM claims c WHERE c.id = claim_fields.claim_id AND c.customer_id = current_customer_id()))
            WITH CHECK (EXISTS (SELECT 1 FROM claims c WHERE c.id = claim_fields.claim_id AND c.customer_id = current_customer_id()));

        DROP POLICY IF EXISTS timeline_events_isolation_policy ON timeline_events;
        CREATE POLICY timeline_events_isolation_policy ON timeline_events
            FOR ALL TO authenticated
            USING (EXISTS (SELECT 1 FROM claims c WHERE c.id = timeline_events.claim_id AND c.customer_id = current_customer_id()))
            WITH CHECK (EXISTS (SELECT 1 FROM claims c WHERE c.id = timeline_events.claim_id AND c.customer_id = current_customer_id()));

        DROP POLICY IF EXISTS evidence_assets_isolation_policy ON evidence_assets;
        CREATE POLICY evidence_assets_isolation_policy ON evidence_assets
            FOR ALL TO authenticated
            USING (user_id = current_customer_id())
            WITH CHECK (user_id = current_customer_id());

        DROP POLICY IF EXISTS evidence_checks_isolation_policy ON evidence_checks;
        CREATE POLICY evidence_checks_isolation_policy ON evidence_checks
            FOR ALL TO authenticated
            USING (EXISTS (SELECT 1 FROM claims c WHERE c.id = evidence_checks.claim_id AND c.customer_id = current_customer_id()))
            WITH CHECK (EXISTS (SELECT 1 FROM claims c WHERE c.id = evidence_checks.claim_id AND c.customer_id = current_customer_id()));

        DROP POLICY IF EXISTS reports_isolation_policy ON reports;
        CREATE POLICY reports_isolation_policy ON reports
            FOR ALL TO authenticated
            USING (user_id = current_customer_id())
            WITH CHECK (user_id = current_customer_id());

        DROP POLICY IF EXISTS claim_status_events_isolation_policy ON claim_status_events;
        CREATE POLICY claim_status_events_isolation_policy ON claim_status_events
            FOR ALL TO authenticated
            USING (EXISTS (SELECT 1 FROM claims c WHERE c.id = claim_status_events.claim_id AND c.customer_id = current_customer_id()))
            WITH CHECK (EXISTS (SELECT 1 FROM claims c WHERE c.id = claim_status_events.claim_id AND c.customer_id = current_customer_id()));

        DROP POLICY IF EXISTS capture_sessions_isolation_policy ON capture_sessions;
        CREATE POLICY capture_sessions_isolation_policy ON capture_sessions
            FOR ALL TO authenticated
            USING (user_id = current_customer_id())
            WITH CHECK (user_id = current_customer_id());

        DROP POLICY IF EXISTS insurer_submissions_isolation_policy ON insurer_submissions;
        CREATE POLICY insurer_submissions_isolation_policy ON insurer_submissions
            FOR ALL TO authenticated
            USING (EXISTS (SELECT 1 FROM claims c WHERE c.id = insurer_submissions.claim_id AND c.customer_id = current_customer_id()))
            WITH CHECK (EXISTS (SELECT 1 FROM claims c WHERE c.id = insurer_submissions.claim_id AND c.customer_id = current_customer_id()));

        DROP POLICY IF EXISTS audit_logs_select_policy ON audit_logs;
        CREATE POLICY audit_logs_select_policy ON audit_logs
            FOR SELECT TO authenticated
            USING (user_id = current_customer_id());

        DROP POLICY IF EXISTS audit_logs_insert_policy ON audit_logs;
        CREATE POLICY audit_logs_insert_policy ON audit_logs
            FOR INSERT TO authenticated
            WITH CHECK (user_id = current_customer_id());

        GRANT USAGE ON SCHEMA public TO authenticated;
        GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO authenticated;
        GRANT SELECT, INSERT, UPDATE, DELETE ON
            users, user_consents, conversations, claims, claim_fields,
            timeline_events, evidence_assets, evidence_checks, reports,
            claim_status_events, capture_sessions, insurer_submissions,
            evidence_verifications
        TO authenticated;
        REVOKE ALL ON audit_logs FROM authenticated;
        GRANT SELECT, INSERT ON audit_logs TO authenticated;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP POLICY IF EXISTS audit_logs_insert_policy ON audit_logs;
        DROP POLICY IF EXISTS audit_logs_select_policy ON audit_logs;
        DROP POLICY IF EXISTS insurer_submissions_isolation_policy ON insurer_submissions;
        DROP POLICY IF EXISTS capture_sessions_isolation_policy ON capture_sessions;
        DROP POLICY IF EXISTS claim_status_events_isolation_policy ON claim_status_events;
        DROP POLICY IF EXISTS reports_isolation_policy ON reports;
        DROP POLICY IF EXISTS evidence_checks_isolation_policy ON evidence_checks;
        DROP POLICY IF EXISTS evidence_assets_isolation_policy ON evidence_assets;
        DROP POLICY IF EXISTS timeline_events_isolation_policy ON timeline_events;
        DROP POLICY IF EXISTS claim_fields_isolation_policy ON claim_fields;
        DROP POLICY IF EXISTS claims_isolation_policy ON claims;
        DROP POLICY IF EXISTS conversations_isolation_policy ON conversations;
        DROP POLICY IF EXISTS user_consents_isolation_policy ON user_consents;
        DROP POLICY IF EXISTS users_isolation_policy ON users;
        """
    )
    for tbl in RLS_TABLES:
        op.execute(f"ALTER TABLE {tbl} DISABLE ROW LEVEL SECURITY;")
    op.execute(
        """
        REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM authenticated;
        REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM authenticated;
        DROP FUNCTION IF EXISTS current_customer_id();
        """
    )
