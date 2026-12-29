"""Multi-Organisation Tenancy, Memberships, 7-Role RBAC & Non-Bypassable App Role RLS [S2.2][G-01][G-07].

Revision ID: 0003_org_tenancy_and_app_rls
Revises: 0002_rls_zero_bypass
Create Date: 2026-12-07
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0003_org_tenancy_and_app_rls"
down_revision: Union[str, None] = "0002_rls_zero_bypass"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ORG_FK_TABLES = (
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
    "evidence_verifications",
)

ALL_TENANT_TABLES = ORG_FK_TABLES + ("audit_logs",)

ALL_APP_RLS_TABLES = (
    "organisations",
    "memberships",
    "users",
) + ALL_TENANT_TABLES

DIRECT_OWNER_TABLES = (
    ("claims", "customer_id"),
    ("user_consents", "user_id"),
    ("conversations", "user_id"),
    ("evidence_assets", "user_id"),
    ("reports", "user_id"),
    ("capture_sessions", "user_id"),
    ("evidence_verifications", "created_by_user_id"),
)

CLAIM_CHILD_TABLES = (
    "claim_fields",
    "timeline_events",
    "evidence_checks",
    "claim_status_events",
    "insurer_submissions",
)


def upgrade() -> None:
    op.execute(
        """
        -- 1. Roles: dedicated migrator (non-login marker) & non-owner NOBYPASSRLS runtime app role
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'claimsathi_migrator') THEN
                CREATE ROLE claimsathi_migrator NOLOGIN;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'claimsathi_app') THEN
                CREATE ROLE claimsathi_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOREPLICATION PASSWORD 'claimsathi_app_dev';
            ELSE
                ALTER ROLE claimsathi_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOREPLICATION;
            END IF;
        END
        $$;

        -- 2. Organisations & User-Organisation Memberships
        CREATE TABLE IF NOT EXISTS organisations (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            org_type TEXT NOT NULL DEFAULT 'insurer',
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            updated_at TEXT
        );

        INSERT INTO organisations (id, name, org_type, status, created_at)
        VALUES (
            'ORG-DEFAULT',
            'Bharat General Insurance',
            'insurer',
            'active',
            '2026-01-01T00:00:00+00:00'
        )
        ON CONFLICT (id) DO NOTHING;

        CREATE TABLE IF NOT EXISTS memberships (
            user_id TEXT NOT NULL REFERENCES users(customer_id) ON DELETE CASCADE,
            organisation_id TEXT NOT NULL REFERENCES organisations(id) ON DELETE CASCADE,
            role TEXT NOT NULL DEFAULT 'claimant',
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            updated_at TEXT,
            PRIMARY KEY (user_id, organisation_id),
            CONSTRAINT chk_memberships_role CHECK (
                role IN (
                    'claimant',
                    'adjuster',
                    'surveyor',
                    'reviewer',
                    'org_admin',
                    'platform_admin',
                    'auditor_readonly'
                )
            )
        );
        CREATE INDEX IF NOT EXISTS idx_memberships_org_id ON memberships(organisation_id);
        CREATE INDEX IF NOT EXISTS idx_memberships_user_id ON memberships(user_id);

        INSERT INTO memberships (user_id, organisation_id, role, status, created_at)
        SELECT customer_id, 'ORG-DEFAULT', 'claimant', 'active', created_at
        FROM users
        ON CONFLICT (user_id, organisation_id) DO NOTHING;
        """
    )

    for tbl in ORG_FK_TABLES:
        op.execute(
            f"""
            ALTER TABLE {tbl}
                ADD COLUMN IF NOT EXISTS organisation_id TEXT NOT NULL DEFAULT 'ORG-DEFAULT'
                REFERENCES organisations(id) ON DELETE RESTRICT;
            CREATE INDEX IF NOT EXISTS idx_{tbl}_organisation_id ON {tbl}(organisation_id);
            """
        )

    op.execute(
        """
        ALTER TABLE audit_logs
            ADD COLUMN IF NOT EXISTS organisation_id TEXT NOT NULL DEFAULT 'ORG-DEFAULT';
        CREATE INDEX IF NOT EXISTS idx_audit_logs_organisation_id ON audit_logs(organisation_id);

        ALTER TABLE evidence_verifications
            ADD COLUMN IF NOT EXISTS created_by_user_id TEXT NOT NULL DEFAULT 'USR-100001';
        CREATE INDEX IF NOT EXISTS idx_evidence_verifications_created_by ON evidence_verifications(created_by_user_id);

        -- 3. Transaction-local GUC helpers (NO bypass_rls honored anywhere)
        CREATE OR REPLACE FUNCTION current_org_id() RETURNS TEXT AS $$
        BEGIN
            RETURN NULLIF(current_setting('app.current_org_id', true), '');
        EXCEPTION WHEN OTHERS THEN
            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql STABLE;

        CREATE OR REPLACE FUNCTION current_user_id() RETURNS TEXT AS $$
        BEGIN
            RETURN COALESCE(
                NULLIF(current_setting('app.current_customer_id', true), ''),
                current_customer_id()
            );
        EXCEPTION WHEN OTHERS THEN
            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql STABLE;

        CREATE OR REPLACE FUNCTION current_app_role() RETURNS TEXT AS $$
        DECLARE
            raw_role TEXT;
        BEGIN
            raw_role := COALESCE(NULLIF(LOWER(TRIM(current_setting('app.current_role', true))), ''), 'anonymous');
            RETURN raw_role;
        EXCEPTION WHEN OTHERS THEN
            RETURN 'anonymous';
        END;
        $$ LANGUAGE plpgsql STABLE;
        """
    )

    for tbl in ALL_APP_RLS_TABLES:
        op.execute(
            f"""
            ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY;
            ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY;
            """
        )

    op.execute(
        """
        -- organisations policies (claimsathi_app)
        DROP POLICY IF EXISTS organisations_app_select ON organisations;
        CREATE POLICY organisations_app_select ON organisations
            FOR SELECT TO claimsathi_app
            USING (
                current_app_role() = 'platform_admin'
                OR id = current_org_id()
            );

        DROP POLICY IF EXISTS organisations_app_write ON organisations;
        CREATE POLICY organisations_app_write ON organisations
            FOR ALL TO claimsathi_app
            USING (
                current_app_role() = 'platform_admin'
                OR (current_app_role() = 'org_admin' AND id = current_org_id())
            )
            WITH CHECK (
                current_app_role() = 'platform_admin'
                OR (current_app_role() = 'org_admin' AND id = current_org_id())
            );

        -- memberships policies (claimsathi_app)
        DROP POLICY IF EXISTS memberships_app_select ON memberships;
        CREATE POLICY memberships_app_select ON memberships
            FOR SELECT TO claimsathi_app
            USING (
                current_app_role() = 'platform_admin'
                OR (
                    organisation_id = current_org_id()
                    AND (
                        user_id = current_user_id()
                        OR current_app_role() IN ('org_admin', 'adjuster', 'surveyor', 'reviewer', 'auditor_readonly')
                    )
                )
            );

        DROP POLICY IF EXISTS memberships_app_write ON memberships;
        CREATE POLICY memberships_app_write ON memberships
            FOR ALL TO claimsathi_app
            USING (
                current_app_role() = 'platform_admin'
                OR (current_app_role() = 'org_admin' AND organisation_id = current_org_id())
            )
            WITH CHECK (
                current_app_role() = 'platform_admin'
                OR (current_app_role() = 'org_admin' AND organisation_id = current_org_id())
            );

        -- users policies (claimsathi_app)
        DROP POLICY IF EXISTS users_app_select ON users;
        CREATE POLICY users_app_select ON users
            FOR SELECT TO claimsathi_app
            USING (
                current_app_role() = 'platform_admin'
                OR (current_app_role() = 'claimant' AND customer_id = current_user_id())
                OR (
                    current_app_role() IN ('org_admin', 'adjuster', 'surveyor', 'reviewer', 'auditor_readonly')
                    AND EXISTS (
                        SELECT 1 FROM memberships m
                        WHERE m.user_id = users.customer_id
                          AND m.organisation_id = current_org_id()
                          AND m.status = 'active'
                    )
                )
            );

        DROP POLICY IF EXISTS users_app_insert ON users;
        CREATE POLICY users_app_insert ON users
            FOR INSERT TO claimsathi_app
            WITH CHECK (
                current_app_role() IN ('platform_admin', 'org_admin')
                OR (current_app_role() = 'claimant' AND customer_id = current_user_id())
            );

        DROP POLICY IF EXISTS users_app_update ON users;
        CREATE POLICY users_app_update ON users
            FOR UPDATE TO claimsathi_app
            USING (
                current_app_role() = 'platform_admin'
                OR (current_app_role() = 'claimant' AND customer_id = current_user_id())
                OR (
                    current_app_role() = 'org_admin'
                    AND EXISTS (
                        SELECT 1 FROM memberships m
                        WHERE m.user_id = users.customer_id
                          AND m.organisation_id = current_org_id()
                    )
                )
            )
            WITH CHECK (
                current_app_role() = 'platform_admin'
                OR (current_app_role() = 'claimant' AND customer_id = current_user_id())
                OR current_app_role() = 'org_admin'
            );

        DROP POLICY IF EXISTS users_app_delete ON users;
        CREATE POLICY users_app_delete ON users
            FOR DELETE TO claimsathi_app
            USING (current_app_role() = 'platform_admin');
        """
    )

    for tbl, owner_col in DIRECT_OWNER_TABLES:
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
                            OR (current_app_role() = 'claimant' AND {owner_col} = current_user_id())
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
                            OR (current_app_role() = 'claimant' AND {owner_col} = current_user_id())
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
                            OR (current_app_role() = 'claimant' AND {owner_col} = current_user_id())
                        )
                    )
                )
                WITH CHECK (
                    current_app_role() = 'platform_admin'
                    OR (
                        organisation_id = current_org_id()
                        AND (
                            current_app_role() IN ('org_admin', 'adjuster', 'surveyor', 'reviewer')
                            OR (current_app_role() = 'claimant' AND {owner_col} = current_user_id())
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
                            OR (current_app_role() = 'claimant' AND {owner_col} = current_user_id())
                        )
                    )
                );
            """
        )

    for tbl in CLAIM_CHILD_TABLES:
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
                            OR (
                                current_app_role() = 'claimant'
                                AND EXISTS (
                                    SELECT 1 FROM claims c
                                    WHERE c.id = {tbl}.claim_id
                                      AND c.customer_id = current_user_id()
                                      AND c.organisation_id = current_org_id()
                                )
                            )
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
                            OR (
                                current_app_role() = 'claimant'
                                AND EXISTS (
                                    SELECT 1 FROM claims c
                                    WHERE c.id = {tbl}.claim_id
                                      AND c.customer_id = current_user_id()
                                      AND c.organisation_id = current_org_id()
                                )
                            )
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
                            OR (
                                current_app_role() = 'claimant'
                                AND EXISTS (
                                    SELECT 1 FROM claims c
                                    WHERE c.id = {tbl}.claim_id
                                      AND c.customer_id = current_user_id()
                                      AND c.organisation_id = current_org_id()
                                )
                            )
                        )
                    )
                )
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
                                    WHERE c.id = {tbl}.claim_id
                                      AND c.customer_id = current_user_id()
                                      AND c.organisation_id = current_org_id()
                                )
                            )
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
                            OR (
                                current_app_role() = 'claimant'
                                AND EXISTS (
                                    SELECT 1 FROM claims c
                                    WHERE c.id = {tbl}.claim_id
                                      AND c.customer_id = current_user_id()
                                      AND c.organisation_id = current_org_id()
                                )
                            )
                        )
                    )
                );
            """
        )

    op.execute(
        """
        -- audit_logs policies (append-only for claimsathi_app)
        DROP POLICY IF EXISTS audit_logs_app_select ON audit_logs;
        CREATE POLICY audit_logs_app_select ON audit_logs
            FOR SELECT TO claimsathi_app
            USING (
                current_app_role() = 'platform_admin'
                OR (
                    organisation_id = current_org_id()
                    AND (
                        current_app_role() IN ('org_admin', 'auditor_readonly', 'adjuster', 'surveyor', 'reviewer')
                        OR (current_app_role() = 'claimant' AND user_id = current_user_id())
                    )
                )
            );

        DROP POLICY IF EXISTS audit_logs_app_insert ON audit_logs;
        CREATE POLICY audit_logs_app_insert ON audit_logs
            FOR INSERT TO claimsathi_app
            WITH CHECK (
                current_app_role() = 'platform_admin'
                OR (
                    organisation_id = current_org_id()
                    AND (
                        user_id = current_user_id()
                        OR current_app_role() IN ('org_admin', 'adjuster', 'surveyor', 'reviewer')
                    )
                )
            );

        -- Least-privilege table & sequence grants for claimsathi_app (non-owner)
        GRANT USAGE ON SCHEMA public TO claimsathi_app;
        GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO claimsathi_app;
        GRANT SELECT, INSERT, UPDATE, DELETE ON
            organisations, memberships, users, user_consents, conversations, claims,
            claim_fields, timeline_events, evidence_assets, evidence_checks, reports,
            claim_status_events, capture_sessions, insurer_submissions,
            evidence_verifications
        TO claimsathi_app;
        REVOKE ALL ON audit_logs FROM claimsathi_app;
        GRANT SELECT, INSERT ON audit_logs TO claimsathi_app;
        """
    )


def downgrade() -> None:
    for tbl, _ in DIRECT_OWNER_TABLES:
        op.execute(
            f"""
            DROP POLICY IF EXISTS {tbl}_app_delete ON {tbl};
            DROP POLICY IF EXISTS {tbl}_app_update ON {tbl};
            DROP POLICY IF EXISTS {tbl}_app_insert ON {tbl};
            DROP POLICY IF EXISTS {tbl}_app_select ON {tbl};
            """
        )

    for tbl in CLAIM_CHILD_TABLES:
        op.execute(
            f"""
            DROP POLICY IF EXISTS {tbl}_app_delete ON {tbl};
            DROP POLICY IF EXISTS {tbl}_app_update ON {tbl};
            DROP POLICY IF EXISTS {tbl}_app_insert ON {tbl};
            DROP POLICY IF EXISTS {tbl}_app_select ON {tbl};
            """
        )

    op.execute(
        """
        DROP POLICY IF EXISTS audit_logs_app_insert ON audit_logs;
        DROP POLICY IF EXISTS audit_logs_app_select ON audit_logs;
        DROP POLICY IF EXISTS users_app_delete ON users;
        DROP POLICY IF EXISTS users_app_update ON users;
        DROP POLICY IF EXISTS users_app_insert ON users;
        DROP POLICY IF EXISTS users_app_select ON users;
        DROP POLICY IF EXISTS memberships_app_write ON memberships;
        DROP POLICY IF EXISTS memberships_app_select ON memberships;
        DROP POLICY IF EXISTS organisations_app_write ON organisations;
        DROP POLICY IF EXISTS organisations_app_select ON organisations;

        ALTER TABLE evidence_verifications DISABLE ROW LEVEL SECURITY;
        ALTER TABLE memberships DISABLE ROW LEVEL SECURITY;
        ALTER TABLE organisations DISABLE ROW LEVEL SECURITY;

        REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM claimsathi_app;
        REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM claimsathi_app;

        DROP FUNCTION IF EXISTS current_app_role();
        DROP FUNCTION IF EXISTS current_user_id();
        DROP FUNCTION IF EXISTS current_org_id();

        DROP INDEX IF EXISTS idx_evidence_verifications_created_by;
        ALTER TABLE evidence_verifications DROP COLUMN IF EXISTS created_by_user_id;

        DROP INDEX IF EXISTS idx_audit_logs_organisation_id;
        ALTER TABLE audit_logs DROP COLUMN IF EXISTS organisation_id;
        """
    )

    for tbl in ORG_FK_TABLES:
        op.execute(
            f"""
            DROP INDEX IF EXISTS idx_{tbl}_organisation_id;
            ALTER TABLE {tbl} DROP COLUMN IF EXISTS organisation_id;
            """
        )

    op.execute(
        """
        DROP TABLE IF EXISTS memberships CASCADE;
        DROP TABLE IF EXISTS organisations CASCADE;
        """
    )
