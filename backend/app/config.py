import os
from functools import lru_cache
from typing import Optional, List
from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


APPROVED_INDIAN_REGIONS = frozenset({
    "ap-south-1",
    "ap-south-2",
    "asia-south1",
    "asia-south2",
    "centralindia",
    "southindia",
    "westindia",
    "in-west",
    "in-south",
})


class Settings(BaseSettings):
    app_env: str = "development"
    app_port: int = 8080
    database_url: str = "postgresql://claimsathi:claimsathi_dev@localhost:5432/claimsathi"
    db_timezone: str = "UTC"
    db_ssl_mode: str = "prefer"
    db_pool_min_size: int = 2
    db_pool_max_size: int = 10
    db_region: str = "ap-south-1"

    @field_validator("database_url")
    @classmethod
    def validate_postgres_database_url(cls, v: str) -> str:
        raw = (v or "").strip()
        low = raw.lower()
        if low.startswith("sqlite:") or low.startswith("sqlite+"):
            raise ValueError("SQLite is retired in Stage 2 (S2.1); configure a PostgreSQL DATABASE_URL.")
        allowed_prefixes = ("postgresql://", "postgres://", "postgresql+psycopg://", "postgresql+asyncpg://")
        if not low.startswith(allowed_prefixes):
            raise ValueError(
                "DATABASE_URL must be a PostgreSQL connection string (postgresql://, postgres://, or postgresql+psycopg://)."
            )
        return raw

    @staticmethod
    def normalize_asyncpg_dsn(url: str) -> str:
        cleaned = url.strip()
        if cleaned.startswith("postgresql+psycopg://"):
            return "postgresql://" + cleaned[len("postgresql+psycopg://"):]
        if cleaned.startswith("postgresql+asyncpg://"):
            return "postgresql://" + cleaned[len("postgresql+asyncpg://"):]
        if cleaned.startswith("postgres://"):
            return "postgresql://" + cleaned[len("postgres://"):]
        return cleaned

    def get_asyncpg_dsn(self) -> str:
        return self.normalize_asyncpg_dsn(self.database_url)

    def get_alembic_dsn(self) -> str:
        url = self.database_url.strip()
        if url.startswith("postgresql+psycopg://"):
            return url
        if url.startswith("postgresql+asyncpg://"):
            return "postgresql+psycopg://" + url[len("postgresql+asyncpg://"):]
        if url.startswith("postgresql://"):
            return "postgresql+psycopg://" + url[len("postgresql://"):]
        if url.startswith("postgres://"):
            return "postgresql+psycopg://" + url[len("postgres://"):]
        return url
    cors_origins: List[str] = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]

    # Authentication & Secrets (S2.9 asymmetric rotating JWTs + HMAC pepper)
    claimsathi_jwt_secret: Optional[str] = None
    jwt_algorithm: str = "EdDSA"
    jwt_expiry_seconds: int = 900  # 15 minutes short-lived access token
    jwt_active_kid: str = "cs-ed25519-2026-01"
    jwt_private_key_pem: Optional[str] = None
    jwt_private_key_path: Optional[str] = None
    jwt_verify_public_keys_json: Optional[str] = None
    refresh_token_expiry_seconds: int = 86400 * 7  # 7 days rotating refresh cookie
    cookie_secure: Optional[bool] = None

    # Security Controls
    auth_rate_limit_max_attempts: int = 5
    auth_rate_limit_window_seconds: int = 60
    otp_expiry_seconds: int = 300  # 5 minutes
    otp_max_attempts: int = 3
    allow_test_otp_bypass: bool = False
    otp_rate_limit_max_per_identifier: int = 5
    otp_rate_limit_max_per_ip: int = 25
    register_rate_limit_max_per_ip: int = 25
    handoff_rate_limit_max_per_user: int = 25
    rate_limit_window_seconds: int = 60
    max_image_pixels: int = 40_000_000
    max_image_dimension: int = 8192

    # Cloud Database & Storage (Supabase)
    supabase_url: Optional[str] = None
    supabase_anon_key: Optional[str] = None
    supabase_service_role_key: Optional[str] = None
    supabase_storage_bucket: str = "claimsathi-evidence"

    # Indian-Region WORM Object Storage & Residency Mode (Stage 2 S2.4 / S2.8 / G-04 / G-08)
    residency_mode: str = "standard"  # "standard" | "india_only"
    india_only_mode: bool = False
    india_endpoint_allowlist: List[str] = [
        "localhost",
        "127.0.0.1",
        "::1",
        "api.sarvam.ai",
        "*.sarvam.ai",
        "*.ap-south-1.amazonaws.com",
        "*.ap-south-2.amazonaws.com",
        "*.claimsathi.in",
    ]
    s3_endpoint_url: Optional[str] = None
    s3_region: str = "ap-south-1"
    aws_region: Optional[str] = None
    s3_access_key_id: str = "claimsathi"
    s3_secret_access_key: str = "claimsathi_minio_dev"
    s3_evidence_originals_bucket: str = "claimsathi-evidence-originals"
    s3_derived_artifacts_bucket: str = "claimsathi-derived-artifacts"
    s3_object_lock_mode: str = "COMPLIANCE"
    s3_object_lock_retention_days: int = 365
    s3_sse_algorithm: str = "AES256"
    s3_kms_key_id: Optional[str] = None
    s3_presigned_upload_ttl_seconds: int = 300
    s3_presigned_download_ttl_seconds: int = 60
    s3_force_path_style: bool = True

    # Sarvam AI — Single External AI Provider (STT, TTS, LLM, Document AI)
    sarvam_api_key: Optional[SecretStr] = None
    sarvam_enabled: bool = True
    sarvam_api_base_url: str = "https://api.sarvam.ai"
    sarvam_stt_ws_url: str = "wss://api.sarvam.ai/speech-to-text-realtime/ws"

    # Models
    sarvam_stt_model: str = "saaras:v4"
    sarvam_tts_model: str = "bulbul:v4-flash"
    sarvam_llm_model: str = "sarvam-105b"
    sarvam_conversation_model: str = "sarvam-105b-conversations"

    # Voice configuration (verified bulbul:v4-flash persona IDs from sarvamai==0.1.52)
    sarvam_speech_sample_rate: int = 8000
    sarvam_tts_speaker_en_in: str = "sanchita_en_insurance"
    sarvam_tts_speaker_hi_in: str = "aparna_hi_customer"
    sarvam_tts_speaker_kn_in: str = "chaitra_kn_conversation"
    sarvam_tts_speaker_te_in: str = "kavitha_te_conversation"
    sarvam_tts_speaker_ta_in: str = "gokul_ta_narration"

    # Provider controls
    sarvam_timeout_seconds: float = 30.0
    sarvam_max_retries: int = 2

    # Document AI
    sarvam_document_ai_enabled: bool = True

    # Audio constraints
    max_audio_duration_seconds: float = 30.0
    max_audio_upload_size_bytes: int = 25 * 1024 * 1024  # 25 MB

    # Insurer Integration Adapter & Signed Webhooks (Stage 2 S2.6 / G-09)
    insurer_webhook_default_secret: str = "claimsathi-dev-insurer-webhook-secret"
    insurer_webhook_replay_window_seconds: int = 300

    # Consent-First DigiLocker / API Setu RC & DL Integration (Stage 4 S4.8 / G-18)
    # Never commit live API Setu credentials to the repository.
    digilocker_enabled: bool = False
    digilocker_client_id: Optional[str] = None
    digilocker_client_secret: Optional[str] = None
    digilocker_authorize_url: str = "https://digilocker.meripehchaan.gov.in/public/oauth2/1/authorize"
    digilocker_token_url: str = "https://digilocker.meripehchaan.gov.in/public/oauth2/1/token"
    digilocker_issued_files_url: str = "https://digilocker.meripehchaan.gov.in/public/oauth2/2/xml/issued"
    digilocker_redirect_uri: str = "http://localhost:8080/api/v1/registries/digilocker/callback"
    digilocker_state_ttl_seconds: int = 600

    # Append-Only Evidence Ledger KMS Signing & Optional RFC-3161 TSA (Stage 3 S3.1 / G-08)
    ledger_kms_provider: str = "local_hsm"  # "local_hsm" | "aws_kms" | "http_hsm"
    ledger_kms_key_id: str = "cs-ledger-ed25519-2026-01"
    ledger_kms_endpoint_url: Optional[str] = None
    ledger_kms_private_key_pem: Optional[str] = None
    ledger_kms_public_key_pem: Optional[str] = None
    ledger_tsa_url: Optional[str] = None

    # Signed PDF/A-3B Dossier & BSA Section 63(4) Certificate Pack (Stage 3 S3.2 / S3.3 / G-08)
    dossier_signing_cert_pem: Optional[str] = None
    dossier_signing_key_pem: Optional[str] = None
    dossier_signing_key_passphrase: Optional[str] = None
    dossier_signing_org_name: str = "ClaimSathi AI Trust Services"
    dossier_verification_base_url: str = ""

    # Guided Live Capture & Offline Resumable Upload Policy (Stage 3 S3.4 / S3.5 / S3.11)
    max_fast_track_upload_delay_sec: int = 300

    # Fraud Binding Signals & Multi-Hash + pgvector Near-Duplicate Search (Stage 3 S3.6 / S3.7 / G-12)
    max_location_radius_km: float = 50.0
    max_capture_after_incident_days: int = 30
    max_capture_before_incident_hours: int = 12
    dup_phash_max_hamming: int = 10
    dup_dhash_max_hamming: int = 10
    dup_whash_max_hamming: int = 10
    dup_embedding_cosine_threshold: float = 0.88
    dup_center_crop_cosine_threshold: float = 0.94

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def is_production(self) -> bool:
        return (self.app_env or "").lower() == "production"

    @property
    def is_development_or_test(self) -> bool:
        return not self.is_production

    def get_effective_s3_region(self) -> str:
        return (self.aws_region or self.s3_region or "ap-south-1").strip().lower()

    def is_india_only_active(self, org_processing_mode: Optional[str] = None) -> bool:
        if self.india_only_mode:
            return True
        if (self.residency_mode or "").strip().lower() == "india_only":
            return True
        if (org_processing_mode or "").strip().lower() == "india_only":
            return True
        return False

    def get_effective_india_endpoint_allowlist(self) -> List[str]:
        return [h.strip().lower() for h in (self.india_endpoint_allowlist or []) if h and h.strip()]

    def validate_storage_configuration(self) -> None:
        """Validate Indian-region residency, bucket segregation, and signed URL TTL bounds."""
        originals_bucket = (self.s3_evidence_originals_bucket or "").strip()
        derived_bucket = (self.s3_derived_artifacts_bucket or "").strip()
        if not originals_bucket or not derived_bucket:
            raise RuntimeError("S3 originals and derived bucket names must both be configured.")
        if originals_bucket == derived_bucket:
            raise RuntimeError(
                "CRITICAL: Evidence originals bucket and derived artifacts bucket must be distinct."
            )
        if self.s3_presigned_download_ttl_seconds < 1 or self.s3_presigned_download_ttl_seconds > 60:
            raise RuntimeError(
                "CRITICAL: s3_presigned_download_ttl_seconds must be between 1 and 60 seconds."
            )
        enforced_residency = (self.residency_mode or "").strip().lower() == "india_only"
        region = self.get_effective_s3_region()
        if (self.is_production or enforced_residency) and region not in APPROVED_INDIAN_REGIONS:
            raise RuntimeError(
                f"CRITICAL: Storage region '{region}' is outside approved Indian regions {sorted(APPROVED_INDIAN_REGIONS)}."
            )
        if self.is_production:
            secret_val = (self.s3_secret_access_key or "").strip()
            if not (self.s3_access_key_id or "").strip() or not secret_val or secret_val == "claimsathi_minio_dev":
                raise RuntimeError(
                    "CRITICAL: Production object storage requires non-default S3 credentials."
                )

    def get_cookie_secure(self) -> bool:
        if self.cookie_secure is not None:
            return bool(self.cookie_secure)
        return self.is_production

    def get_cookie_samesite(self) -> str:
        return "strict" if self.is_production else "lax"

    def validate_production_configuration(self):
        """Strict validation of mandatory production secrets and parameters."""
        is_prod = (self.app_env or "").lower() == "production"
        insecure_defaults = [
            "claimsathi-mvp-secret-key-2026-secure",
            "claimsathi-dev-secret-key-2026-not-for-production-min32char",
            "secret",
            "changeme",
            "password",
            "jwt-secret",
        ]
        if is_prod:
            if not self.claimsathi_jwt_secret:
                raise RuntimeError(
                    "CRITICAL: Application startup aborted. 'CLAIMSATHI_JWT_SECRET' environment variable "
                    "is required in production."
                )
            if len(self.claimsathi_jwt_secret.strip()) < 32:
                raise RuntimeError(
                    "CRITICAL: Application startup aborted. 'CLAIMSATHI_JWT_SECRET' must be at least "
                    "32 characters long in production."
                )
            if self.claimsathi_jwt_secret.strip().lower() in insecure_defaults:
                raise RuntimeError(
                    "CRITICAL: Application startup aborted. Insecure default 'CLAIMSATHI_JWT_SECRET' "
                    "detected in production. Provide a cryptographically secure random secret."
                )
            self.validate_postgres_database_url(self.database_url)
            if (self.db_ssl_mode or "").strip().lower() == "disable" or "sslmode=disable" in self.database_url.lower():
                raise RuntimeError(
                    "CRITICAL: Application startup aborted. PostgreSQL SSL cannot be disabled in production."
                )
        self.validate_storage_configuration()
        if is_prod:
            from pathlib import Path
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
            from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

            pem_bytes: Optional[bytes] = None
            if self.jwt_private_key_pem and self.jwt_private_key_pem.strip():
                pem_bytes = self.jwt_private_key_pem.replace("\\n", "\n").encode("utf-8")
            elif self.jwt_private_key_path and self.jwt_private_key_path.strip():
                key_path = Path(self.jwt_private_key_path.strip())
                if key_path.is_file():
                    pem_bytes = key_path.read_bytes()
            if not pem_bytes:
                raise RuntimeError(
                    "CRITICAL: Application startup aborted. Production asymmetric JWT signing requires "
                    "'JWT_PRIVATE_KEY_PEM' or 'JWT_PRIVATE_KEY_PATH'."
                )
            try:
                loaded_key = serialization.load_pem_private_key(pem_bytes, password=None)
            except Exception as exc:
                raise RuntimeError(
                    f"CRITICAL: Application startup aborted. Invalid asymmetric JWT private key: {exc}"
                ) from exc
            if isinstance(loaded_key, Ed25519PrivateKey):
                pass
            elif isinstance(loaded_key, RSAPrivateKey):
                if loaded_key.key_size < 2048:
                    raise RuntimeError(
                        "CRITICAL: Application startup aborted. RSA JWT private key must be at least 2048 bits."
                    )
            else:
                raise RuntimeError(
                    "CRITICAL: Application startup aborted. Production JWT signing key must be Ed25519 or RSA (>=2048 bits)."
                )

    def get_jwt_secret(self) -> str:
        """Return the active JWT secret, or a safe development-only fallback."""
        if self.claimsathi_jwt_secret and self.claimsathi_jwt_secret.strip():
            return self.claimsathi_jwt_secret.strip()
        if (self.app_env or "").lower() == "production":
            raise RuntimeError("CRITICAL: Missing CLAIMSATHI_JWT_SECRET in production.")
        # Clearly marked development-only fallback
        return "claimsathi-dev-secret-key-2026-not-for-production-min32char"


@lru_cache()
def get_settings() -> Settings:
    s = Settings()
    return s
