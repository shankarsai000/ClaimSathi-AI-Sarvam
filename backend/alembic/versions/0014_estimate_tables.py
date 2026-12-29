"""Create versioned SQL reference tables for the deterministic Estimate Engine [S4.4][G-11]."""

from alembic import op
import sqlalchemy as sa


revision = "0014_estimate_tables"
down_revision = "0013_binding_signals_pgvector"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "estimate_oem_part_prices",
        sa.Column("row_id", sa.Text(), primary_key=True),
        sa.Column("schema_version", sa.Text(), nullable=False, server_default="1.0.0"),
        sa.Column("vehicle_type", sa.Text(), nullable=False),
        sa.Column("make_model", sa.Text(), nullable=False),
        sa.Column("variant", sa.Text(), nullable=False, server_default="standard"),
        sa.Column("year_from", sa.Integer(), nullable=False),
        sa.Column("year_to", sa.Integer(), nullable=False),
        sa.Column("part_name", sa.Text(), nullable=False),
        sa.Column("material", sa.Text(), nullable=False),
        sa.Column("oem_price_inr", sa.Integer(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("updated_date", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
    )
    op.create_index(
        "ix_estimate_oem_lookup",
        "estimate_oem_part_prices",
        ["vehicle_type", "make_model", "part_name"],
    )

    op.create_table(
        "estimate_labour_paint_rates",
        sa.Column("row_id", sa.Text(), primary_key=True),
        sa.Column("version", sa.Text(), nullable=False, server_default="1.0.0"),
        sa.Column("vehicle_type", sa.Text(), nullable=False),
        sa.Column("part_name", sa.Text(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("city_tier", sa.Text(), nullable=False),
        sa.Column("workshop_type", sa.Text(), nullable=False),
        sa.Column("labour_inr", sa.Integer(), nullable=False),
        sa.Column("paint_inr", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
    )
    op.create_index(
        "ix_estimate_labour_lookup",
        "estimate_labour_paint_rates",
        ["vehicle_type", "part_name", "action", "city_tier", "workshop_type"],
    )

    op.create_table(
        "estimate_depreciation_rules",
        sa.Column("rule_id", sa.Text(), primary_key=True),
        sa.Column("version", sa.Text(), nullable=False, server_default="1.0.0"),
        sa.Column("rule_category", sa.Text(), nullable=False),
        sa.Column("key_name", sa.Text(), nullable=False),
        sa.Column("rate_pct", sa.Float(), nullable=True),
        sa.Column("deductible_inr", sa.Integer(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
    )

    # Grant read-only SELECT access to non-bypass app role if present (S2.2)
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'claimsathi_app') THEN
                GRANT SELECT ON estimate_oem_part_prices TO claimsathi_app;
                GRANT SELECT ON estimate_labour_paint_rates TO claimsathi_app;
                GRANT SELECT ON estimate_depreciation_rules TO claimsathi_app;
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    op.drop_table("estimate_depreciation_rules")
    op.drop_index("ix_estimate_labour_lookup", table_name="estimate_labour_paint_rates")
    op.drop_table("estimate_labour_paint_rates")
    op.drop_index("ix_estimate_oem_lookup", table_name="estimate_oem_part_prices")
    op.drop_table("estimate_oem_part_prices")
