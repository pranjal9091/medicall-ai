"""Async SQLAlchemy engine, SQLite WAL pragmas, and transaction helpers."""

import asyncio
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from medicall_api.config import Settings
from medicall_api.errors import DatabaseBusyError


def _ensure_sqlite_parent_dir(database_url: str) -> None:
    """Create parent directory for file-backed SQLite URLs if missing."""
    prefix = "sqlite+aiosqlite:///"
    if not database_url.startswith(prefix):
        return
    raw_path = database_url[len(prefix) :].split("?", 1)[0]
    if raw_path in ("", ":memory:") or raw_path.startswith("file:"):
        return
    Path(raw_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)


def create_db_engine(settings: Settings) -> AsyncEngine:
    """Create an async SQLAlchemy engine configured for SQLite WAL or PostgreSQL."""
    _ensure_sqlite_parent_dir(settings.database_url)
    engine_kwargs: dict[str, Any] = {
        "echo": False,
        "pool_pre_ping": True,
    }
    if settings.is_sqlite():
        engine_kwargs["connect_args"] = {
            "timeout": settings.sqlite_busy_timeout_ms / 1000.0,
        }

    engine = create_async_engine(settings.database_url, **engine_kwargs)

    if settings.is_sqlite():
        busy_timeout_ms = settings.sqlite_busy_timeout_ms

        @event.listens_for(engine.sync_engine, "connect")
        def _on_sqlite_connect(dbapi_connection: Any, _record: Any) -> None:
            # Let SQLAlchemy explicitly issue BEGIN / BEGIN IMMEDIATE via `begin` hook.
            dbapi_connection.isolation_level = None
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA foreign_keys=ON;")
            cursor.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)};")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.close()

        @event.listens_for(engine.sync_engine, "begin")
        def _on_sqlite_begin(conn: Any) -> None:
            mode = (
                "BEGIN IMMEDIATE"
                if conn.get_execution_options().get("sqlite_immediate")
                else "BEGIN"
            )
            conn.exec_driver_sql(mode)

    return engine


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Create an async session factory with expire_on_commit disabled."""
    return async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )


def _is_sqlite_lock_error(exc: OperationalError) -> bool:
    msg = str(exc.orig or exc).lower()
    return "database is locked" in msg or "database table is locked" in msg or "busy" in msg


@asynccontextmanager
async def immediate_write_session(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    """Open an AsyncSession whose transaction starts with BEGIN IMMEDIATE on SQLite."""
    bind = session_factory.kw.get("bind")
    if isinstance(bind, AsyncEngine) and bind.dialect.name == "sqlite":
        async with (
            AsyncSession(
                bind=bind.execution_options(sqlite_immediate=True),
                expire_on_commit=False,
                autoflush=False,
            ) as session,
            session.begin(),
        ):
            yield session
        return

    async with session_factory() as session, session.begin():
        yield session


async def run_in_write_transaction[T](
    session_factory: async_sessionmaker[AsyncSession],
    fn: Callable[[AsyncSession], Awaitable[T]],
    *,
    max_retries: int = 3,
) -> T:
    """Execute a write callback inside an immediate transaction with bounded lock retries."""
    attempt = 0
    while True:
        try:
            async with immediate_write_session(session_factory) as session:
                return await fn(session)
        except OperationalError as exc:
            if not _is_sqlite_lock_error(exc) or attempt >= max_retries:
                if _is_sqlite_lock_error(exc):
                    raise DatabaseBusyError(
                        "The scheduling database is temporarily busy. Please retry."
                    ) from exc
                raise
            attempt += 1
            backoff = min(0.05 * (2**attempt) + random.uniform(0.005, 0.025), 0.5)
            await asyncio.sleep(backoff)


async def check_database_health(engine: AsyncEngine) -> dict[str, Any]:
    """Run lightweight DB connectivity and SQLite WAL diagnostics."""
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))
        if conn.dialect.name == "sqlite":
            journal = (await conn.execute(text("PRAGMA journal_mode;"))).scalar_one()
            fk = (await conn.execute(text("PRAGMA foreign_keys;"))).scalar_one()
            return {
                "connected": True,
                "dialect": "sqlite",
                "journal_mode": str(journal),
                "foreign_keys_enabled": bool(fk),
            }
        return {"connected": True, "dialect": conn.dialect.name}
