
"""Database engine, connection pooling, and session management.

Supports asynchronous PostgreSQL (asyncpg), synchronous PostgreSQL
(psycopg2), and SQLite for local development and testing.
"""

from typing import Any, AsyncGenerator, Dict, Generator

from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings
from app.core.logging import logger


def get_async_database_url(url: str) -> str:
    """Ensure URL uses an asynchronous database driver."""

    if url.startswith("sqlite://") and not url.startswith("sqlite+aiosqlite://"):
        return url.replace("sqlite://", "sqlite+aiosqlite://", 1)

    if url.startswith("postgresql://"):
        return url.replace(
            "postgresql://",
            "postgresql+asyncpg://",
            1,
        )

    if url.startswith("postgresql+psycopg2://"):
        return url.replace(
            "postgresql+psycopg2://",
            "postgresql+asyncpg://",
            1,
        )

    return url


def get_sync_database_url(url: str) -> str:
    """Ensure URL uses the synchronous psycopg2 or SQLite driver."""

    if url.startswith("sqlite+aiosqlite://"):
        return url.replace("sqlite+aiosqlite://", "sqlite://", 1)

    if url.startswith("postgresql+asyncpg://"):
        return url.replace(
            "postgresql+asyncpg://",
            "postgresql+psycopg2://",
            1,
        )

    if url.startswith("postgresql://"):
        return url.replace(
            "postgresql://",
            "postgresql+psycopg2://",
            1,
        )

    return url


# ---------------------------------------------------------
# Asynchronous database configuration
# ---------------------------------------------------------

async_db_url = get_async_database_url(settings.DATABASE_URL)

async_connect_args: Dict[str, Any] = {}

async_engine_kwargs: Dict[str, Any] = {
    "echo": False,
    "pool_pre_ping": settings.DATABASE_POOL_PRE_PING,
}

if async_db_url.startswith("sqlite"):
    async_connect_args["check_same_thread"] = False
    async_engine_kwargs["connect_args"] = async_connect_args
else:
    async_engine_kwargs["pool_size"] = settings.DATABASE_POOL_SIZE
    async_engine_kwargs["max_overflow"] = settings.DATABASE_MAX_OVERFLOW
    async_engine_kwargs["pool_recycle"] = 300

async_engine: AsyncEngine = create_async_engine(
    async_db_url,
    **async_engine_kwargs,
)

AsyncSessionLocal = async_sessionmaker(
    bind=async_engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


# ---------------------------------------------------------
# Synchronous database configuration
# ---------------------------------------------------------

sync_db_url = get_sync_database_url(settings.DATABASE_URL)

sync_connect_args: Dict[str, Any] = {}

sync_engine_kwargs: Dict[str, Any] = {
    "echo": False,
    "pool_pre_ping": settings.DATABASE_POOL_PRE_PING,
}

engine = None
SessionLocal = None

if sync_db_url.startswith("sqlite"):
    sync_connect_args["check_same_thread"] = False
    sync_engine_kwargs["connect_args"] = sync_connect_args

    engine = create_engine(
        sync_db_url,
        **sync_engine_kwargs,
    )

    SessionLocal = sessionmaker(
        bind=engine,
        autocommit=False,
        autoflush=False,
    )

else:
    try:
        engine = create_engine(
            sync_db_url,
            **sync_engine_kwargs,
        )

        SessionLocal = sessionmaker(
            bind=engine,
            autocommit=False,
            autoflush=False,
        )

    except Exception:
        logger.exception(
            "Failed to initialize synchronous database engine. "
            "Check DATABASE_URL format and PostgreSQL driver installation."
        )

        engine = None
        SessionLocal = None


# ---------------------------------------------------------
# Async database dependency
# ---------------------------------------------------------

async def get_async_db() -> AsyncGenerator[AsyncSession, None]:
    """Provide an asynchronous database session."""

    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


# ---------------------------------------------------------
# Sync database dependency
# ---------------------------------------------------------

def get_db() -> Generator[Session, None, None]:
    """Provide a synchronous database session."""

    if SessionLocal is None:
        raise RuntimeError(
            "Synchronous database is unavailable. "
            "Check the database initialization logs."
        )

    db = SessionLocal()

    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


# ---------------------------------------------------------
# Local development database initialization
# ---------------------------------------------------------

def init_db() -> None:
    """Create tables only in local development and testing."""

    if settings.ENVIRONMENT.lower() == "production":
        logger.warning(
            "Automatic table creation is blocked in production. "
            "Use Alembic migrations."
        )
        return

    if engine is None:
        raise RuntimeError("Synchronous database engine is unavailable.")

    from app.db.base import Base
    import app.models.aqi_cache  # noqa: F401
    import app.models.aqi_record  # noqa: F401

    Base.metadata.create_all(bind=engine)


# ---------------------------------------------------------
# Database readiness check
# ---------------------------------------------------------

async def check_database_readiness() -> Dict[str, Any]:
    """Check database connectivity and PostGIS availability."""

    readiness: Dict[str, Any] = {
        "connected": False,
        "dialect": async_engine.dialect.name,
        "driver": async_engine.dialect.driver,
        "postgis_installed": False,
        "postgis_version": None,
        "error": None,
    }

    try:
        async with async_engine.connect() as conn:
            result = await conn.execute(text("SELECT 1"))

            readiness["connected"] = result.scalar() == 1

            if readiness["dialect"] == "postgresql":
                try:
                    postgis_result = await conn.execute(
                        text("SELECT PostGIS_Version()")
                    )

                    version = postgis_result.scalar()

                    if version:
                        readiness["postgis_installed"] = True
                        readiness["postgis_version"] = str(version)

                except Exception as pg_error:
                    readiness["postgis_installed"] = False
                    readiness["postgis_error"] = str(pg_error)

    except Exception as exc:
        readiness["connected"] = False
        readiness["error"] = str(exc)

    return readiness
