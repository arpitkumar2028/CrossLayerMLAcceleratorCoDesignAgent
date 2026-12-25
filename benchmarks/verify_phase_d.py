"""Exit-gate verifier: two concurrent Celery workers on Postgres + Redis + MinIO."""

from __future__ import annotations

import json
import os
import sys

from codesign_worker.evidence import verify_evidence_bundle
from codesign_worker.storage import build_artifact_store
from codesign_worker.tasks import execute_worker_job
from memory.engine import create_db_engine, create_sweep, get_run_with_events
from memory.migrate import upgrade_db


def main() -> int:
    db_url = os.environ["DATABASE_URL"]
    redis_url = os.environ["REDIS_URL"]
    print(f"[verify_phase_d] DATABASE_URL={db_url.split('@')[-1]} REDIS_URL={redis_url}", flush=True)

    # 1. Run Alembic migrations against live PostgreSQL
    upgrade_db(db_url, "head")
    engine = create_db_engine(db_url)
    try:
        sweep_id = create_sweep(
            engine,
            name="phase_d_concurrent_gate",
            strategy="celery_smoke",
            budget=2,
            seed=2026,
        )
    finally:
        engine.dispose()

    store = build_artifact_store()

    # 2. Enqueue 2 jobs concurrently onto Redis + Celery
    p1 = {
        "sweep_id": sweep_id,
        "stage": "signoff",
        "mode": "smoke",
        "hypothesis_id": "phase_d_job_1",
        "config": {
            "precision_bits": 1,
            "num_lanes": 8,
            "vec_len": 16,
            "fixture_area_um2": 40441.3,
            "fixture_cell_count": 5189,
            "fixture_wns_ns": 4.539,
            "fixture_power_mw": 2.456,
        },
        "diff_text": "--- a/benchmarks/baseline/config.json\n+++ b/benchmarks/baseline/config.json\n",
        "llm_prompt_text": "Propose compact BNN tile candidate for Phase D worker 1",
        "llm_response_text": '{"precision_bits": 1, "num_lanes": 8}',
    }
    p2 = {
        "sweep_id": sweep_id,
        "stage": "signoff",
        "mode": "smoke",
        "hypothesis_id": "phase_d_job_2",
        "config": {
            "precision_bits": 4,
            "num_lanes": 4,
            "vec_len": 16,
            "fixture_area_um2": 32120.0,
            "fixture_cell_count": 4120,
            "fixture_wns_ns": 2.150,
            "fixture_power_mw": 1.980,
        },
        "diff_text": "--- a/benchmarks/baseline/config.json\n+++ b/benchmarks/baseline/config.json\n",
        "llm_prompt_text": "Propose compact INT4 tile candidate for Phase D worker 2",
        "llm_response_text": '{"precision_bits": 4, "num_lanes": 4}',
    }

    async_a = execute_worker_job.delay(p1)
    async_b = execute_worker_job.delay(p2)
    res_a = async_a.get(timeout=120)
    res_b = async_b.get(timeout=120)

    # 3. Verify DB rows, distinct worker artifacts, and cryptographic evidence bundles in MinIO/S3
    engine = create_db_engine(db_url)
    checks: list[dict[str, object]] = []
    try:
        for res in (res_a, res_b):
            assert res["ok"] is True, f"Worker job failed: {res}"
            run_row, _events = get_run_with_events(engine, res["run_id"])
            assert run_row["status"] == "accepted"
            assert run_row["evidence_bundle_uri"] == res["evidence_bundle_uri"]
            bundle_bytes = store.get_bytes(res["evidence_bundle_key"])
            ver = verify_evidence_bundle(bundle_bytes)
            assert ver["valid"] is True, f"Evidence bundle invalid: {ver}"
            stored_keys = store.list_keys(res["artifact_prefix"])
            checks.append(
                {
                    "run_id": res["run_id"],
                    "worker_id": res["worker_id"],
                    "status": run_row["status"],
                    "evidence_bundle_uri": res["evidence_bundle_uri"],
                    "evidence_valid": ver["valid"],
                    "bundle_sha256": ver["bundle_sha256"],
                    "file_count_in_bundle": ver["file_count"],
                    "stored_objects": len(stored_keys),
                }
            )
    finally:
        engine.dispose()

    assert res_a["run_id"] != res_b["run_id"]
    assert res_a["artifact_prefix"] != res_b["artifact_prefix"]

    summary = {
        "ok": True,
        "sweep_id": sweep_id,
        "concurrent_jobs_verified": len(checks),
        "jobs": checks,
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
