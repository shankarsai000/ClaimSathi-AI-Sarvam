"""Organisation Processing Mode (`standard` | `india_only`) for Residency Egress Guard [S2.8][G-04].

Revision ID: 0007_org_processing_mode
Revises: 0006_claim_state_machine_outbox
Create Date: 2026-12-17
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0007_org_processing_mode"
down_revision: Union[str, None] = "0006_claim_state_machine_outbox"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE organisations
            ADD COLUMN IF NOT EXISTS processing_mode TEXT NOT NULL DEFAULT 'standard';

        ALTER TABLE organisations
            DROP CONSTRAINT IF EXISTS chk_organisations_processing_mode;
        ALTER TABLE organisations
            ADD CONSTRAINT chk_organisations_processing_mode
            CHECK (processing_mode IN ('standard', 'india_only'));
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE organisations
            DROP CONSTRAINT IF EXISTS chk_organisations_processing_mode;
        ALTER TABLE organisations
            DROP COLUMN IF EXISTS processing_mode;
        """
    )
