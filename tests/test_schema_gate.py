"""The startup gate that keeps the worker and the EDDN subscriber off a
schema that is not there yet.

`web` owns `alembic upgrade head`; `worker` and `eddn` start in parallel
with it and are gated only on Postgres being reachable. Without this, a
`run_at_startup` cron fires into a half-migrated database and fails with
`UndefinedTableError` — transient, but a stack trace on every deploy.

Requires a real Postgres — marked `db`.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.schema_gate import (
    SchemaNotReadyError,
    current_revision,
    find_alembic_config,
    head_revision,
    wait_for_schema,
)

pytestmark = [pytest.mark.db, pytest.mark.asyncio]


class TestHeadRevision:
    async def test_it_reads_the_head_shipped_with_the_code(self) -> None:
        """Not a constant: it is whatever this checkout's migrations end at."""
        head = head_revision()

        assert head
        assert head.isalnum()

    async def test_it_finds_the_config_the_containers_actually_see(self) -> None:
        """`WORKDIR /app` in the image, repo root under pytest — the package
        is installed into site-packages and ships no migrations, so the
        working directory is what has to resolve."""
        assert find_alembic_config().is_file()
        assert find_alembic_config().name == "alembic.ini"


class TestCurrentRevision:
    async def test_it_reports_the_migrated_revision(
        self, db: AsyncSession, test_database_url: str
    ) -> None:
        assert await current_revision(test_database_url) == head_revision()

    async def test_a_database_that_has_never_migrated_reads_as_none(
        self, db: AsyncSession, test_database_url: str
    ) -> None:
        """Not an error — it is the ordinary state of a first deployment
        for the second or two before `web` finishes."""
        await db.execute(text("ALTER TABLE alembic_version RENAME TO alembic_version_x"))
        await db.commit()
        try:
            assert await current_revision(test_database_url) is None
        finally:
            await db.execute(
                text("ALTER TABLE alembic_version_x RENAME TO alembic_version")
            )
            await db.commit()


class TestWaitForSchema:
    async def test_it_returns_at_once_when_the_schema_is_current(
        self, db: AsyncSession, test_database_url: str
    ) -> None:
        assert await wait_for_schema(test_database_url) == head_revision()

    async def test_it_waits_and_then_proceeds_when_the_migration_lands(
        self, db: AsyncSession, test_database_url: str
    ) -> None:
        """The case this exists for: the schema arrives while we wait."""
        await db.execute(text("UPDATE alembic_version SET version_num = 'older'"))
        await db.commit()

        async def apply_the_migration() -> None:
            await asyncio.sleep(0.2)
            await db.execute(
                text("UPDATE alembic_version SET version_num = :head"),
                {"head": head_revision()},
            )
            await db.commit()

        waiter = asyncio.create_task(
            wait_for_schema(test_database_url, poll_interval_seconds=0.05)
        )
        await apply_the_migration()

        assert await asyncio.wait_for(waiter, timeout=5) == head_revision()

    async def test_it_raises_rather_than_running_against_the_wrong_schema(
        self, db: AsyncSession, test_database_url: str
    ) -> None:
        """A wrong DSN or a migration that never lands must be reported,
        not waited on forever and not quietly ignored."""
        await db.execute(text("UPDATE alembic_version SET version_num = 'older'"))
        await db.commit()
        try:
            with pytest.raises(SchemaNotReadyError) as raised:
                await wait_for_schema(
                    test_database_url,
                    timeout_seconds=0.3,
                    poll_interval_seconds=0.05,
                )

            # The message has to name both revisions, or the operator is
            # left guessing which end is stale.
            assert "older" in str(raised.value)
            assert head_revision() in str(raised.value)
        finally:
            await db.execute(
                text("UPDATE alembic_version SET version_num = :head"),
                {"head": head_revision()},
            )
            await db.commit()
