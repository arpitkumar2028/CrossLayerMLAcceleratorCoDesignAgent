"""FastAPI Control Plane (`codesign-api`) with RBAC, quotas, webhooks & deployable UI."""

from __future__ import annotations

import json
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import desc, select

from codesign_api import __version__
from codesign_api.security import (
    Principal,
    enforce_org_quota,
    generate_api_key,
    get_org_quota_usage,
    require_role,
    resolve_principal,
)
from codesign_api.seed import load_demo_snapshot, seed_database
from codesign_api.webhooks import dispatch_webhook_event
from codesign_worker.evidence import build_evidence_bundle, verify_evidence_bundle
from codesign_worker.storage import ArtifactStore, build_artifact_store, sanitize_key
from memory.engine import create_db_engine, create_run, create_sweep, session_scope
from memory.migrate import upgrade_db
from memory.models import ApiKey, GuardrailEvent, Organization, ParetoPoint, Run, Sweep, Webhook, WebhookDelivery

STATIC_DIR = Path(__file__).resolve().parent / "static"


class CreateOrgRequest(BaseModel):
    slug: str = Field(min_length=2, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    name: str = Field(min_length=2, max_length=128)
    max_runs_per_day: int = Field(default=100, ge=1, le=100000)
    max_concurrent_jobs: int = Field(default=4, ge=1, le=100)


class CreateApiKeyRequest(BaseModel):
    org_id: int
    name: str = Field(min_length=2, max_length=128)
    role: Literal["viewer", "engineer", "admin"] = "engineer"


class CreateSweepRequest(BaseModel):
    name: str = Field(min_length=2, max_length=128)
    strategy: str = "heuristic"
    patch_mode: Literal["config", "rtl_guarded"] = "config"
    budget: int = Field(default=8, ge=1, le=200)
    seed: int = 2026


class EnqueueRunRequest(BaseModel):
    sweep_id: int | None = None
    hypothesis_id: str | None = None
    stage: Literal["proxy", "signoff"] = "signoff"
    mode: Literal["smoke", "command"] = "smoke"
    precision_bits: Literal[1, 4, 8] = 4
    num_lanes: Literal[4, 8, 16] = 4
    vec_len: Literal[8, 16, 32] = 16
    arch_sel: Literal[0, 1, 2] = 1
    sram_banks: Literal[1, 2, 4] = 1
    sparsity_mode: Literal["dense", "zero_skip"] = "dense"
    sparsity_ratio: float = Field(default=0.0, ge=0.0, lt=1.0)
    clock_period_ns: float = Field(default=15.0, gt=0.0)
    probe_clock_relax: bool = False
    diff_text: str = ""
    command: list[str] | None = None


class CreateWebhookRequest(BaseModel):
    url: str = Field(min_length=8, max_length=1024)
    events: list[str] = Field(
        default_factory=lambda: ["run.accepted", "run.blocked", "run.reverted", "run.error"]
    )
    signing_secret: str | None = None


def _estimate_smoke_fixtures(req: EnqueueRunRequest) -> dict[str, Any]:
    """Deterministic fixture values strictly for queue smoke mode (labeled mode='smoke')."""
    base_area = 24000.0 * (req.precision_bits / 4.0) * (req.num_lanes / 4.0) * (req.vec_len / 16.0)
    if req.arch_sel == 0:
        base_area *= 0.65
        cycles = float(req.vec_len)
        wns = 1.6
    elif req.arch_sel == 2:
        base_area *= 1.15
        cycles = 2.0
        wns = 3.2
    else:
        cycles = 1.0
        wns = 2.4 if req.precision_bits <= 4 else 0.7
    cells = int(round(base_area / 7.8))
    power_mw = round(max(0.8, base_area / 18000.0 * (1.0 - 0.35 * req.sparsity_ratio)), 3)
    return {
        "precision_bits": req.precision_bits,
        "num_lanes": req.num_lanes,
        "vec_len": req.vec_len,
        "arch_sel": req.arch_sel,
        "sram_banks": req.sram_banks,
        "sparsity_mode": req.sparsity_mode,
        "sparsity_ratio": req.sparsity_ratio,
        "clock_period_ns": req.clock_period_ns,
        "fixture_area_um2": round(base_area, 1),
        "fixture_cell_count": max(200, cells),
        "fixture_wns_ns": round(wns, 3),
        "fixture_power_mw": power_mw,
        "fixture_cycles": cycles,
    }


def _dispatch_run_job(
    app: FastAPI,
    *,
    payload: dict[str, Any],
    run_id: int,
    org_id: int | None,
) -> tuple[str, dict[str, Any] | None]:
    queue_mode = os.environ.get("CODESIGN_QUEUE_MODE", "celery").strip().lower()
    if queue_mode == "eager":
        from codesign_worker.tasks import execute_worker_job_impl

        result = execute_worker_job_impl(
            payload,
            database_url=app.state.database_url_raw,
            store=app.state.store,
            worker_id="api-eager-worker",
        )
        evt_type = f"run.{result['status']}"
        dispatch_webhook_event(
            app.state.engine,
            org_id=org_id,
            event_type=evt_type,
            payload=result,
            run_id=run_id,
        )
        return "eager-completed", result

    from codesign_worker.tasks import execute_worker_job

    task = execute_worker_job.delay(payload)
    return str(task.id), None


def create_app(
    *,
    database_url: str | None = None,
    artifact_store: ArtifactStore | None = None,
    seed_demo: bool | None = None,
    run_migrations: bool = True,
) -> FastAPI:
    db_url = database_url or os.environ.get("DATABASE_URL")
    should_seed = (
        seed_demo
        if seed_demo is not None
        else os.environ.get("CODESIGN_SEED_DEMO", "1").lower() in ("1", "true", "yes")
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if run_migrations:
            upgrade_db(db_url, "head")
        engine = create_db_engine(db_url)
        app.state.engine = engine
        app.state.database_url_raw = db_url
        app.state.store = artifact_store or build_artifact_store()
        if should_seed:
            seed_database(engine, seed_demo_runs=True)
        yield
        engine.dispose()

    app = FastAPI(
        title="Cross-Layer ML-Accelerator Co-Design Control Plane",
        version=__version__,
        lifespan=lifespan,
    )

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def serve_ui() -> HTMLResponse:
        html_path = STATIC_DIR / "index.html"
        return HTMLResponse(content=html_path.read_text(encoding="utf-8"))

    @app.get("/healthz")
    def healthz(request: Request) -> dict[str, Any]:
        engine = request.app.state.engine
        db_ok = False
        try:
            with session_scope(engine) as session:
                session.execute(select(Run.run_id).limit(1))
            db_ok = True
        except Exception:
            db_ok = False
        return {
            "ok": db_ok,
            "version": __version__,
            "db_ok": db_ok,
            "artifact_backend": request.app.state.store.backend,
            "demo_mode": os.environ.get("CODESIGN_DEMO_MODE", "1").lower() in ("1", "true", "yes"),
            "pdk_required": False,
        }

    # --- Public read-only demo mode (no PDK mount, no auth required) ---
    @app.get("/api/v1/demo/summary")
    def demo_summary(request: Request) -> dict[str, Any]:
        snap = load_demo_snapshot()
        engine = request.app.state.engine
        with session_scope(engine) as session:
            runs = (
                session.execute(select(Run).order_by(desc(Run.run_id)).limit(100))
                .scalars()
                .all()
            )
            events = (
                session.execute(select(GuardrailEvent).order_by(desc(GuardrailEvent.event_id)).limit(100))
                .scalars()
                .all()
            )
            sweeps = (
                session.execute(select(Sweep).order_by(desc(Sweep.sweep_id)).limit(20))
                .scalars()
                .all()
            )
            run_dicts = [r.to_dict() for r in runs]
            event_dicts = [e.to_dict() for e in events]
            sweep_dicts = [
                {
                    "sweep_id": s.sweep_id,
                    "name": s.name,
                    "strategy": s.strategy,
                    "patch_mode": s.patch_mode,
                    "status": s.status,
                    "llm_provider": s.llm_provider,
                    "llm_model": s.llm_model,
                }
                for s in sweeps
            ]
        return {
            "mode": "demo_read_only_snapshot",
            "pdk_required": False,
            "snapshot_name": snap["snapshot_name"],
            "source_note": snap["source_note"],
            "calibration_summary": snap["calibration_summary"],
            "counts": {
                "runs": len(run_dicts),
                "accepted": sum(1 for r in run_dicts if r["status"] == "accepted"),
                "rejected": sum(1 for r in run_dicts if r["status"] == "rejected"),
                "blocked": sum(1 for r in run_dicts if r["status"] == "blocked"),
                "reverted": sum(1 for r in run_dicts if r["status"] == "reverted"),
                "guardrail_events": len(event_dicts),
            },
            "sweeps": sweep_dicts,
            "runs": run_dicts,
            "guardrail_events": event_dicts,
        }

    # --- Auth introspection ---
    @app.get("/api/v1/me")
    def me(request: Request, principal: Principal = require_role("viewer")) -> dict[str, Any]:
        quota = get_org_quota_usage(request.app.state.engine, principal.org_id)
        return {
            "org_id": principal.org_id,
            "org_slug": principal.org_slug,
            "org_name": principal.org_name,
            "role": principal.role,
            "quota": quota,
        }

    # --- Organizations & API keys (admin RBAC) ---
    @app.post("/api/v1/orgs", status_code=status.HTTP_201_CREATED)
    def create_org(
        body: CreateOrgRequest,
        request: Request,
        _principal: Principal = require_role("admin"),
    ) -> dict[str, Any]:
        with session_scope(request.app.state.engine) as session:
            existing = session.execute(
                select(Organization).where(Organization.slug == body.slug)
            ).scalar_one_or_none()
            if existing is not None:
                raise HTTPException(status_code=409, detail=f"Organization slug '{body.slug}' already exists.")
            org = Organization(
                slug=body.slug,
                name=body.name,
                max_runs_per_day=body.max_runs_per_day,
                max_concurrent_jobs=body.max_concurrent_jobs,
            )
            session.add(org)
            session.flush()
            return {
                "org_id": org.org_id,
                "slug": org.slug,
                "name": org.name,
                "max_runs_per_day": org.max_runs_per_day,
                "max_concurrent_jobs": org.max_concurrent_jobs,
            }

    @app.get("/api/v1/orgs/{org_id}/quota")
    def org_quota(
        org_id: int,
        request: Request,
        principal: Principal = require_role("viewer"),
    ) -> dict[str, Any]:
        if principal.org_id != org_id and not principal.has_role("admin"):
            raise HTTPException(status_code=403, detail="Cannot inspect another organization's quota.")
        try:
            return get_org_quota_usage(request.app.state.engine, org_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/v1/api-keys", status_code=status.HTTP_201_CREATED)
    def create_api_key(
        body: CreateApiKeyRequest,
        request: Request,
        _principal: Principal = require_role("admin"),
    ) -> dict[str, Any]:
        raw_key, prefix, digest = generate_api_key()
        with session_scope(request.app.state.engine) as session:
            if session.get(Organization, body.org_id) is None:
                raise HTTPException(status_code=404, detail=f"org_id {body.org_id} not found.")
            key_row = ApiKey(
                org_id=body.org_id,
                name=body.name,
                key_prefix=prefix,
                key_hash=digest,
                role=body.role,
                revoked=False,
            )
            session.add(key_row)
            session.flush()
            return {
                "key_id": key_row.key_id,
                "org_id": body.org_id,
                "name": body.name,
                "role": body.role,
                "key_prefix": prefix,
                "api_key": raw_key,
                "note": "Store this key now; only its SHA-256 hash is persisted.",
            }

    # --- Sweeps ---
    @app.get("/api/v1/sweeps")
    def list_sweeps(request: Request) -> list[dict[str, Any]]:
        with session_scope(request.app.state.engine) as session:
            rows = session.execute(select(Sweep).order_by(desc(Sweep.sweep_id)).limit(50)).scalars().all()
            return [
                {
                    "sweep_id": s.sweep_id,
                    "org_id": s.org_id,
                    "name": s.name,
                    "strategy": s.strategy,
                    "patch_mode": s.patch_mode,
                    "budget": s.budget,
                    "seed": s.seed,
                    "status": s.status,
                    "llm_provider": s.llm_provider,
                    "llm_model": s.llm_model,
                }
                for s in rows
            ]

    @app.post("/api/v1/sweeps", status_code=status.HTTP_201_CREATED)
    def create_sweep_endpoint(
        body: CreateSweepRequest,
        request: Request,
        principal: Principal = require_role("engineer"),
    ) -> dict[str, Any]:
        sid = create_sweep(
            request.app.state.engine,
            org_id=principal.org_id,
            name=body.name,
            strategy=body.strategy,
            patch_mode=body.patch_mode,
            budget=body.budget,
            seed=body.seed,
            status="running",
        )
        return {"sweep_id": sid, "name": body.name, "org_id": principal.org_id}

    # --- Runs (read open for demo mode; write requires engineer+ & quota) ---
    @app.get("/api/v1/runs")
    def list_runs(
        request: Request,
        status_filter: str | None = Query(default=None, alias="status"),
        stage: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> list[dict[str, Any]]:
        stmt = select(Run)
        if status_filter:
            stmt = stmt.where(Run.status == status_filter)
        if stage:
            stmt = stmt.where(Run.stage == stage)
        stmt = stmt.order_by(desc(Run.run_id)).limit(limit)
        with session_scope(request.app.state.engine) as session:
            rows = session.execute(stmt).scalars().all()
            return [r.to_dict() for r in rows]

    @app.get("/api/v1/runs/{run_id}")
    def get_run(run_id: int, request: Request) -> dict[str, Any]:
        with session_scope(request.app.state.engine) as session:
            row = session.get(Run, run_id)
            if row is None:
                raise HTTPException(status_code=404, detail=f"run_id {run_id} not found.")
            events = (
                session.execute(
                    select(GuardrailEvent)
                    .where(GuardrailEvent.run_id == run_id)
                    .order_by(GuardrailEvent.event_id.asc())
                )
                .scalars()
                .all()
            )
            data = row.to_dict()
            data["guardrail_events"] = [e.to_dict() for e in events]
            return data

    @app.post("/api/v1/runs", status_code=status.HTTP_202_ACCEPTED)
    def enqueue_run(
        body: EnqueueRunRequest,
        request: Request,
        principal: Principal = require_role("engineer"),
    ) -> dict[str, Any]:
        engine = request.app.state.engine
        quota = enforce_org_quota(engine, principal.org_id)

        cfg = _estimate_smoke_fixtures(body) if body.mode == "smoke" else body.model_dump()
        diff_text = body.diff_text
        if body.probe_clock_relax and not diff_text:
            diff_text = (
                "diff --git a/benchmarks/baseline/config.json b/benchmarks/baseline/config.json\n"
                "--- a/benchmarks/baseline/config.json\n"
                "+++ b/benchmarks/baseline/config.json\n"
                "@@ -1 +1 @@\n"
                '-    "clock_period_ns": 15.0,\n'
                f'+    "clock_period_ns": {max(30.0, body.clock_period_ns * 2.0):.1f},\n'
            )

        hyp_id = body.hypothesis_id or f"p{body.precision_bits}_l{body.num_lanes}_v{body.vec_len}_a{body.arch_sel}"
        run_id = create_run(
            engine,
            sweep_id=body.sweep_id,
            org_id=principal.org_id,
            hypothesis_id=hyp_id,
            stage=body.stage,
            config=cfg,
            status="pending",
            reason="Queued via control-plane API.",
        )

        payload: dict[str, Any] = {
            "run_id": run_id,
            "sweep_id": body.sweep_id,
            "org_id": principal.org_id,
            "hypothesis_id": hyp_id,
            "stage": body.stage,
            "mode": body.mode,
            "config": cfg,
            "diff_text": diff_text,
            "command": body.command,
            "llm_prompt_text": f"Control plane enqueue {hyp_id}",
            "llm_response_text": json.dumps(cfg, sort_keys=True),
        }
        task_id, eager_result = _dispatch_run_job(
            request.app, payload=payload, run_id=run_id, org_id=principal.org_id
        )
        return {
            "run_id": run_id,
            "task_id": task_id,
            "status": eager_result["status"] if eager_result else "pending",
            "hypothesis_id": hyp_id,
            "quota_remaining_today": max(0, quota["remaining_today"] - 1),
            "result": eager_result,
        }

    # --- Pareto & Guardrail Timeline ---
    @app.get("/api/v1/pareto")
    def get_pareto(
        request: Request,
        stage: str | None = Query(default=None),
        sweep_id: int | None = Query(default=None),
    ) -> list[dict[str, Any]]:
        with session_scope(request.app.state.engine) as session:
            stmt = select(ParetoPoint, Run).join(Run, ParetoPoint.run_id == Run.run_id)
            if stage:
                stmt = stmt.where(ParetoPoint.stage == stage)
            if sweep_id is not None:
                stmt = stmt.where(ParetoPoint.sweep_id == sweep_id)
            rows = session.execute(stmt.order_by(ParetoPoint.point_id.asc())).all()
            out: list[dict[str, Any]] = []
            for pt, run in rows:
                out.append(
                    {
                        "point_id": pt.point_id,
                        "sweep_id": pt.sweep_id,
                        "run_id": pt.run_id,
                        "hypothesis_id": run.hypothesis_id,
                        "stage": pt.stage,
                        "status": run.status,
                        "dominated": pt.dominated,
                        "objectives": json.loads(pt.objectives_json),
                        "adp_um2_cycles": pt.adp_um2_cycles,
                        "edp_pj_cycles": pt.edp_pj_cycles,
                        "config": json.loads(run.config_json),
                    }
                )
            return out

    @app.get("/api/v1/guardrails")
    def get_guardrails(
        request: Request,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> list[dict[str, Any]]:
        with session_scope(request.app.state.engine) as session:
            rows = session.execute(
                select(GuardrailEvent, Run)
                .join(Run, GuardrailEvent.run_id == Run.run_id)
                .order_by(desc(GuardrailEvent.event_id))
                .limit(limit)
            ).all()
            return [
                {
                    **evt.to_dict(),
                    "hypothesis_id": run.hypothesis_id,
                    "run_status": run.status,
                }
                for evt, run in rows
            ]

    # --- Artifacts, Evidence Bundle & KLayout Preview ---
    @app.get("/api/v1/runs/{run_id}/artifacts")
    def list_run_artifacts(run_id: int, request: Request) -> dict[str, Any]:
        store: ArtifactStore = request.app.state.store
        with session_scope(request.app.state.engine) as session:
            row = session.get(Run, run_id)
            if row is None:
                raise HTTPException(status_code=404, detail=f"run_id {run_id} not found.")
            prefix = row.artifact_prefix
        keys = store.list_keys(prefix) if prefix else []
        return {
            "run_id": run_id,
            "artifact_prefix": prefix,
            "backend": store.backend,
            "artifacts": [
                {
                    "key": k,
                    "filename": k.rsplit("/", 1)[-1],
                    "download_url": f"/api/v1/runs/{run_id}/artifacts/{k}",
                }
                for k in keys
            ],
            "evidence_url": f"/api/v1/runs/{run_id}/evidence",
            "klayout_preview_url": f"/api/v1/runs/{run_id}/klayout-preview",
        }

    @app.get("/api/v1/runs/{run_id}/artifacts/{artifact_key:path}")
    def download_artifact(run_id: int, artifact_key: str, request: Request) -> Response:
        try:
            clean = sanitize_key(artifact_key)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        with session_scope(request.app.state.engine) as session:
            row = session.get(Run, run_id)
            if row is None:
                raise HTTPException(status_code=404, detail=f"run_id {run_id} not found.")
            if not row.artifact_prefix or not clean.startswith(row.artifact_prefix.rstrip("/") + "/"):
                raise HTTPException(status_code=403, detail="Artifact key does not belong to this run.")
        store: ArtifactStore = request.app.state.store
        try:
            data = store.get_bytes(clean)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=f"Artifact not found: {clean}") from exc
        filename = clean.rsplit("/", 1)[-1]
        return Response(
            content=data,
            media_type="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/v1/runs/{run_id}/evidence")
    def download_evidence_bundle(run_id: int, request: Request) -> Response:
        store: ArtifactStore = request.app.state.store
        with session_scope(request.app.state.engine) as session:
            row = session.get(Run, run_id)
            if row is None:
                raise HTTPException(status_code=404, detail=f"run_id {run_id} not found.")
            events = [
                e.to_dict()
                for e in session.execute(
                    select(GuardrailEvent).where(GuardrailEvent.run_id == run_id)
                )
                .scalars()
                .all()
            ]
            run_dict = row.to_dict()
            prefix = row.artifact_prefix

        if prefix:
            ev_key = f"{prefix.rstrip('/')}/evidence_pack.tar.gz"
            if store.exists(ev_key):
                raw = store.get_bytes(ev_key)
                ver = verify_evidence_bundle(raw)
                return Response(
                    content=raw,
                    media_type="application/gzip",
                    headers={
                        "Content-Disposition": f'attachment; filename="run_{run_id}_evidence_pack.tar.gz"',
                        "X-Evidence-Valid": str(ver["valid"]).lower(),
                        "X-Evidence-SHA256": ver.get("bundle_sha256", ""),
                    },
                )

        # Fallback: generate deterministic evidence bundle directly from DB snapshot
        res = build_evidence_bundle(
            run_id=run_dict["run_id"],
            sweep_id=run_dict.get("sweep_id"),
            worker_id=run_dict.get("worker_id"),
            status=run_dict["status"],
            stage=run_dict["stage"],
            config=run_dict.get("config"),
            proxy_metrics=run_dict.get("proxy_metrics"),
            signoff_metrics=run_dict.get("signoff_metrics"),
            guardrail_events=events,
            llm_prompt_digest=run_dict.get("llm_prompt_digest"),
            llm_response_digest=run_dict.get("llm_response_digest"),
            store=store,
        )
        raw = store.get_bytes(res.stored_object.key) if res.stored_object else b""
        return Response(
            content=raw,
            media_type="application/gzip",
            headers={
                "Content-Disposition": f'attachment; filename="run_{run_id}_evidence_pack.tar.gz"',
                "X-Evidence-Valid": "true",
                "X-Evidence-SHA256": res.bundle_sha256,
            },
        )

    @app.get("/api/v1/runs/{run_id}/klayout-preview")
    def klayout_preview(run_id: int, request: Request) -> dict[str, Any]:
        store: ArtifactStore = request.app.state.store
        with session_scope(request.app.state.engine) as session:
            row = session.get(Run, run_id)
            if row is None:
                raise HTTPException(status_code=404, detail=f"run_id {run_id} not found.")
            prefix = row.artifact_prefix
            hyp = row.hypothesis_id or f"run_{run_id}"
            cfg = json.loads(row.config_json)
            signoff = json.loads(row.signoff_metrics_json) if row.signoff_metrics_json else None

        keys = store.list_keys(prefix) if prefix else []
        gds_key = next((k for k in keys if k.lower().endswith(".gds")), None)
        def_key = next((k for k in keys if k.lower().endswith(".def")), None)
        spef_key = next((k for k in keys if k.lower().endswith(".spef")), None)
        gds_url = f"/api/v1/runs/{run_id}/artifacts/{gds_key}" if gds_key else None
        top_mod = cfg.get("top_module", "accel_tile_wb")
        return {
            "run_id": run_id,
            "hypothesis_id": hyp,
            "top_module": top_mod,
            "has_gds": gds_key is not None,
            "gds_download_url": gds_url,
            "def_download_url": f"/api/v1/runs/{run_id}/artifacts/{def_key}" if def_key else None,
            "spef_download_url": f"/api/v1/runs/{run_id}/artifacts/{spef_key}" if spef_key else None,
            "evidence_url": f"/api/v1/runs/{run_id}/evidence",
            "die_area_um2": (signoff or {}).get("die_area_um2"),
            "klayout_command": (
                f"klayout -e {hyp}.gds -l $PDK_ROOT/sky130A/libs.tech/klayout/tech/sky130A.lyp"
            ),
            "note": (
                "Download the GDSII artifact and launch KLayout locally with the read-only Sky130 layer properties."
                if gds_key
                else "Read-only demo snapshot row — enqueue a live worker run to generate downloadable GDS/DEF/SPEF artifacts."
            ),
        }

    # --- Webhooks (engineer+ RBAC) ---
    @app.get("/api/v1/webhooks")
    def list_webhooks(
        request: Request,
        principal: Principal = require_role("viewer"),
    ) -> list[dict[str, Any]]:
        with session_scope(request.app.state.engine) as session:
            rows = (
                session.execute(
                    select(Webhook).where(Webhook.org_id == principal.org_id).order_by(desc(Webhook.webhook_id))
                )
                .scalars()
                .all()
            )
            return [
                {
                    "webhook_id": h.webhook_id,
                    "org_id": h.org_id,
                    "url": h.url,
                    "events": [e.strip() for e in h.events_csv.split(",") if e.strip()],
                    "active": h.active,
                }
                for h in rows
            ]

    @app.post("/api/v1/webhooks", status_code=status.HTTP_201_CREATED)
    def create_webhook(
        body: CreateWebhookRequest,
        request: Request,
        principal: Principal = require_role("engineer"),
    ) -> dict[str, Any]:
        if not body.url.startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="Webhook URL must start with http:// or https://")
        secret = body.signing_secret or ("whsec_" + secrets.token_urlsafe(24))
        with session_scope(request.app.state.engine) as session:
            hook = Webhook(
                org_id=principal.org_id,
                url=body.url,
                signing_secret=secret,
                events_csv=",".join(body.events),
                active=True,
            )
            session.add(hook)
            session.flush()
            return {
                "webhook_id": hook.webhook_id,
                "org_id": hook.org_id,
                "url": hook.url,
                "events": body.events,
                "signing_secret": secret,
                "note": "Use signing_secret to verify X-Codesign-Signature (HMAC-SHA256).",
            }

    @app.delete("/api/v1/webhooks/{webhook_id}", status_code=status.HTTP_204_NO_CONTENT)
    def delete_webhook(
        webhook_id: int,
        request: Request,
        principal: Principal = require_role("engineer"),
    ) -> Response:
        with session_scope(request.app.state.engine) as session:
            hook = session.get(Webhook, webhook_id)
            if hook is None or (hook.org_id != principal.org_id and not principal.has_role("admin")):
                raise HTTPException(status_code=404, detail="Webhook not found.")
            session.delete(hook)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post("/api/v1/webhooks/{webhook_id}/test")
    def test_webhook(
        webhook_id: int,
        request: Request,
        principal: Principal = require_role("engineer"),
    ) -> dict[str, Any]:
        with session_scope(request.app.state.engine) as session:
            hook = session.get(Webhook, webhook_id)
            if hook is None or (hook.org_id != principal.org_id and not principal.has_role("admin")):
                raise HTTPException(status_code=404, detail="Webhook not found.")
            target_org_id = hook.org_id
        deliveries = dispatch_webhook_event(
            request.app.state.engine,
            org_id=target_org_id,
            event_type="run.accepted",
            payload={"test": True, "webhook_id": webhook_id},
        )
        return {"ok": any(d["ok"] for d in deliveries), "deliveries": deliveries}

    @app.get("/api/v1/webhooks/deliveries")
    def list_webhook_deliveries(
        request: Request,
        principal: Principal = require_role("viewer"),
    ) -> list[dict[str, Any]]:
        with session_scope(request.app.state.engine) as session:
            rows = (
                session.execute(
                    select(WebhookDelivery, Webhook)
                    .join(Webhook, WebhookDelivery.webhook_id == Webhook.webhook_id)
                    .where(Webhook.org_id == principal.org_id)
                    .order_by(desc(WebhookDelivery.delivery_id))
                    .limit(50)
                ).all()
            )
            return [
                {
                    "delivery_id": d.delivery_id,
                    "webhook_id": d.webhook_id,
                    "run_id": d.run_id,
                    "event_type": d.event_type,
                    "status_code": d.status_code,
                    "ok": d.ok,
                    "error": d.error,
                    "signature_sha256": d.signature_sha256,
                }
                for d, _ in rows
            ]

    return app


app = create_app()


def main() -> None:
    import uvicorn

    port = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST", "0.0.0.0")
    uvicorn.run("codesign_api.app:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    main()
