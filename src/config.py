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
        Raises RuntimeError if required authentication or session secrets are missing or weak.
        """
        if not self.is_production:
            return

        missing = []
        if not self.APP_ADMIN_USERNAME or not self.APP_ADMIN_USERNAME.strip():
            missing.append("APP_ADMIN_USERNAME")
        if not self.APP_ADMIN_PASSWORD_HASH or not self.APP_ADMIN_PASSWORD_HASH.strip():
            missing.append("APP_ADMIN_PASSWORD_HASH")
        if not self.SESSION_SECRET_KEY or len(self.SESSION_SECRET_KEY.strip()) < 32:
            missing.append("SESSION_SECRET_KEY (must be at least 32 characters)")

        if missing:
            raise RuntimeError(
                f"Production security configuration incomplete. Missing or invalid: {', '.join(missing)}"
            )


settings = Settings()
