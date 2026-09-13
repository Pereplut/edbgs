"""Wait for the database schema before the worker runs anything.

Implements NFR-OPS-01's process split safely. `web` owns the migration
(`alembic upgrade head` in its command); `worker` and `eddn` start in
parallel with it, gated only on Postgres being *reachable*, which says
nothing about whether the schema is current. Several cron jobs carry
`run_at_startup=True`, so on a fresh deployment they fire into a database
that is still being migrated and fail with `UndefinedTableError`.

The failure is transient — the next scheduled run succeeds — but a
stack trace on every deploy is exactly the noise that teaches an operator
to stop reading the log, and on a first install a job could otherwise run
against a half-applied schema. So the worker blocks until the recorded
revision matches the head in its own image, and says so.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text

from edbgs.logging import log_extra
from edbgs.models.session import get_engine

logger = logging.getLogger(__name__)

# Long enough to cover a cold start with a backlog of migrations to apply,
# short enough that a genuinely wrong DSN is reported rather than hung on.
WAIT_TIMEOUT_SECONDS = 300.0
POLL_INTERVAL_SECONDS = 2.0

# Where to look for `alembic.ini`. The working directory first, because
# that is how both the containers (`WORKDIR /app`) and the test suite run;
# then the source tree, which finds it for an editable install invoked from
# somewhere else. The package itself is installed into `site-packages` and
# ships no migrations, so `__file__` alone is not a reliable anchor.
_CONFIG_CANDIDATES = (
    Path.cwd() / "alembic.ini",
    Path(__file__).resolve().parents[2] / "alembic.ini",
)


class SchemaNotReadyError(RuntimeError):
    """The schema did not reach head within the timeout."""


def find_alembic_config() -> Path:
    """Locate `alembic.ini`, or say where it was looked for."""
    for candidate in _CONFIG_CANDIDATES:
        if candidate.is_file():
            return candidate
    looked = ", ".join(str(c) for c in _CONFIG_CANDIDATES)
    raise SchemaNotReadyError(f"no alembic.ini found (looked in: {looked})")


def head_revision(config_path: Path | None = None) -> str:
    """The head revision of the migrations shipped alongside this code."""
    path = config_path or find_alembic_config()
    script = ScriptDirectory.from_config(Config(str(path)))
    head = script.get_current_head()
    if head is None:  # pragma: no cover - an image with no migrations
        raise SchemaNotReadyError("no migrations found in this image")
    return head


async def current_revision(database_url: str) -> str | None:
    """The revision the database records, or None if it has never migrated."""
    engine = get_engine(database_url)
    async with engine.connect() as conn:
        exists = await conn.scalar(text("SELECT to_regclass('alembic_version')"))
        if exists is None:
            return None
        revision = await conn.scalar(text("SELECT version_num FROM alembic_version"))
        return str(revision) if revision is not None else None


async def wait_for_schema(
    database_url: str,
    *,
    timeout_seconds: float = WAIT_TIMEOUT_SECONDS,
    poll_interval_seconds: float = POLL_INTERVAL_SECONDS,
) -> str:
    """Block until the database is at this image's head revision.

    Returns the revision. Raises `SchemaNotReadyError` on timeout rather
    than starting work against a schema of unknown shape.
    """
    head = head_revision()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    waited = False

    while True:
        # A connection failure here is the same "not ready yet" as a stale
        # revision: `web` may still be holding the migration's lock.
        try:
            current = await current_revision(database_url)
        except Exception as exc:  # noqa: BLE001 - retried, and reported on timeout
            current = None
            last_error: str | None = f"{type(exc).__name__}: {exc}"
        else:
            last_error = None

        if current == head:
            if waited:
                logger.info("schema.ready", extra=log_extra(revision=head))
            return head

        if loop.time() >= deadline:
            raise SchemaNotReadyError(
                f"database is at {current!r}, expected {head!r}, after "
                f"{timeout_seconds:.0f}s"
                + (f" (last error: {last_error})" if last_error else "")
            )

        if not waited:
            waited = True
            logger.info(
                "schema.waiting",
                extra=log_extra(current=current, expected=head, error=last_error),
            )
        await asyncio.sleep(poll_interval_seconds)
