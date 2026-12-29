"""Create org-isolated override_dataset_feedback table for reviewer override loop [S4.7][G-14]."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0015_reviewer_override_feedback"
down_revision = "0014_estimate_tables"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "override_dataset_feedback",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("organisation_id", sa.Text(), nullable=False),
        sa.Column("claim_id", sa.Text(), nullable=False),
        sa.Column("evidence_id", sa.Text(), nullable=True),
        sa.Column("reviewer_id", sa.Text(), nullable=False),
        sa.Column("reviewer_role", sa.Text(), nullable=False),
        sa.Column("ai_original_outcome", sa.Text(), nullable=False),
        sa.Column("human_decision", sa.Text(), nullable=False),
        sa.Column("override_kind", sa.Text(), nullable=False),
        sa.Column("reason_code", sa.Text(), nullable=False),
        sa.Column("reviewer_note_anonymized", sa.Text(), nullable=False),
        sa.Column("triage_table_version", sa.Text(), nullable=False, server_default="1.0.0"),
        sa.Column("composite_risk_score", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column(
            "payload_anonymized_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("exported_to_golden", sa.Boolean(), nullable=False, server_default=sa.text("FALSE")),
        sa.Column("exported_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("NOW()")),
    )
    op.create_index(
        "ix_override_feedback_org_created",
        "override_dataset_feedback",
        ["organisation_id", "created_at"],
    )
    op.create_index(
        "ix_override_feedback_export",
        "override_dataset_feedback",
        ["exported_to_golden", "created_at"],
    )

    op.execute("ALTER TABLE override_dataset_feedback ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE override_dataset_feedback FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY override_dataset_feedback_org_isolation ON override_dataset_feedback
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
                GRANT SELECT, INSERT, UPDATE ON override_dataset_feedback TO claimsathi_app;
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS override_dataset_feedback_org_isolation ON override_dataset_feedback")
    op.drop_index("ix_override_feedback_export", table_name="override_dataset_feedback")
    op.drop_index("ix_override_feedback_org_created", table_name="override_dataset_feedback")
    op.drop_table("override_dataset_feedback")
