"""ClaimSathi AI Baseline PostgreSQL Schema (14 Core Tables & 24 Indexes) [S2.1][G-07].

Revision ID: 0001_baseline_schema
Revises: None
Create Date: 2026-12-06
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0001_baseline_schema"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        -- 1. users
        CREATE TABLE IF NOT EXISTS users (
            customer_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            phone TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            declared_insurer TEXT NOT NULL DEFAULT 'Bharat General Insurance',
            account_status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            updated_at TEXT
        );

        -- 2. user_consents
        CREATE TABLE IF NOT EXISTS user_consents (
            consent_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(customer_id) ON DELETE CASCADE,
            data_processing_consent INTEGER NOT NULL DEFAULT 1,
            evidence_screening_consent INTEGER NOT NULL DEFAULT 1,
            retention_policy_acknowledged INTEGER NOT NULL DEFAULT 1,
            consented_at TEXT NOT NULL,
            revoked_at TEXT
        );

        -- 3. claims
        CREATE TABLE IF NOT EXISTS claims (
            id TEXT PRIMARY KEY,
            customer_id TEXT NOT NULL DEFAULT 'USR-100001' REFERENCES users(customer_id) ON DELETE RESTRICT,
            insurance_type TEXT NOT NULL DEFAULT 'motor',
            policy_reference TEXT NOT NULL,
            claimed_registration TEXT,
            insurer_name TEXT NOT NULL DEFAULT 'Bharat General Insurance',
            policy_type TEXT NOT NULL DEFAULT 'Comprehensive Motor Policy',
            incident_location TEXT NOT NULL,
            incident_date TEXT NOT NULL,
            vehicle_type TEXT NOT NULL,
            vehicle_make_model TEXT,
            damage_description TEXT NOT NULL,
            people_involved TEXT NOT NULL DEFAULT 'Policyholder (Driver)',
            injuries_reported TEXT NOT NULL DEFAULT 'No physical injuries reported',
            detailed_statement TEXT NOT NULL DEFAULT '',
            transcript TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'confirmed',
            customer_confirmation INTEGER NOT NULL DEFAULT 1,
            report_status TEXT NOT NULL DEFAULT 'not_generated',
            insurer_submission_status TEXT NOT NULL DEFAULT 'not_submitted',
            motor_claim_form_json TEXT NOT NULL DEFAULT '{}',
            adjuster_assessment_json TEXT NOT NULL DEFAULT '{}',
            is_demo INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        -- 4. conversations
        CREATE TABLE IF NOT EXISTS conversations (
            conversation_id TEXT PRIMARY KEY,
            claim_id TEXT REFERENCES claims(id) ON DELETE SET NULL,
            user_id TEXT NOT NULL REFERENCES users(customer_id) ON DELETE CASCADE,
            language TEXT NOT NULL DEFAULT 'indic-auto',
            turns_json TEXT NOT NULL DEFAULT '[]',
            transcript_full TEXT NOT NULL DEFAULT '',
            session_status TEXT NOT NULL DEFAULT 'completed',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        -- 5. claim_fields
        CREATE TABLE IF NOT EXISTS claim_fields (
            id BIGSERIAL PRIMARY KEY,
            claim_id TEXT NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
            field_name TEXT NOT NULL,
            label TEXT NOT NULL,
            value TEXT,
            confidence TEXT NOT NULL DEFAULT 'high',
            is_edited INTEGER NOT NULL DEFAULT 0,
            is_verified INTEGER NOT NULL DEFAULT 0,
            follow_up_question TEXT,
            source TEXT NOT NULL DEFAULT 'customer_input',
            updated_at TEXT NOT NULL
        );

        -- 6. timeline_events
        CREATE TABLE IF NOT EXISTS timeline_events (
            id BIGSERIAL PRIMARY KEY,
            claim_id TEXT NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'system'
        );

        -- 7. evidence_assets
        CREATE TABLE IF NOT EXISTS evidence_assets (
            evidence_id TEXT PRIMARY KEY,
            claim_id TEXT NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL REFERENCES users(customer_id) ON DELETE RESTRICT,
            label TEXT NOT NULL,
            media_type TEXT NOT NULL,
            capture_method TEXT NOT NULL,
            capture_session_id TEXT,
            original_filename TEXT NOT NULL,
            detected_mime TEXT NOT NULL,
            file_size_bytes INTEGER NOT NULL,
            storage_path TEXT NOT NULL,
            width INTEGER,
            height INTEGER,
            exif_metadata_json TEXT NOT NULL DEFAULT '{}',
            upload_timestamp TEXT NOT NULL
        );

        -- 8. evidence_checks
        CREATE TABLE IF NOT EXISTS evidence_checks (
            check_id TEXT PRIMARY KEY,
            evidence_id TEXT NOT NULL REFERENCES evidence_assets(evidence_id) ON DELETE CASCADE,
            claim_id TEXT NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
            sha256_hash TEXT NOT NULL,
            perceptual_hash TEXT,
            magic_bytes_valid INTEGER NOT NULL DEFAULT 1,
            detected_format TEXT NOT NULL DEFAULT 'unknown',
            malware_scan_status TEXT NOT NULL DEFAULT 'clean',
            c2pa_found INTEGER NOT NULL DEFAULT 0,
            synthid_found INTEGER NOT NULL DEFAULT 0,
            provenance_result TEXT NOT NULL,
            provenance_system_response TEXT NOT NULL,
            provenance_details_json TEXT NOT NULL DEFAULT '{}',
            duplicate_status TEXT NOT NULL DEFAULT 'unique',
            duplicate_match_type TEXT,
            matched_claim_id TEXT,
            matched_evidence_id TEXT,
            hamming_distance INTEGER,
            requires_human_review INTEGER NOT NULL DEFAULT 0,
            screening_outcome_label TEXT NOT NULL DEFAULT '',
            checked_at TEXT NOT NULL
        );

        -- 9. reports
        CREATE TABLE IF NOT EXISTS reports (
            report_id TEXT PRIMARY KEY,
            claim_id TEXT NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL REFERENCES users(customer_id) ON DELETE RESTRICT,
            version TEXT NOT NULL,
            dossier_json TEXT NOT NULL,
            canonical_json TEXT NOT NULL,
            pdf_storage_path TEXT NOT NULL,
            sha256_hash TEXT,
            generated_at TEXT NOT NULL
        );

        -- 10. claim_status_events
        CREATE TABLE IF NOT EXISTS claim_status_events (
            id BIGSERIAL PRIMARY KEY,
            claim_id TEXT NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
            status TEXT NOT NULL,
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            timestamp TEXT NOT NULL
        );

        -- 11. audit_logs (append-only)
        CREATE TABLE IF NOT EXISTS audit_logs (
            log_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            claim_id TEXT,
            action TEXT NOT NULL,
            details TEXT NOT NULL,
            ip_address TEXT NOT NULL DEFAULT '127.0.0.1',
            timestamp TEXT NOT NULL,
            resource_type TEXT NOT NULL DEFAULT 'claim',
            resource_id TEXT,
            outcome TEXT NOT NULL DEFAULT 'SUCCESS'
        );

        -- 12. capture_sessions
        CREATE TABLE IF NOT EXISTS capture_sessions (
            session_id TEXT PRIMARY KEY,
            claim_id TEXT REFERENCES claims(id) ON DELETE SET NULL,
            user_id TEXT NOT NULL REFERENCES users(customer_id) ON DELETE CASCADE,
            instructions_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            completed_at TEXT
        );

        -- 13. insurer_submissions
        CREATE TABLE IF NOT EXISTS insurer_submissions (
            submission_id TEXT PRIMARY KEY,
            claim_id TEXT NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
            recipient TEXT NOT NULL,
            recipient_display_name TEXT NOT NULL,
            adapter_payload_json TEXT NOT NULL,
            delivery_status TEXT NOT NULL,
            insurer_claim_reference TEXT NOT NULL,
            processing_status TEXT NOT NULL,
            pipeline_steps_json TEXT NOT NULL DEFAULT '[]',
            submitted_at TEXT NOT NULL
        );

        -- 14. evidence_verifications (5-stage AI triage audit)
        CREATE TABLE IF NOT EXISTS evidence_verifications (
            id TEXT PRIMARY KEY,
            filename TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            decision TEXT NOT NULL,
            spoof_risk DOUBLE PRECISION NOT NULL,
            predicted_spoof_class TEXT NOT NULL,
            vehicle_detected INTEGER NOT NULL,
            damage_count INTEGER NOT NULL,
            stage_results_json TEXT NOT NULL,
            reasons_json TEXT NOT NULL,
            processing_time_ms DOUBLE PRECISION NOT NULL,
            created_at TEXT NOT NULL
        );

        -- Performance Indexes (24 indexes matching SQLite baseline + Postgres additions)
        CREATE INDEX IF NOT EXISTS idx_claims_customer_id ON claims(customer_id);
        CREATE INDEX IF NOT EXISTS idx_claims_created_at ON claims(created_at);
        CREATE INDEX IF NOT EXISTS idx_claims_status ON claims(status);
        CREATE INDEX IF NOT EXISTS idx_claim_fields_claim_id ON claim_fields(claim_id);
        CREATE INDEX IF NOT EXISTS idx_conversations_user_id ON conversations(user_id);
        CREATE INDEX IF NOT EXISTS idx_conversations_claim_id ON conversations(claim_id);
        CREATE INDEX IF NOT EXISTS idx_timeline_events_claim_id ON timeline_events(claim_id);
        CREATE INDEX IF NOT EXISTS idx_evidence_assets_claim_id ON evidence_assets(claim_id);
        CREATE INDEX IF NOT EXISTS idx_evidence_assets_user_id ON evidence_assets(user_id);
        CREATE INDEX IF NOT EXISTS idx_evidence_checks_sha256 ON evidence_checks(sha256_hash);
        CREATE INDEX IF NOT EXISTS idx_evidence_checks_claim_id ON evidence_checks(claim_id);
        CREATE INDEX IF NOT EXISTS idx_evidence_checks_evidence_id ON evidence_checks(evidence_id);
        CREATE INDEX IF NOT EXISTS idx_reports_claim_id ON reports(claim_id);
        CREATE INDEX IF NOT EXISTS idx_reports_user_id ON reports(user_id);
        CREATE INDEX IF NOT EXISTS idx_claim_status_events_claim_id ON claim_status_events(claim_id);
        CREATE INDEX IF NOT EXISTS idx_audit_logs_user_id ON audit_logs(user_id);
        CREATE INDEX IF NOT EXISTS idx_audit_logs_claim_id ON audit_logs(claim_id);
        CREATE INDEX IF NOT EXISTS idx_audit_logs_timestamp ON audit_logs(timestamp);
        CREATE INDEX IF NOT EXISTS idx_capture_sessions_user_id ON capture_sessions(user_id);
        CREATE INDEX IF NOT EXISTS idx_capture_sessions_claim_id ON capture_sessions(claim_id);
        CREATE INDEX IF NOT EXISTS idx_capture_sessions_status ON capture_sessions(status);
        CREATE INDEX IF NOT EXISTS idx_insurer_submissions_claim_id ON insurer_submissions(claim_id);
        CREATE INDEX IF NOT EXISTS idx_evidence_verifications_sha256 ON evidence_verifications(sha256);
        CREATE INDEX IF NOT EXISTS idx_evidence_verifications_decision ON evidence_verifications(decision);
        CREATE INDEX IF NOT EXISTS idx_evidence_verifications_created_at ON evidence_verifications(created_at);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE IF EXISTS evidence_verifications CASCADE;
        DROP TABLE IF EXISTS insurer_submissions CASCADE;
        DROP TABLE IF EXISTS capture_sessions CASCADE;
        DROP TABLE IF EXISTS audit_logs CASCADE;
        DROP TABLE IF EXISTS claim_status_events CASCADE;
        DROP TABLE IF EXISTS reports CASCADE;
        DROP TABLE IF EXISTS evidence_checks CASCADE;
        DROP TABLE IF EXISTS evidence_assets CASCADE;
        DROP TABLE IF EXISTS timeline_events CASCADE;
        DROP TABLE IF EXISTS claim_fields CASCADE;
        DROP TABLE IF EXISTS conversations CASCADE;
        DROP TABLE IF EXISTS claims CASCADE;
        DROP TABLE IF EXISTS user_consents CASCADE;
        DROP TABLE IF EXISTS users CASCADE;
        """
    )
