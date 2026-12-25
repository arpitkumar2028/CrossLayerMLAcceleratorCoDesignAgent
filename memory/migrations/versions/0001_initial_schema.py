"""Initial schema for sweeps, runs, pareto_points, and guardrail_events.

Handles both fresh SQLite/PostgreSQL databases and upgrading legacy Phase-A/B/C
SQLite runs.db files in place without losing existing rows.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _table_names(bind: sa.Connection) -> set[str]:
    return set(sa.inspect(bind).get_table_names())


def _column_names(bind: sa.Connection, table: str) -> set[str]:
    return {col["name"] for col in sa.inspect(bind).get_columns(table)}


def _index_names(bind: sa.Connection, table: str) -> set[str]:
    return {idx["name"] for idx in sa.inspect(bind).get_indexes(table)}


def upgrade() -> None:
    bind = op.get_bind()
    tables = _table_names(bind)
    is_sqlite = bind.dialect.name == "sqlite"

    # 1. sweeps
    if "sweeps" not in tables:
        op.create_table(
            "sweeps",
            sa.Column("sweep_id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("strategy", sa.String(length=64), nullable=False, server_default="heuristic"),
            sa.Column("patch_mode", sa.String(length=32), nullable=False, server_default="config"),
            sa.Column("budget", sa.Integer(), nullable=True),
            sa.Column("seed", sa.Integer(), nullable=True),
            sa.Column("llm_provider", sa.String(length=64), nullable=True),
            sa.Column("llm_model", sa.String(length=128), nullable=True),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="pending"),
            sa.Column("config_json", sa.Text(), nullable=True),
            sa.Column("summary_json", sa.Text(), nullable=True),
            sa.CheckConstraint(
                "status IN ('pending', 'running', 'completed', 'failed', 'cancelled')",
                name="ck_sweeps_status",
            ),
            sa.CheckConstraint(
                "patch_mode IN ('config', 'rtl_guarded')",
                name="ck_sweeps_patch_mode",
            ),
        )
        op.create_index("idx_sweeps_status", "sweeps", ["status"])

    # 2. runs (create fresh or upgrade legacy SQLite table non-destructively)
    if "runs" not in tables:
        op.create_table(
            "runs",
            sa.Column("run_id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("created_at", sa.String(length=64), nullable=False),
            sa.Column(
                "sweep_id",
                sa.Integer(),
                sa.ForeignKey("sweeps.sweep_id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column(
                "parent_run_id",
                sa.Integer(),
                sa.ForeignKey("runs.run_id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("hypothesis_id", sa.String(length=128), nullable=True),
            sa.Column("stage", sa.String(length=16), nullable=False),
            sa.Column("config_json", sa.Text(), nullable=False),
            sa.Column("proxy_metrics_json", sa.Text(), nullable=True),
            sa.Column("signoff_metrics_json", sa.Text(), nullable=True),
            sa.Column("metric_deltas_json", sa.Text(), nullable=True),
            sa.Column("wall_time_s", sa.Float(), nullable=True),
            sa.Column("git_branch", sa.String(length=256), nullable=True),
            sa.Column("git_commit", sa.String(length=64), nullable=True),
            sa.Column("git_diff_hash", sa.String(length=64), nullable=True),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="pending"),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("log_dir", sa.Text(), nullable=True),
            sa.Column("worker_id", sa.String(length=128), nullable=True),
            sa.Column("llm_prompt_digest", sa.String(length=64), nullable=True),
            sa.Column("llm_response_digest", sa.String(length=64), nullable=True),
            sa.Column("artifact_prefix", sa.String(length=512), nullable=True),
            sa.Column("evidence_bundle_uri", sa.String(length=1024), nullable=True),
            sa.CheckConstraint("stage IN ('proxy', 'signoff')", name="ck_runs_stage"),
            sa.CheckConstraint(
                "status IN ('pending', 'running', 'accepted', 'rejected', 'reverted', 'blocked', 'error')",
                name="ck_runs_status",
            ),
            sa.CheckConstraint("wall_time_s IS NULL OR wall_time_s >= 0.0", name="ck_runs_wall_time_nonneg"),
        )
        op.create_index("idx_runs_status", "runs", ["status"])
        op.create_index("idx_runs_stage", "runs", ["stage"])
        op.create_index("idx_runs_parent", "runs", ["parent_run_id"])
        op.create_index("idx_runs_diff_hash", "runs", ["git_diff_hash"])
        op.create_index("idx_runs_sweep", "runs", ["sweep_id"])
    else:
        existing_cols = _column_names(bind, "runs")
        new_cols: list[sa.Column[object]] = [
            sa.Column("sweep_id", sa.Integer(), nullable=True),
            sa.Column("worker_id", sa.String(length=128), nullable=True),
            sa.Column("llm_prompt_digest", sa.String(length=64), nullable=True),
            sa.Column("llm_response_digest", sa.String(length=64), nullable=True),
            sa.Column("artifact_prefix", sa.String(length=512), nullable=True),
            sa.Column("evidence_bundle_uri", sa.String(length=1024), nullable=True),
        ]
        to_add = [c for c in new_cols if c.name not in existing_cols]
        if to_add:
            if is_sqlite:
                with op.batch_alter_table("runs") as batch_op:
                    for col in to_add:
                        batch_op.add_column(col)
            else:
                for col in to_add:
                    op.add_column("runs", col)
                if any(c.name == "sweep_id" for c in to_add):
                    op.create_foreign_key(
                        "fk_runs_sweep_id", "runs", "sweeps", ["sweep_id"], ["sweep_id"], ondelete="SET NULL"
                    )
        existing_idxs = _index_names(bind, "runs")
        if "idx_runs_sweep" not in existing_idxs:
            op.create_index("idx_runs_sweep", "runs", ["sweep_id"])

    # 3. pareto_points
    if "pareto_points" not in tables:
        op.create_table(
            "pareto_points",
            sa.Column("point_id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "sweep_id",
                sa.Integer(),
                sa.ForeignKey("sweeps.sweep_id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "run_id",
                sa.Integer(),
                sa.ForeignKey("runs.run_id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("stage", sa.String(length=16), nullable=False),
            sa.Column("objectives_json", sa.Text(), nullable=False),
            sa.Column("dominated", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("adp_um2_cycles", sa.Float(), nullable=True),
            sa.Column("edp_pj_cycles", sa.Float(), nullable=True),
            sa.Column("hypervolume_contrib", sa.Float(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.CheckConstraint("stage IN ('proxy', 'signoff')", name="ck_pareto_stage"),
            sa.UniqueConstraint("sweep_id", "run_id", "stage", name="uq_pareto_sweep_run_stage"),
        )
        op.create_index("idx_pareto_sweep_stage", "pareto_points", ["sweep_id", "stage"])
        op.create_index("idx_pareto_dominated", "pareto_points", ["dominated"])

    # 4. guardrail_events
    if "guardrail_events" not in tables:
        op.create_table(
            "guardrail_events",
            sa.Column("event_id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "run_id",
                sa.Integer(),
                sa.ForeignKey("runs.run_id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("created_at", sa.String(length=64), nullable=False),
            sa.Column("rule_id", sa.String(length=128), nullable=False),
            sa.Column("severity", sa.String(length=16), nullable=False),
            sa.Column("file_path", sa.Text(), nullable=True),
            sa.Column("message", sa.Text(), nullable=False),
            sa.Column("evidence", sa.Text(), nullable=True),
            sa.CheckConstraint("severity IN ('block', 'warn')", name="ck_guardrail_severity"),
        )
        op.create_index("idx_guardrail_run", "guardrail_events", ["run_id"])


def downgrade() -> None:
    bind = op.get_bind()
    tables = _table_names(bind)
    if "pareto_points" in tables:
        op.drop_table("pareto_points")
    if "guardrail_events" in tables:
        op.drop_table("guardrail_events")
    if "runs" in tables:
        op.drop_table("runs")
    if "sweeps" in tables:
        op.drop_table("sweeps")
