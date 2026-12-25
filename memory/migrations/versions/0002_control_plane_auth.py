"""Control-plane auth, RBAC, quotas, and webhooks tables.

Revision ID: 0002_control_plane_auth
Revises: 0001_initial_schema
Create Date: 2026-12-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_control_plane_auth"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _table_names(bind: sa.Connection) -> set[str]:
    return set(sa.inspect(bind).get_table_names())


def _column_names(bind: sa.Connection, table: str) -> set[str]:
    return {col["name"] for col in sa.inspect(bind).get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    tables = _table_names(bind)
    is_sqlite = bind.dialect.name == "sqlite"

    if "organizations" not in tables:
        op.create_table(
            "organizations",
            sa.Column("org_id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("slug", sa.String(length=64), nullable=False, unique=True),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("max_runs_per_day", sa.Integer(), nullable=False, server_default="100"),
            sa.Column("max_concurrent_jobs", sa.Integer(), nullable=False, server_default="4"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.CheckConstraint("max_runs_per_day >= 1", name="ck_orgs_max_runs_pos"),
            sa.CheckConstraint("max_concurrent_jobs >= 1", name="ck_orgs_max_conc_pos"),
        )

    if "api_keys" not in tables:
        op.create_table(
            "api_keys",
            sa.Column("key_id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "org_id",
                sa.Integer(),
                sa.ForeignKey("organizations.org_id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("key_prefix", sa.String(length=16), nullable=False),
            sa.Column("key_hash", sa.String(length=64), nullable=False, unique=True),
            sa.Column("role", sa.String(length=16), nullable=False, server_default="viewer"),
            sa.Column("revoked", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
            sa.CheckConstraint("role IN ('viewer', 'engineer', 'admin')", name="ck_api_keys_role"),
        )
        op.create_index("idx_api_keys_org", "api_keys", ["org_id"])

    if "webhooks" not in tables:
        op.create_table(
            "webhooks",
            sa.Column("webhook_id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "org_id",
                sa.Integer(),
                sa.ForeignKey("organizations.org_id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("url", sa.String(length=1024), nullable=False),
            sa.Column("signing_secret", sa.String(length=128), nullable=False),
            sa.Column(
                "events_csv",
                sa.String(length=256),
                nullable=False,
                server_default="run.accepted,run.blocked,run.reverted,run.error",
            ),
            sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("idx_webhooks_org", "webhooks", ["org_id"])

    if "webhook_deliveries" not in tables:
        op.create_table(
            "webhook_deliveries",
            sa.Column("delivery_id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "webhook_id",
                sa.Integer(),
                sa.ForeignKey("webhooks.webhook_id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "run_id",
                sa.Integer(),
                sa.ForeignKey("runs.run_id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("event_type", sa.String(length=64), nullable=False),
            sa.Column("status_code", sa.Integer(), nullable=True),
            sa.Column("ok", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("error", sa.Text(), nullable=True),
            sa.Column("signature_sha256", sa.String(length=64), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("idx_webhook_deliveries_hook", "webhook_deliveries", ["webhook_id"])

    for tbl in ("sweeps", "runs"):
        if tbl in tables and "org_id" not in _column_names(bind, tbl):
            col = sa.Column("org_id", sa.Integer(), nullable=True)
            if is_sqlite:
                with op.batch_alter_table(tbl) as batch_op:
                    batch_op.add_column(col)
            else:
                op.add_column(tbl, col)
                op.create_foreign_key(
                    f"fk_{tbl}_org_id", tbl, "organizations", ["org_id"], ["org_id"], ondelete="SET NULL"
                )


def downgrade() -> None:
    bind = op.get_bind()
    tables = _table_names(bind)
    for tbl in ("webhook_deliveries", "webhooks", "api_keys", "organizations"):
        if tbl in tables:
            op.drop_table(tbl)
