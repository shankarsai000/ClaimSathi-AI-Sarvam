"""B2B Filer Workspace: Org Branding, filer membership role & on_behalf_claims table [S5.1][G-01]."""

from alembic import op
import sqlalchemy as sa


revision = "0017_b2b_filer_workspace"
down_revision = "0016_registry_verifications"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Safe white-label branding columns on organisations (no raw HTML/CSS)
    op.execute(
        """
        ALTER TABLE organisations
            ADD COLUMN IF NOT EXISTS display_name TEXT,
            ADD COLUMN IF NOT EXISTS brand_primary_hex TEXT NOT NULL DEFAULT '#2563EB',
            ADD COLUMN IF NOT EXISTS brand_logo_key TEXT,
            ADD COLUMN IF NOT EXISTS support_footer_text TEXT;

        ALTER TABLE organisations
            DROP CONSTRAINT IF EXISTS chk_organisations_brand_hex;
        ALTER TABLE organisations
            ADD CONSTRAINT chk_organisations_brand_hex
            CHECK (brand_primary_hex ~ '^#[0-9A-Fa-f]{6}$');
        """
    )

    # 2. Allow 'filer' staff role in memberships alongside the 7 canonical roles
    op.execute(
        """
        ALTER TABLE memberships DROP CONSTRAINT IF EXISTS chk_memberships_role;
        ALTER TABLE memberships
            ADD CONSTRAINT chk_memberships_role CHECK (
                role IN (
                    'claimant',
                    'filer',
                    'adjuster',
                    'surveyor',
                    'reviewer',
                    'org_admin',
                    'platform_admin',
                    'auditor_readonly'
                )
            );
        """
    )

    # 2b. Extend org-scoped PostgreSQL RLS policies for least-privilege 'filer' role (NO delete, NO cross-org)
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'claimsathi_app') THEN
                DROP POLICY IF EXISTS memberships_app_select ON memberships;
                CREATE POLICY memberships_app_select ON memberships
                    FOR SELECT TO claimsathi_app
                    USING (
                        current_app_role() = 'platform_admin'
                        OR (
                            organisation_id = current_org_id()
                            AND (
                                user_id = current_user_id()
                                OR current_app_role() IN ('org_admin', 'filer', 'adjuster', 'surveyor', 'reviewer', 'auditor_readonly')
                            )
                        )
                    );

                DROP POLICY IF EXISTS claims_app_select ON claims;
                CREATE POLICY claims_app_select ON claims
                    FOR SELECT TO claimsathi_app
                    USING (
                        current_app_role() = 'platform_admin'
                        OR (
                            organisation_id = current_org_id()
                            AND (
                                current_app_role() IN ('org_admin', 'filer', 'adjuster', 'surveyor', 'reviewer', 'auditor_readonly')
                                OR (current_app_role() = 'claimant' AND customer_id = current_user_id())
                            )
                        )
                    );

                DROP POLICY IF EXISTS claims_app_insert ON claims;
                CREATE POLICY claims_app_insert ON claims
                    FOR INSERT TO claimsathi_app
                    WITH CHECK (
                        current_app_role() = 'platform_admin'
                        OR (
                            organisation_id = current_org_id()
                            AND (
                                current_app_role() IN ('org_admin', 'filer', 'adjuster', 'surveyor', 'reviewer')
                                OR (current_app_role() = 'claimant' AND customer_id = current_user_id())
                            )
                        )
                    );

                DROP POLICY IF EXISTS claims_app_update ON claims;
                CREATE POLICY claims_app_update ON claims
                    FOR UPDATE TO claimsathi_app
                    USING (
                        current_app_role() = 'platform_admin'
                        OR (
                            organisation_id = current_org_id()
                            AND (
                                current_app_role() IN ('org_admin', 'filer', 'adjuster', 'surveyor', 'reviewer')
                                OR (current_app_role() = 'claimant' AND customer_id = current_user_id())
                            )
                        )
                    )
                    WITH CHECK (
                        current_app_role() = 'platform_admin'
                        OR (
                            organisation_id = current_org_id()
                            AND (
                                current_app_role() IN ('org_admin', 'filer', 'adjuster', 'surveyor', 'reviewer')
                                OR (current_app_role() = 'claimant' AND customer_id = current_user_id())
                            )
                        )
                    );
            END IF;
        END $$;
        """
    )

    # 3. On-behalf-of-customer OTP consent tracking (org-RLS isolated)
    op.create_table(
        "on_behalf_claims",
        sa.Column("claim_id", sa.Text(), sa.ForeignKey("claims.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("organisation_id", sa.Text(), nullable=False),
        sa.Column("filer_user_id", sa.Text(), nullable=False),
        sa.Column("customer_phone_masked", sa.Text(), nullable=False),
        sa.Column("customer_email_masked", sa.Text(), nullable=True),
        sa.Column("link_token_hash", sa.Text(), nullable=False),
        sa.Column("otp_token_hash", sa.Text(), nullable=False),
        sa.Column("otp_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("otp_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "consent_status",
            sa.Text(),
            nullable=False,
            server_default="awaiting_customer_otp_consent",
        ),
        sa.Column("consent_ledger_id", sa.Text(), nullable=True),
        sa.Column("consent_ledger_seq", sa.BigInteger(), nullable=True),
        sa.Column("consented_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("NOW()")),
        sa.CheckConstraint(
            "consent_status IN ('awaiting_customer_otp_consent', 'consented', 'expired')",
            name="ck_on_behalf_claims_consent_status",
        ),
    )
    op.create_index("ix_on_behalf_claims_org", "on_behalf_claims", ["organisation_id", "created_at"])

    op.execute("ALTER TABLE on_behalf_claims ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE on_behalf_claims FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY on_behalf_claims_org_isolation ON on_behalf_claims
            USING (
                current_setting('app.bypass_rls', true) = 'true'
                OR organisation_id = current_setting('app.current_org_id', true)
            )
            WITH CHECK (
                current_setting('app.bypass_rls', true) = 'true'
                OR organisation_id = current_setting('app.current_org_id', true)
            );
        """
    )

    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'claimsathi_app') THEN
                GRANT SELECT, INSERT, UPDATE ON on_behalf_claims TO claimsathi_app;
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS on_behalf_claims_org_isolation ON on_behalf_claims")
    op.drop_index("ix_on_behalf_claims_org", table_name="on_behalf_claims")
    op.drop_table("on_behalf_claims")

    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'claimsathi_app') THEN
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

                DROP POLICY IF EXISTS claims_app_select ON claims;
                CREATE POLICY claims_app_select ON claims
                    FOR SELECT TO claimsathi_app
                    USING (
                        current_app_role() = 'platform_admin'
                        OR (
                            organisation_id = current_org_id()
                            AND (
                                current_app_role() IN ('org_admin', 'adjuster', 'surveyor', 'reviewer', 'auditor_readonly')
                                OR (current_app_role() = 'claimant' AND customer_id = current_user_id())
                            )
                        )
                    );

                DROP POLICY IF EXISTS claims_app_insert ON claims;
                CREATE POLICY claims_app_insert ON claims
                    FOR INSERT TO claimsathi_app
                    WITH CHECK (
                        current_app_role() = 'platform_admin'
                        OR (
                            organisation_id = current_org_id()
                            AND (
                                current_app_role() IN ('org_admin', 'adjuster', 'surveyor', 'reviewer')
                                OR (current_app_role() = 'claimant' AND customer_id = current_user_id())
                            )
                        )
                    );

                DROP POLICY IF EXISTS claims_app_update ON claims;
                CREATE POLICY claims_app_update ON claims
                    FOR UPDATE TO claimsathi_app
                    USING (
                        current_app_role() = 'platform_admin'
                        OR (
                            organisation_id = current_org_id()
                            AND (
                                current_app_role() IN ('org_admin', 'adjuster', 'surveyor', 'reviewer')
                                OR (current_app_role() = 'claimant' AND customer_id = current_user_id())
                            )
                        )
                    )
                    WITH CHECK (
                        current_app_role() = 'platform_admin'
                        OR (
                            organisation_id = current_org_id()
                            AND (
                                current_app_role() IN ('org_admin', 'adjuster', 'surveyor', 'reviewer')
                                OR (current_app_role() = 'claimant' AND customer_id = current_user_id())
                            )
                        )
                    );
            END IF;
        END $$;
        """
    )

    op.execute(
        """
        ALTER TABLE memberships DROP CONSTRAINT IF EXISTS chk_memberships_role;
        ALTER TABLE memberships
            ADD CONSTRAINT chk_memberships_role CHECK (
                role IN (
                    'claimant',
                    'adjuster',
                    'surveyor',
                    'reviewer',
                    'org_admin',
                    'platform_admin',
                    'auditor_readonly'
                )
            );
        """
    )
    op.execute(
        """
        ALTER TABLE organisations
            DROP CONSTRAINT IF EXISTS chk_organisations_brand_hex,
            DROP COLUMN IF EXISTS support_footer_text,
            DROP COLUMN IF EXISTS brand_logo_key,
            DROP COLUMN IF EXISTS brand_primary_hex,
            DROP COLUMN IF EXISTS display_name;
        """
    )
