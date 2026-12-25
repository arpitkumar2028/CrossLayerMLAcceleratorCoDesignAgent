"""SQLAlchemy 2.0 engine/session factory & concurrency-safe CRUD for SQLite and PostgreSQL."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

from sqlalchemy import Engine, create_engine, event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from memory.models import GuardrailEvent, ParetoPoint, Run, Sweep

T = TypeVar("T")

DEFAULT_SQLITE_PATH = Path(__file__).resolve().parent / "runs.db"
DEFAULT_DATABASE_URL = f"sqlite:///{DEFAULT_SQLITE_PATH.as_posix()}"


def resolve_database_url(database_url: str | None = None) -> str:
    """Resolve DATABASE_URL from argument, environment, or default local SQLite path."""
    url = (database_url or os.environ.get("DATABASE_URL") or "").strip()
    if not url:
        return DEFAULT_DATABASE_URL
    # Normalize legacy postgres:// URLs for SQLAlchemy 2.0 + psycopg3
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url.removeprefix("postgres://")
    elif url.startswith("postgresql://") and "+psycopg" not in url and "+psycopg2" not in url:
        url = "postgresql+psycopg://" + url.removeprefix("postgresql://")
    return url


def is_sqlite_url(url: str) -> bool:
    return url.startswith("sqlite:")


def create_db_engine(database_url: str | None = None) -> Engine:
    """Create a concurrency-hardened SQLAlchemy Engine for SQLite or PostgreSQL."""
    url = resolve_database_url(database_url)
    if is_sqlite_url(url):
        # Ensure parent directory exists for file-backed SQLite URLs
        if url.startswith("sqlite:///") and not url.startswith("sqlite:///:memory:"):
            raw_path = url.removeprefix("sqlite:///")
            Path(raw_path).parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(
            url,
            future=True,
            connect_args={"timeout": 30.0, "check_same_thread": False},
        )

        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_conn: Any, _conn_record: Any) -> None:
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.execute("PRAGMA foreign_keys=ON;")
            cursor.execute("PRAGMA busy_timeout=30000;")
            cursor.close()

        return engine

    return create_engine(
        url,
        future=True,
        pool_pre_ping=True,
        pool_size=int(os.environ.get("DB_POOL_SIZE", "10")),
        max_overflow=int(os.environ.get("DB_MAX_OVERFLOW", "10")),
    )


def get_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)


@contextmanager
def session_scope(engine: Engine) -> Iterator[Session]:
    """Provide a transactional scope around a series of operations."""
    factory = get_session_factory(engine)
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def run_with_retry(fn: Callable[[], T], *, attempts: int = 5, base_delay_s: float = 0.05) -> T:
    """Retry transient SQLite lock errors with bounded exponential backoff."""
    last_exc: Exception | None = None
    for i in range(attempts):
        try:
            return fn()
        except OperationalError as exc:
            msg = str(exc).lower()
            if "locked" not in msg and "busy" not in msg:
                raise
            last_exc = exc
            time.sleep(base_delay_s * (2**i))
    assert last_exc is not None
    raise last_exc


def _dumps_or_none(value: dict[str, Any] | None) -> str | None:
    if value is None:
        return None
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def create_sweep(
    engine: Engine,
    *,
    name: str,
    org_id: int | None = None,
    strategy: str = "heuristic",
    patch_mode: str = "config",
    budget: int | None = None,
    seed: int | None = None,
    llm_provider: str | None = None,
    llm_model: str | None = None,
    status: str = "running",
    config: dict[str, Any] | None = None,
) -> int:
    def _op() -> int:
        with session_scope(engine) as session:
            sweep = Sweep(
                org_id=org_id,
                name=name,
                strategy=strategy,
                patch_mode=patch_mode,
                budget=budget,
                seed=seed,
                llm_provider=llm_provider,
                llm_model=llm_model,
                status=status,
                config_json=_dumps_or_none(config),
            )
            session.add(sweep)
            session.flush()
            return int(sweep.sweep_id)

    return run_with_retry(_op)


def create_run(
    engine: Engine,
    *,
    stage: str,
    config: dict[str, Any],
    status: str = "pending",
    sweep_id: int | None = None,
    org_id: int | None = None,
    parent_run_id: int | None = None,
    hypothesis_id: str | None = None,
    proxy_metrics: dict[str, Any] | None = None,
    signoff_metrics: dict[str, Any] | None = None,
    metric_deltas: dict[str, Any] | None = None,
    wall_time_s: float | None = None,
    git_branch: str | None = None,
    git_commit: str | None = None,
    git_diff_hash: str | None = None,
    reason: str | None = None,
    log_dir: str | None = None,
    worker_id: str | None = None,
    llm_prompt_digest: str | None = None,
    llm_response_digest: str | None = None,
    artifact_prefix: str | None = None,
    evidence_bundle_uri: str | None = None,
) -> int:
    def _op() -> int:
        with session_scope(engine) as session:
            row = Run(
                sweep_id=sweep_id,
                org_id=org_id,
                parent_run_id=parent_run_id,
                hypothesis_id=hypothesis_id,
                stage=stage,
                config_json=json.dumps(config, sort_keys=True, separators=(",", ":")),
                proxy_metrics_json=_dumps_or_none(proxy_metrics),
                signoff_metrics_json=_dumps_or_none(signoff_metrics),
                metric_deltas_json=_dumps_or_none(metric_deltas),
                wall_time_s=wall_time_s,
                git_branch=git_branch,
                git_commit=git_commit,
                git_diff_hash=git_diff_hash,
                status=status,
                reason=reason,
                log_dir=log_dir,
                worker_id=worker_id,
                llm_prompt_digest=llm_prompt_digest,
                llm_response_digest=llm_response_digest,
                artifact_prefix=artifact_prefix,
                evidence_bundle_uri=evidence_bundle_uri,
            )
            session.add(row)
            session.flush()
            return int(row.run_id)

    return run_with_retry(_op)


def update_run(
    engine: Engine,
    run_id: int,
    *,
    status: str | None = None,
    proxy_metrics: dict[str, Any] | None = None,
    signoff_metrics: dict[str, Any] | None = None,
    metric_deltas: dict[str, Any] | None = None,
    wall_time_s: float | None = None,
    git_branch: str | None = None,
    git_commit: str | None = None,
    git_diff_hash: str | None = None,
    reason: str | None = None,
    log_dir: str | None = None,
    worker_id: str | None = None,
    llm_prompt_digest: str | None = None,
    llm_response_digest: str | None = None,
    artifact_prefix: str | None = None,
    evidence_bundle_uri: str | None = None,
) -> None:
    def _op() -> None:
        with session_scope(engine) as session:
            row = session.get(Run, run_id)
            if row is None:
                raise LookupError(f"run_id {run_id} not found")
            if status is not None:
                row.status = status
            if proxy_metrics is not None:
                row.proxy_metrics_json = _dumps_or_none(proxy_metrics)
            if signoff_metrics is not None:
                row.signoff_metrics_json = _dumps_or_none(signoff_metrics)
            if metric_deltas is not None:
                row.metric_deltas_json = _dumps_or_none(metric_deltas)
            if wall_time_s is not None:
                row.wall_time_s = wall_time_s
            if git_branch is not None:
                row.git_branch = git_branch
            if git_commit is not None:
                row.git_commit = git_commit
            if git_diff_hash is not None:
                row.git_diff_hash = git_diff_hash
            if reason is not None:
                row.reason = reason
            if log_dir is not None:
                row.log_dir = log_dir
            if worker_id is not None:
                row.worker_id = worker_id
            if llm_prompt_digest is not None:
                row.llm_prompt_digest = llm_prompt_digest
            if llm_response_digest is not None:
                row.llm_response_digest = llm_response_digest
            if artifact_prefix is not None:
                row.artifact_prefix = artifact_prefix
            if evidence_bundle_uri is not None:
                row.evidence_bundle_uri = evidence_bundle_uri

    run_with_retry(_op)


def add_guardrail_event(
    engine: Engine,
    *,
    run_id: int,
    rule_id: str,
    severity: str,
    message: str,
    file_path: str | None = None,
    evidence: str | None = None,
) -> int:
    def _op() -> int:
        with session_scope(engine) as session:
            evt = GuardrailEvent(
                run_id=run_id,
                rule_id=rule_id,
                severity=severity,
                file_path=file_path,
                message=message,
                evidence=evidence,
            )
            session.add(evt)
            session.flush()
            return int(evt.event_id)

    return run_with_retry(_op)


def record_pareto_point(
    engine: Engine,
    *,
    sweep_id: int,
    run_id: int,
    stage: str,
    objectives: dict[str, float],
    dominated: bool = False,
    adp_um2_cycles: float | None = None,
    edp_pj_cycles: float | None = None,
    hypervolume_contrib: float | None = None,
) -> int:
    def _op() -> int:
        with session_scope(engine) as session:
            existing = session.execute(
                select(ParetoPoint).where(
                    ParetoPoint.sweep_id == sweep_id,
                    ParetoPoint.run_id == run_id,
                    ParetoPoint.stage == stage,
                )
            ).scalar_one_or_none()
            obj_json = json.dumps(objectives, sort_keys=True, separators=(",", ":"))
            if existing is not None:
                existing.objectives_json = obj_json
                existing.dominated = dominated
                existing.adp_um2_cycles = adp_um2_cycles
                existing.edp_pj_cycles = edp_pj_cycles
                existing.hypervolume_contrib = hypervolume_contrib
                session.flush()
                return int(existing.point_id)
            pt = ParetoPoint(
                sweep_id=sweep_id,
                run_id=run_id,
                stage=stage,
                objectives_json=obj_json,
                dominated=dominated,
                adp_um2_cycles=adp_um2_cycles,
                edp_pj_cycles=edp_pj_cycles,
                hypervolume_contrib=hypervolume_contrib,
            )
            session.add(pt)
            session.flush()
            return int(pt.point_id)

    return run_with_retry(_op)


def get_run_with_events(engine: Engine, run_id: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    with session_scope(engine) as session:
        run = session.get(Run, run_id)
        if run is None:
            raise LookupError(f"run_id {run_id} not found")
        events = (
            session.execute(
                select(GuardrailEvent)
                .where(GuardrailEvent.run_id == run_id)
                .order_by(GuardrailEvent.event_id.asc())
            )
            .scalars()
            .all()
        )
        return run.to_dict(), [e.to_dict() for e in events]
