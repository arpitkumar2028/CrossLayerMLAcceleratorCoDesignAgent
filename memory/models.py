"""SQLAlchemy 2.0 ORM models supporting both SQLite (local/dev) and PostgreSQL (team/prod).

Missing metrics are always stored as SQL NULL (never imputed zeros).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    """Shared declarative base for Alembic migrations and runtime ORM."""


class Sweep(Base):
    """Co-design sweep grouping multiple candidate runs and their Pareto frontier."""

    __tablename__ = "sweeps"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed', 'cancelled')",
            name="ck_sweeps_status",
        ),
        CheckConstraint(
            "patch_mode IN ('config', 'rtl_guarded')",
            name="ck_sweeps_patch_mode",
        ),
        Index("idx_sweeps_status", "status"),
    )

    sweep_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("organizations.org_id", ondelete="SET NULL"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )
    strategy: Mapped[str] = mapped_column(String(64), nullable=False, default="heuristic")
    patch_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="config")
    budget: Mapped[int | None] = mapped_column(Integer, nullable=True)
    seed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    llm_provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    llm_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    config_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    runs: Mapped[list[Run]] = relationship("Run", back_populates="sweep")
    pareto_points: Mapped[list[ParetoPoint]] = relationship(
        "ParetoPoint", back_populates="sweep", cascade="all, delete-orphan"
    )


class Run(Base):
    """Single candidate evaluation run (proxy or signoff stage)."""

    __tablename__ = "runs"
    __table_args__ = (
        CheckConstraint("stage IN ('proxy', 'signoff')", name="ck_runs_stage"),
        CheckConstraint(
            "status IN ('pending', 'running', 'accepted', 'rejected', 'reverted', 'blocked', 'error')",
            name="ck_runs_status",
        ),
        CheckConstraint("wall_time_s IS NULL OR wall_time_s >= 0.0", name="ck_runs_wall_time_nonneg"),
        Index("idx_runs_status", "status"),
        Index("idx_runs_stage", "stage"),
        Index("idx_runs_parent", "parent_run_id"),
        Index("idx_runs_diff_hash", "git_diff_hash"),
        Index("idx_runs_sweep", "sweep_id"),
    )

    run_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
    )
    sweep_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("sweeps.sweep_id", ondelete="SET NULL"), nullable=True
    )
    org_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("organizations.org_id", ondelete="SET NULL"), nullable=True
    )
    parent_run_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("runs.run_id", ondelete="SET NULL"), nullable=True
    )
    hypothesis_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    stage: Mapped[str] = mapped_column(String(16), nullable=False)
    config_json: Mapped[str] = mapped_column(Text, nullable=False)
    proxy_metrics_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    signoff_metrics_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    metric_deltas_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    wall_time_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    git_branch: Mapped[str | None] = mapped_column(String(256), nullable=True)
    git_commit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    git_diff_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    log_dir: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Phase D concurrency & auditability fields
    worker_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    llm_prompt_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    llm_response_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    artifact_prefix: Mapped[str | None] = mapped_column(String(512), nullable=True)
    evidence_bundle_uri: Mapped[str | None] = mapped_column(String(1024), nullable=True)

    sweep: Mapped[Sweep | None] = relationship("Sweep", back_populates="runs")
    guardrail_events: Mapped[list[GuardrailEvent]] = relationship(
        "GuardrailEvent", back_populates="run", cascade="all, delete-orphan"
    )
    pareto_entries: Mapped[list[ParetoPoint]] = relationship(
        "ParetoPoint", back_populates="run", cascade="all, delete-orphan"
    )

    def to_dict(self) -> dict[str, Any]:
        import json

        def _load(raw: str | None) -> Any:
            return json.loads(raw) if raw is not None else None

        return {
            "run_id": self.run_id,
            "created_at": self.created_at,
            "sweep_id": self.sweep_id,
            "org_id": self.org_id,
            "parent_run_id": self.parent_run_id,
            "hypothesis_id": self.hypothesis_id,
            "stage": self.stage,
            "config_json": self.config_json,
            "config": _load(self.config_json),
            "proxy_metrics_json": self.proxy_metrics_json,
            "proxy_metrics": _load(self.proxy_metrics_json),
            "signoff_metrics_json": self.signoff_metrics_json,
            "signoff_metrics": _load(self.signoff_metrics_json),
            "metric_deltas_json": self.metric_deltas_json,
            "metric_deltas": _load(self.metric_deltas_json),
            "wall_time_s": self.wall_time_s,
            "git_branch": self.git_branch,
            "git_commit": self.git_commit,
            "git_diff_hash": self.git_diff_hash,
            "status": self.status,
            "reason": self.reason,
            "log_dir": self.log_dir,
            "worker_id": self.worker_id,
            "llm_prompt_digest": self.llm_prompt_digest,
            "llm_response_digest": self.llm_response_digest,
            "artifact_prefix": self.artifact_prefix,
            "evidence_bundle_uri": self.evidence_bundle_uri,
        }


class ParetoPoint(Base):
    """Materialized Pareto frontier point linked to a sweep and run."""

    __tablename__ = "pareto_points"
    __table_args__ = (
        CheckConstraint("stage IN ('proxy', 'signoff')", name="ck_pareto_stage"),
        UniqueConstraint("sweep_id", "run_id", "stage", name="uq_pareto_sweep_run_stage"),
        Index("idx_pareto_sweep_stage", "sweep_id", "stage"),
        Index("idx_pareto_dominated", "dominated"),
    )

    point_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sweep_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("sweeps.sweep_id", ondelete="CASCADE"), nullable=False
    )
    run_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("runs.run_id", ondelete="CASCADE"), nullable=False
    )
    stage: Mapped[str] = mapped_column(String(16), nullable=False)
    objectives_json: Mapped[str] = mapped_column(Text, nullable=False)
    dominated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    adp_um2_cycles: Mapped[float | None] = mapped_column(Float, nullable=True)
    edp_pj_cycles: Mapped[float | None] = mapped_column(Float, nullable=True)
    hypervolume_contrib: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    sweep: Mapped[Sweep] = relationship("Sweep", back_populates="pareto_points")
    run: Mapped[Run] = relationship("Run", back_populates="pareto_entries")


class GuardrailEvent(Base):
    """Deterministic policy / guardrail verdict attached to a run."""

    __tablename__ = "guardrail_events"
    __table_args__ = (
        CheckConstraint("severity IN ('block', 'warn')", name="ck_guardrail_severity"),
        Index("idx_guardrail_run", "run_id"),
    )

    event_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("runs.run_id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
    )
    rule_id: Mapped[str] = mapped_column(String(128), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    file_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    evidence: Mapped[str | None] = mapped_column(Text, nullable=True)

    run: Mapped[Run] = relationship("Run", back_populates="guardrail_events")

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "run_id": self.run_id,
            "created_at": self.created_at,
            "rule_id": self.rule_id,
            "severity": self.severity,
            "file_path": self.file_path,
            "message": self.message,
            "evidence": self.evidence,
        }


class Organization(Base):
    """Tenant organization owning API keys, quotas, runs, and webhooks."""

    __tablename__ = "organizations"
    __table_args__ = (
        CheckConstraint("max_runs_per_day >= 1", name="ck_orgs_max_runs_pos"),
        CheckConstraint("max_concurrent_jobs >= 1", name="ck_orgs_max_conc_pos"),
    )

    org_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    max_runs_per_day: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    max_concurrent_jobs: Mapped[int] = mapped_column(Integer, nullable=False, default=4)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    api_keys: Mapped[list[ApiKey]] = relationship(
        "ApiKey", back_populates="org", cascade="all, delete-orphan"
    )
    webhooks: Mapped[list[Webhook]] = relationship(
        "Webhook", back_populates="org", cascade="all, delete-orphan"
    )


class ApiKey(Base):
    """SHA-256-hashed API key with RBAC role (`viewer`, `engineer`, `admin`)."""

    __tablename__ = "api_keys"
    __table_args__ = (
        CheckConstraint("role IN ('viewer', 'engineer', 'admin')", name="ck_api_keys_role"),
        Index("idx_api_keys_org", "org_id"),
    )

    key_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("organizations.org_id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="viewer")
    revoked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    org: Mapped[Organization] = relationship("Organization", back_populates="api_keys")


class Webhook(Base):
    """Per-organization HMAC-signed webhook subscription."""

    __tablename__ = "webhooks"
    __table_args__ = (Index("idx_webhooks_org", "org_id"),)

    webhook_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("organizations.org_id", ondelete="CASCADE"), nullable=False
    )
    url: Mapped[str] = mapped_column(String(1024), nullable=False)
    signing_secret: Mapped[str] = mapped_column(String(128), nullable=False)
    events_csv: Mapped[str] = mapped_column(
        String(256), nullable=False, default="run.accepted,run.blocked,run.reverted,run.error"
    )
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    org: Mapped[Organization] = relationship("Organization", back_populates="webhooks")
    deliveries: Mapped[list[WebhookDelivery]] = relationship(
        "WebhookDelivery", back_populates="webhook", cascade="all, delete-orphan"
    )


class WebhookDelivery(Base):
    """Audit log of every webhook dispatch attempt."""

    __tablename__ = "webhook_deliveries"
    __table_args__ = (Index("idx_webhook_deliveries_hook", "webhook_id"),)

    delivery_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    webhook_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("webhooks.webhook_id", ondelete="CASCADE"), nullable=False
    )
    run_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("runs.run_id", ondelete="SET NULL"), nullable=True
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    signature_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    webhook: Mapped[Webhook] = relationship("Webhook", back_populates="deliveries")
