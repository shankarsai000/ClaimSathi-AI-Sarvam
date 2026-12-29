"""Signed PDF/A-3B Dossier & BSA Section 63(4) Certificate Pack Columns [S3.2][S3.3][G-08].

Revision ID: 0011_signed_dossier_cert_pack
Revises: 0010_evidence_ledger
Create Date: 2026-12-21
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0011_signed_dossier_cert_pack"
down_revision: Union[str, None] = "0010_evidence_ledger"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_NEW_COLUMNS = (
    ("pdf_sha256", sa.Text()),
    ("canonical_sha256", sa.Text()),
    ("ledger_head_seq", sa.BigInteger()),
    ("ledger_head_hash", sa.CHAR(64)),
    ("ledger_kms_anchor_id", sa.Text()),
    ("ledger_worm_s3_key", sa.Text()),
    ("signature_algorithm", sa.Text()),
    ("signing_cert_fingerprint_sha256", sa.CHAR(64)),
    ("cert_pack_pdf_storage_key", sa.Text()),
    ("cert_pack_pdf_sha256", sa.Text()),
    ("cert_pack_hash_report_json", sa.Text()),
)


def upgrade() -> None:
    for col_name, col_type in _NEW_COLUMNS:
        op.add_column("reports", sa.Column(col_name, col_type, nullable=True))


def downgrade() -> None:
    for col_name, _ in reversed(_NEW_COLUMNS):
        op.drop_column("reports", col_name)
