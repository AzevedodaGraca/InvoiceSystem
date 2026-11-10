import os
from typing import Optional
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # Database Settings
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5433/invoice_db"
    SYNC_DATABASE_URL: str = "postgresql+psycopg://postgres:postgres@localhost:5433/invoice_db"

    # Celery & Redis Settings
    CELERY_BROKER_URL: str = "redis://localhost:6380/0"
    CELERY_RESULT_BACKEND: str = "redis://localhost:6380/0"

    # Gemini Settings
    GEMINI_API_KEY: str = "PLACEHOLDER_REQUIRED"

    # Admin Security Settings
    ADMIN_API_KEY: Optional[str] = None

    # General Settings
    UPLOAD_DIR: str = "./uploads"
    LOG_LEVEL: str = "INFO"

    # Settings configurations to load from .env
    model_config = SettingsConfigDict(
        env_file=os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env"),
        env_file_encoding="utf-8",
        extra="ignore"
    )


settings = Settings()
