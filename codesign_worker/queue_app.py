"""Celery application backed by Redis (JSON-only serialization, late acks)."""

from __future__ import annotations

import os

from celery import Celery


def build_celery_app(
    *,
    broker_url: str | None = None,
    result_backend: str | None = None,
) -> Celery:
    broker = (broker_url or os.environ.get("REDIS_URL") or "redis://localhost:6379/0").strip()
    backend = (result_backend or os.environ.get("CELERY_RESULT_BACKEND") or broker).strip()
    app = Celery("codesign_worker", broker=broker, backend=backend, include=["codesign_worker.tasks"])
    app.conf.update(
        # Security: JSON only — never allow pickle deserialization.
        task_serializer="json",
        accept_content=["json"],
        result_serializer="json",
        timezone="UTC",
        enable_utc=True,
        # Reliability under concurrent EDA jobs
        task_acks_late=True,
        worker_prefetch_multiplier=1,
        task_track_started=True,
        task_reject_on_worker_lost=True,
        result_expires=86400,
        task_always_eager=os.environ.get("CELERY_ALWAYS_EAGER", "0") in ("1", "true", "yes"),
        task_eager_propagates=True,
    )
    return app


celery_app = build_celery_app()
