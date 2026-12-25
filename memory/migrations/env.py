"""Alembic environment supporting both SQLite and PostgreSQL via DATABASE_URL."""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool

from memory.engine import create_db_engine, is_sqlite_url, resolve_database_url
from memory.models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _get_url() -> str:
    override = config.attributes.get("sqlalchemy.url") or config.get_main_option("sqlalchemy.url")
    # Prefer DATABASE_URL env var or explicit attribute override
    import os

    if config.attributes.get("sqlalchemy.url"):
        return resolve_database_url(str(config.attributes["sqlalchemy.url"]))
    if os.environ.get("DATABASE_URL"):
        return resolve_database_url(None)
    return resolve_database_url(override)


def run_migrations_offline() -> None:
    url = _get_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=is_sqlite_url(url),
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = config.attributes.get("connection")
    if connectable is not None:
        url = str(connectable.engine.url)
        context.configure(
            connection=connectable,
            target_metadata=target_metadata,
            render_as_batch=is_sqlite_url(url),
        )
        with context.begin_transaction():
            context.run_migrations()
        return

    url = _get_url()
    engine = create_db_engine(url)
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=is_sqlite_url(url),
            poolclass=pool.NullPool,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
