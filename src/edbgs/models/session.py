"""Shared async SQLAlchemy engine/session plumbing.

Implements the database half of NFR-OPS-03 (`/healthz` needs a pooled
connection to probe) and NFR-QUAL-01 (typed factories, no ad-hoc engines
scattered through the codebase).

`session_scope` is the one transaction boundary: a request handler or worker
job gets a session, and the block commits on success or rolls back on any
exception. Services never commit themselves, so an action and its audit row
(`FR-AUTH-09`) land together or not at all.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import cache

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


@cache
def get_engine(database_url: str) -> AsyncEngine:
    """Return a process-wide cached async engine for `database_url`.

    Cached by URL (rather than created per request) so the web process,
    worker process and each test run share one pooled engine per distinct
    database instead of exhausting connections with one engine per call.
    """
    return create_async_engine(database_url, pool_pre_ping=True)


@cache
def get_redis(redis_url: str) -> Redis:
    """Return a process-wide cached Redis client for `redis_url`.

    Cached by URL for the same reason as `get_engine`, and *not* created in
    the web process's lifespan: `httpx.ASGITransport` does not run lifespan,
    so anything that lived only on `app.state` would be absent in every test
    and the maintenance middleware would fail on the first request. A cached
    accessor works identically in both, which is the point.
    """
    client: Redis = Redis.from_url(redis_url)
    return client


@cache
def get_sessionmaker(database_url: str) -> async_sessionmaker[AsyncSession]:
    """Return a session factory bound to the cached engine for `database_url`."""
    return async_sessionmaker(get_engine(database_url), expire_on_commit=False)


@asynccontextmanager
async def session_scope(database_url: str) -> AsyncIterator[AsyncSession]:
    """Yield a session that commits on clean exit and rolls back on error."""
    factory = get_sessionmaker(database_url)
    async with factory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        else:
            await session.commit()
