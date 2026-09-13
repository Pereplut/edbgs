"""Alembic environment.

Implements NFR-OPS-01 (schema migrations are part of the deployable unit;
CLAUDE.md requires an Alembic migration for every schema change, no
`create_all` outside tests). Async engine per the async template, since
the project's only supported driver is `asyncpg`.

The database URL is taken from `edbgs.settings.Settings` (env var
`EDBGS_DATABASE_URL`) rather than the `sqlalchemy.url` placeholder in
`alembic.ini`, so migrations always target the same database as the
application without needing a second place to configure it.
"""

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

import edbgs.models  # noqa: F401 - registers every mapped class on Base.metadata
from edbgs.models.base import Base
from edbgs.settings import get_settings

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Drive the connection URL from application settings (EDBGS_DATABASE_URL)
# rather than alembic.ini, so `docker compose` / CI only need one place to
# configure it.
config.set_main_option("sqlalchemy.url", get_settings().database_url)

# `import edbgs.models` above is what populates `Base.metadata`; importing
# only `Base` would give autogenerate an empty schema and cheerfully write a
# migration that drops every table.
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """In this scenario we need to create an Engine
    and associate a connection with the context.

    """

    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""

    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
