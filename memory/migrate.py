"""Programmatic Alembic migration runner (works inside repo or installed wheel)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from alembic import command
from alembic.config import Config

from memory.engine import resolve_database_url

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def _build_alembic_config(database_url: str | None = None) -> Config:
    url = resolve_database_url(database_url)
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", url)
    cfg.attributes["sqlalchemy.url"] = url
    return cfg


def upgrade_db(database_url: str | None = None, revision: str = "head") -> str:
    """Apply Alembic migrations up to `revision` for SQLite or PostgreSQL."""
    url = resolve_database_url(database_url)
    cfg = _build_alembic_config(url)
    command.upgrade(cfg, revision)
    return url


def downgrade_db(database_url: str | None = None, revision: str = "base") -> str:
    """Roll back Alembic migrations to `revision`."""
    url = resolve_database_url(database_url)
    cfg = _build_alembic_config(url)
    command.downgrade(cfg, revision)
    return url


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Alembic migrations for SQLite or PostgreSQL")
    parser.add_argument("--database-url", default=None, help="Overrides DATABASE_URL")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_up = sub.add_parser("upgrade", help="Upgrade database schema")
    p_up.add_argument("--revision", default="head")
    p_down = sub.add_parser("downgrade", help="Downgrade database schema")
    p_down.add_argument("--revision", default="base")
    sub.add_parser("current", help="Print current Alembic revision")

    args = parser.parse_args(argv)
    if args.cmd == "upgrade":
        url = upgrade_db(args.database_url, args.revision)
        print(json.dumps({"ok": True, "action": "upgrade", "revision": args.revision, "database_url": url}))
        return 0
    if args.cmd == "downgrade":
        url = downgrade_db(args.database_url, args.revision)
        print(json.dumps({"ok": True, "action": "downgrade", "revision": args.revision, "database_url": url}))
        return 0
    if args.cmd == "current":
        cfg = _build_alembic_config(args.database_url)
        command.current(cfg)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
