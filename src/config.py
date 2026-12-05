import os
from typing import List, Optional
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # Environment Mode: "development" or "production"
    APP_ENV: str = "development"

    # Database Settings
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5433/invoice_db"
    SYNC_DATABASE_URL: str = "postgresql+psycopg://postgres:postgres@localhost:5433/invoice_db"

    # Celery & Redis Settings
    CELERY_BROKER_URL: str = "redis://localhost:6380/0"
    CELERY_RESULT_BACKEND: str = "redis://localhost:6380/0"

    # Gemini Settings
    GEMINI_API_KEY: str = "PLACEHOLDER_REQUIRED"

    # Admin API Security Key (for operational endpoints like /jobs/recover-stale)
    ADMIN_API_KEY: Optional[str] = None

    # Single-User Authentication & Session Settings (Stage 6.1)
    APP_ADMIN_USERNAME: Optional[str] = None
    APP_ADMIN_PASSWORD_HASH: Optional[str] = None
    SESSION_SECRET_KEY: Optional[str] = None
    SESSION_TTL_HOURS: int = 24

    # Login Rate Limiting (Redis-backed, per client IP)
    LOGIN_RATE_LIMIT_MAX_ATTEMPTS: int = 5
    LOGIN_RATE_LIMIT_WINDOW_SECONDS: int = 300

    # CORS Settings (comma-separated explicit origins; empty = same-origin only)
    CORS_ORIGINS: str = ""

    # OCR & Celery Resource Limits (Stage 6.3)
    OCR_MAX_PAGES: int = 20
    OCR_DPI: int = 200
    CELERY_TASK_SOFT_TIME_LIMIT: int = 180
    CELERY_TASK_TIME_LIMIT: int = 240

    # Operational Monitoring & Alerting Thresholds (Stage 6.4)
    OPS_DISK_WARN_PERCENT: int = 80
    OPS_BACKUP_MAX_AGE_HOURS: int = 36
    OPS_STALE_PENDING_MINUTES: int = 10
    ALERT_WEBHOOK_URL: Optional[str] = None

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

    def validate_security_config(self) -> None:
        """
        Enforce fail-closed security requirements in production.
        Raises RuntimeError if required authentication or session secrets are missing,
        malformed, or still set to template placeholder values.
        Never includes actual secret values in error messages.
        """
        if not self.is_production:
            return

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

        issues = []

        username = (self.APP_ADMIN_USERNAME or "").strip()
        if not username or _is_placeholder(username):
            issues.append("APP_ADMIN_USERNAME (missing or placeholder)")

        pw_hash = (self.APP_ADMIN_PASSWORD_HASH or "").strip()
        if not pw_hash or _is_placeholder(pw_hash):
            issues.append("APP_ADMIN_PASSWORD_HASH (missing or placeholder)")
        elif not pw_hash.startswith("$argon2id$") or pw_hash.count("$") < 5:
            issues.append(
                "APP_ADMIN_PASSWORD_HASH (invalid Argon2id format; wrap in single quotes in .env "
                "to prevent Docker Compose '$' variable interpolation)"
            )

        session_secret = (self.SESSION_SECRET_KEY or "").strip()
        if len(session_secret) < 32 or _is_placeholder(session_secret):
            issues.append("SESSION_SECRET_KEY (must be at least 32 non-placeholder characters)")

        admin_key = (self.ADMIN_API_KEY or "").strip()
        if len(admin_key) < 16 or _is_placeholder(admin_key):
            issues.append("ADMIN_API_KEY (must be at least 16 non-placeholder characters)")

        if int(self.SESSION_TTL_HOURS) < 1:
            issues.append("SESSION_TTL_HOURS (must be >= 1)")

        if issues:
            raise RuntimeError(
                f"Production security configuration invalid. Fix: {'; '.join(issues)}"
            )


settings = Settings()
