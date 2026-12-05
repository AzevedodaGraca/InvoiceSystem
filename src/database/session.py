from contextlib import contextmanager
from typing import Any, AsyncGenerator, Dict, Generator, Optional

from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, sessionmaker

from src.config import Settings, settings

VALID_DB_SSL_MODES = frozenset(
    {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}
)


def _normalize_ssl_mode(raw_mode: Optional[str]) -> Optional[str]:
    if raw_mode is None:
        return None
    mode = raw_mode.strip().lower()
    if not mode:
        return None
    if mode not in VALID_DB_SSL_MODES:
        raise ValueError(
            f"Invalid DB_SSL_MODE '{raw_mode}'. "
            f"Expected one of: {', '.join(sorted(VALID_DB_SSL_MODES))}."
        )
    return mode


def build_async_connect_args(cfg: Settings = settings) -> Dict[str, Any]:
    """
    Build asyncpg connect_args supporting managed PostgreSQL / Supabase SSL
    and optional PgBouncer transaction-pooler statement_cache_size.
    Returns an empty dict for local non-SSL PostgreSQL defaults.
    """
    connect_args: Dict[str, Any] = {}
    ssl_mode = _normalize_ssl_mode(cfg.DB_SSL_MODE)
    if ssl_mode:
        connect_args["ssl"] = ssl_mode
    if cfg.DB_STATEMENT_CACHE_SIZE is not None:
        connect_args["statement_cache_size"] = max(0, int(cfg.DB_STATEMENT_CACHE_SIZE))
    return connect_args


def build_sync_connect_args(cfg: Settings = settings) -> Dict[str, Any]:
    """
    Build psycopg (v3) connect_args supporting managed PostgreSQL / Supabase SSL.
    Returns an empty dict for local non-SSL PostgreSQL defaults.
    """
    connect_args: Dict[str, Any] = {}
    ssl_mode = _normalize_ssl_mode(cfg.DB_SSL_MODE)
    if ssl_mode:
        connect_args["sslmode"] = ssl_mode
    return connect_args


def build_engine_kwargs(cfg: Settings = settings, *, is_async: bool = True) -> Dict[str, Any]:
    """
    Build SQLAlchemy engine keyword arguments with configurable connection pool
    limits (e.g. smaller pools on Supabase Free) and optional SSL settings.
    """
    kwargs: Dict[str, Any] = {
        "echo": False,
        "pool_pre_ping": True,
        "pool_recycle": 1800,
        "pool_size": max(1, int(cfg.DB_POOL_SIZE)),
        "max_overflow": max(0, int(cfg.DB_MAX_OVERFLOW)),
    }
    connect_args = (
        build_async_connect_args(cfg) if is_async else build_sync_connect_args(cfg)
    )
    if connect_args:
        kwargs["connect_args"] = connect_args
    return kwargs


# 1. Async database engine and session maker (for FastAPI endpoints)
async_engine = create_async_engine(
    settings.DATABASE_URL,
    **build_engine_kwargs(settings, is_async=True),
)

AsyncSessionLocal = async_sessionmaker(
    bind=async_engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)

# 2. Sync database engine and session maker (for Celery worker & Alembic)
sync_engine = create_engine(
    settings.SYNC_DATABASE_URL,
    **build_engine_kwargs(settings, is_async=False),
)

SessionLocal = sessionmaker(
    bind=sync_engine,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)


# FastAPI dependency for async database sessions
async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


# Context manager for sync sessions in Celery workers
@contextmanager
def get_sync_db() -> Generator[Session, None, None]:
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
