"""Create org-isolated registry_verifications table for DigiLocker/OCR RC & DL checks [S4.8][G-18]."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0016_registry_verifications"
down_revision = "0015_reviewer_override_feedback"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "registry_verifications",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("organisation_id", sa.Text(), nullable=False),
        sa.Column("claim_id", sa.Text(), nullable=False),
        sa.Column("doc_type", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("consent_ledger_id", sa.Text(), nullable=True),
        sa.Column("consent_ledger_seq", sa.BigInteger(), nullable=True),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "summary_masked_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("NOW()")),
        sa.CheckConstraint("doc_type IN ('RVCR', 'DRVLC')", name="ck_registry_verifications_doc_type"),
        sa.CheckConstraint("source IN ('digilocker', 'ocr', 'manual')", name="ck_registry_verifications_source"),
    )
    op.create_index(
        "ix_registry_verifications_claim",
        "registry_verifications",
        ["organisation_id", "claim_id", "created_at"],
    )

    op.execute("ALTER TABLE registry_verifications ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE registry_verifications FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY registry_verifications_org_isolation ON registry_verifications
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
                GRANT SELECT, INSERT, UPDATE ON registry_verifications TO claimsathi_app;
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS registry_verifications_org_isolation ON registry_verifications")
    op.drop_index("ix_registry_verifications_claim", table_name="registry_verifications")
    op.drop_table("registry_verifications")
