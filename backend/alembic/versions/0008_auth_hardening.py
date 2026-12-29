"""Auth Hardening: Refresh Token Rotation Families, Hashed OTP Challenges & Rate Limits [S2.9][G-19].

Revision ID: 0008_auth_hardening
Revises: 0007_org_processing_mode
Create Date: 2026-12-20
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0008_auth_hardening"
down_revision: Union[str, None] = "0007_org_processing_mode"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS auth_refresh_tokens (
            token_id TEXT PRIMARY KEY,
            family_id TEXT NOT NULL,
            user_id TEXT NOT NULL REFERENCES users(customer_id) ON DELETE CASCADE,
            organisation_id TEXT NOT NULL DEFAULT 'ORG-DEFAULT',
            role TEXT NOT NULL DEFAULT 'claimant',
            token_hash CHAR(64) NOT NULL UNIQUE,
            parent_token_id TEXT,
            replaced_by_token_id TEXT,
            issued_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            expires_at TIMESTAMPTZ NOT NULL,
            rotated_at TIMESTAMPTZ,
            revoked_at TIMESTAMPTZ,
            revoke_reason TEXT,
            created_ip TEXT,
            user_agent TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_auth_refresh_tokens_family_id
            ON auth_refresh_tokens (family_id);
        CREATE INDEX IF NOT EXISTS idx_auth_refresh_tokens_user_expires
            ON auth_refresh_tokens (user_id, expires_at);

        CREATE TABLE IF NOT EXISTS otp_challenges (
            challenge_id TEXT PRIMARY KEY,
            identifier_key TEXT NOT NULL,
            otp_hash CHAR(64) NOT NULL,
            salt TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 3,
            expires_at TIMESTAMPTZ NOT NULL,
            consumed_at TIMESTAMPTZ,
            locked_at TIMESTAMPTZ,
            created_ip TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE INDEX IF NOT EXISTS idx_otp_challenges_identifier_created
            ON otp_challenges (identifier_key, created_at DESC);

        CREATE TABLE IF NOT EXISTS auth_rate_limit_events (
            id BIGSERIAL PRIMARY KEY,
            bucket_key TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE INDEX IF NOT EXISTS idx_auth_rate_limit_events_bucket_created
            ON auth_rate_limit_events (bucket_key, created_at DESC);

        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'claimsathi_app') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE auth_refresh_tokens TO claimsathi_app;
                GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE otp_challenges TO claimsathi_app;
                GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE auth_rate_limit_events TO claimsathi_app;
                GRANT USAGE, SELECT ON SEQUENCE auth_rate_limit_events_id_seq TO claimsathi_app;
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE IF EXISTS auth_rate_limit_events;
        DROP TABLE IF EXISTS otp_challenges;
        DROP TABLE IF EXISTS auth_refresh_tokens;
        """
    )
