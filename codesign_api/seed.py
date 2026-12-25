"""Idempotent demo snapshot seeding & env-configured bootstrap API keys."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, func, select

from codesign_api.security import hash_api_key
from memory.engine import session_scope
from memory.models import ApiKey, GuardrailEvent, Organization, ParetoPoint, Run, Sweep

DEMO_SEED_PATH = Path(__file__).resolve().parent / "demo_seed.json"


def load_demo_snapshot() -> dict[str, Any]:
    return json.loads(DEMO_SEED_PATH.read_text(encoding="utf-8"))


def _ensure_org(
    session: Any,
    *,
    slug: str,
    name: str,
    max_runs_per_day: int = 100,
    max_concurrent_jobs: int = 4,
) -> Organization:
    org = session.execute(select(Organization).where(Organization.slug == slug)).scalar_one_or_none()
    if org is None:
        org = Organization(
            slug=slug,
            name=name,
            max_runs_per_day=max_runs_per_day,
            max_concurrent_jobs=max_concurrent_jobs,
        )
        session.add(org)
        session.flush()
    return org


def _upsert_api_key(session: Any, *, org: Organization, name: str, raw_key: str, role: str) -> None:
    digest = hash_api_key(raw_key)
    existing = session.execute(select(ApiKey).where(ApiKey.key_hash == digest)).scalar_one_or_none()
    if existing is None:
        session.add(
            ApiKey(
                org_id=org.org_id,
                name=name,
                key_prefix=raw_key[:12],
                key_hash=digest,
                role=role,
                revoked=False,
            )
        )


def seed_database(engine: Engine, *, seed_demo_runs: bool = True) -> dict[str, Any]:
    """Idempotently seed demo org, real verified snapshot runs, and optional bootstrap API keys."""
    seeded_runs = 0
    seeded_events = 0
    with session_scope(engine) as session:
        demo_org = _ensure_org(
            session,
            slug="demo",
            name="Demo Snapshot Organization",
            max_runs_per_day=int(os.environ.get("DEMO_MAX_RUNS_PER_DAY", "50")),
            max_concurrent_jobs=int(os.environ.get("DEMO_MAX_CONCURRENT_JOBS", "4")),
        )

        # Optional env-provided bootstrap keys (never hardcoded secrets in source)
        env_keys = (
            ("CODESIGN_BOOTSTRAP_ADMIN_KEY", "bootstrap-admin", "admin"),
            ("CODESIGN_BOOTSTRAP_ENGINEER_KEY", "bootstrap-engineer", "engineer"),
            ("CODESIGN_BOOTSTRAP_VIEWER_KEY", "bootstrap-viewer", "viewer"),
        )
        for env_name, key_name, role in env_keys:
            raw = os.environ.get(env_name, "").strip()
            if raw:
                _upsert_api_key(session, org=demo_org, name=key_name, raw_key=raw, role=role)

        existing_runs = int(session.execute(select(func.count(Run.run_id))).scalar_one())
        if seed_demo_runs and existing_runs == 0:
            snap = load_demo_snapshot()
            sweep_def = snap["sweeps"][0]
            sweep = Sweep(
                org_id=demo_org.org_id,
                name=sweep_def["name"],
                strategy=sweep_def["strategy"],
                patch_mode=sweep_def["patch_mode"],
                budget=sweep_def["budget"],
                seed=sweep_def["seed"],
                llm_provider=sweep_def["llm_provider"],
                llm_model=sweep_def["llm_model"],
                status=sweep_def["status"],
                summary_json=json.dumps(snap.get("calibration_summary", {})),
            )
            session.add(sweep)
            session.flush()

            for item in snap["runs"]:
                run = Run(
                    sweep_id=sweep.sweep_id,
                    org_id=demo_org.org_id,
                    hypothesis_id=item["hypothesis_id"],
                    stage=item["stage"],
                    config_json=json.dumps(item["config"], sort_keys=True),
                    proxy_metrics_json=(
                        json.dumps(item["proxy_metrics"], sort_keys=True)
                        if item.get("proxy_metrics") is not None
                        else None
                    ),
                    signoff_metrics_json=(
                        json.dumps(item["signoff_metrics"], sort_keys=True)
                        if item.get("signoff_metrics") is not None
                        else None
                    ),
                    wall_time_s=item.get("wall_time_s"),
                    git_branch=item.get("git_branch"),
                    status=item["status"],
                    reason=item.get("reason"),
                    worker_id="demo-snapshot",
                )
                session.add(run)
                session.flush()
                seeded_runs += 1

                for evt in item.get("guardrail_events") or []:
                    session.add(
                        GuardrailEvent(
                            run_id=run.run_id,
                            rule_id=evt["rule_id"],
                            severity=evt["severity"],
                            file_path=evt.get("file_path"),
                            message=evt["message"],
                        )
                    )
                    seeded_events += 1

                metrics_src = item.get("signoff_metrics") or item.get("proxy_metrics") or {}
                if isinstance(metrics_src.get("area_um2"), (int, float)):
                    area = float(metrics_src["area_um2"])
                    cycles = float((item.get("proxy_metrics") or {}).get("est_total_cycles") or 1.0)
                    energy = float((item.get("proxy_metrics") or {}).get("est_total_energy_pj") or 0.0)
                    objs: dict[str, float] = {"area_um2": area}
                    for k in ("total_power_mw", "wns_ns", "est_total_energy_pj", "est_total_cycles", "quant_accuracy"):
                        if isinstance(metrics_src.get(k), (int, float)):
                            objs[k] = float(metrics_src[k])
                    session.add(
                        ParetoPoint(
                            sweep_id=sweep.sweep_id,
                            run_id=run.run_id,
                            stage=item["stage"],
                            objectives_json=json.dumps(objs, sort_keys=True),
                            dominated=(item["status"] != "accepted"),
                            adp_um2_cycles=round(area * cycles, 2),
                            edp_pj_cycles=round(energy * cycles, 2) if energy > 0 else None,
                        )
                    )

    return {"seeded_runs": seeded_runs, "seeded_events": seeded_events}
