import os
from typing import List, Optional
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # Environment Mode: "development" or "production"
    APP_ENV: str = "development"

    # Database Settings (PostgreSQL / Supabase)
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5433/invoice_db"
    SYNC_DATABASE_URL: str = "postgresql+psycopg://postgres:postgres@localhost:5433/invoice_db"
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20
    DB_SSL_MODE: Optional[str] = None
    DB_STATEMENT_CACHE_SIZE: Optional[int] = None

    # Execution Mode (Portfolio Edition: strictly synchronous, zero Redis/Celery)
    ASYNC_PROCESSING_ENABLED: bool = False

    # Admin API Security Key (for operational endpoints like /ops/status)
    ADMIN_API_KEY: Optional[str] = None

    # Single-User Authentication & Signed Session Settings (Portfolio Phase 3B)
    APP_ADMIN_USERNAME: Optional[str] = None
    APP_ADMIN_PASSWORD_HASH: Optional[str] = None
    SESSION_BACKEND: str = "signed"
    SESSION_SECRET_KEY: Optional[str] = None
    SESSION_TTL_HOURS: int = 12

    # Login Rate Limiting (in-memory, bounded, per client IP)
    LOGIN_RATE_LIMIT_MAX_ATTEMPTS: int = 5
    LOGIN_RATE_LIMIT_WINDOW_SECONDS: int = 300

    # CORS Settings (comma-separated explicit origins; empty = same-origin only)
    CORS_ORIGINS: str = ""

    # OCR Resource Limits
    OCR_MAX_PAGES: int = 20
    OCR_DPI: int = 200

    # Operational Monitoring & Alerting Thresholds
    OPS_DISK_WARN_PERCENT: int = 80
    OPS_BACKUP_MAX_AGE_HOURS: int = 36
    OPS_STALE_PENDING_MINUTES: int = 10
    ALERT_WEBHOOK_URL: Optional[str] = None

    # Storage Backend Settings (Portfolio Edition — Phase 2)
    # Supported values: "local" (default) or "supabase"
    STORAGE_BACKEND: str = "local"
    SUPABASE_URL: Optional[str] = None
    SUPABASE_SERVICE_ROLE_KEY: Optional[str] = None
    SUPABASE_STORAGE_BUCKET: str = "invoices"
    SUPABASE_STORAGE_TIMEOUT_SECONDS: float = 15.0

    # General Settings
    UPLOAD_DIR: str = "./uploads"
    QUARANTINE_DIR: str = "./quarantine"
    BACKUP_DIR: str = "./backups"
    BACKUP_RETENTION_COUNT: int = 14
    BACKUP_PG_DOCKER_SERVICE: str = "postgres"
    LOG_LEVEL: str = "INFO"

    # Settings configurations to load from .env
    model_config = SettingsConfigDict(
        env_file=os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def is_production(self) -> bool:
        return self.APP_ENV.strip().lower() == "production"

    @property
    def cors_origins_list(self) -> List[str]:
        if not self.CORS_ORIGINS or not self.CORS_ORIGINS.strip():
            return []
        origins = []
        for raw in self.CORS_ORIGINS.split(","):
            origin = raw.strip().rstrip("/")
            if origin and origin != "*":
                origins.append(origin)
        return origins

    @property
    def storage_backend_normalized(self) -> str:
        return (self.STORAGE_BACKEND or "local").strip().lower()

    @property
    def session_backend_normalized(self) -> str:
        return (self.SESSION_BACKEND or "signed").strip().lower()

    @staticmethod
    def _is_placeholder(value: str) -> bool:
        lower = value.strip().lower()
        return any(
            marker in lower
            for marker in (
                "replace_with_",
                "your_",
                "placeholder",
                "changeme",
                "change_me",
            )
        )

    def validate_storage_config(self) -> None:
        """
        Validate storage backend configuration.
        Local storage never requires Supabase credentials.
        Supabase storage fails closed if URL, service role key, or bucket are missing/invalid.
        Never includes secret values in error messages.
        """
        backend = self.storage_backend_normalized
        if backend not in ("local", "supabase"):
            raise RuntimeError(
                "Invalid STORAGE_BACKEND configuration. Expected 'local' or 'supabase'."
            )

        if backend != "supabase":
            return

        issues = []

        url = (self.SUPABASE_URL or "").strip()
        if not url or self._is_placeholder(url) or not url.startswith("https://"):
            issues.append("SUPABASE_URL (must be a valid https:// project URL)")

        service_key = (self.SUPABASE_SERVICE_ROLE_KEY or "").strip()
        if not service_key or self._is_placeholder(service_key) or len(service_key) < 20:
            issues.append("SUPABASE_SERVICE_ROLE_KEY (missing or placeholder)")

        bucket = (self.SUPABASE_STORAGE_BUCKET or "").strip()
        if (
            not bucket
            or self._is_placeholder(bucket)
            or "/" in bucket
            or "\\" in bucket
            or ".." in bucket
        ):
            issues.append("SUPABASE_STORAGE_BUCKET (missing or invalid bucket name)")

        if float(self.SUPABASE_STORAGE_TIMEOUT_SECONDS) <= 0:
            issues.append("SUPABASE_STORAGE_TIMEOUT_SECONDS (must be > 0)")

        if issues:
            raise RuntimeError(
                f"Supabase storage configuration invalid. Fix: {'; '.join(issues)}"
            )

    def validate_security_config(self) -> None:
        """
        Enforce fail-closed security requirements in production.
        Raises RuntimeError if required authentication or session secrets are missing,
        malformed, or still set to template placeholder values.
        Never includes actual secret values in error messages.
        """
        if not self.is_production:
            return

        issues = []

        if self.session_backend_normalized != "signed":
            issues.append("SESSION_BACKEND (Portfolio Edition requires 'signed')")

        username = (self.APP_ADMIN_USERNAME or "").strip()
        if not username or self._is_placeholder(username):
            issues.append("APP_ADMIN_USERNAME (missing or placeholder)")

        pw_hash = (self.APP_ADMIN_PASSWORD_HASH or "").strip()
        if not pw_hash or self._is_placeholder(pw_hash):
            issues.append("APP_ADMIN_PASSWORD_HASH (missing or placeholder)")
        elif not pw_hash.startswith("$argon2id$") or pw_hash.count("$") < 5:
            issues.append(
                "APP_ADMIN_PASSWORD_HASH (invalid Argon2id format; wrap in single quotes in .env "
                "to prevent '$' variable interpolation)"
            )

        session_secret = (self.SESSION_SECRET_KEY or "").strip()
        if len(session_secret) < 32 or self._is_placeholder(session_secret):
            issues.append("SESSION_SECRET_KEY (must be at least 32 non-placeholder characters)")

        admin_key = (self.ADMIN_API_KEY or "").strip()
        if len(admin_key) < 16 or self._is_placeholder(admin_key):
            issues.append("ADMIN_API_KEY (must be at least 16 non-placeholder characters)")

        if int(self.SESSION_TTL_HOURS) < 1:
            issues.append("SESSION_TTL_HOURS (must be >= 1)")

        if issues:
            raise RuntimeError(
                f"Production security configuration invalid. Fix: {'; '.join(issues)}"
            )

        self.validate_storage_config()


settings = Settings()
