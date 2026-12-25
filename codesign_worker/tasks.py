"""Isolated concurrent worker tasks executed via Celery (or directly in local tests)."""

from __future__ import annotations

import hashlib
import os
import shutil
import socket
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from codesign_worker.evidence import build_evidence_bundle, compute_text_digest
from codesign_worker.exit_codes import ExitCode
from codesign_worker.guardrails import check_diff
from codesign_worker.parsers import parse_openlane_metrics_json, parse_yosys_stat
from codesign_worker.queue_app import celery_app
from codesign_worker.runner import run_worker_stage
from codesign_worker.storage import ALLOWED_ARTIFACT_SUFFIXES, ArtifactStore, build_artifact_store
from memory.engine import (
    add_guardrail_event,
    create_db_engine,
    create_run,
    record_pareto_point,
    update_run,
)


def _worker_identity(explicit: str | None = None) -> str:
    if explicit:
        return explicit
    return f"{socket.gethostname()}:{os.getpid()}"


def _upload_dir_artifacts(
    store: ArtifactStore,
    log_dir: Path,
    prefix: str,
) -> list[dict[str, Any]]:
    uploaded: list[dict[str, Any]] = []
    if not log_dir.exists():
        return uploaded
    for p in sorted(log_dir.rglob("*")):
        if p.is_symlink() or not p.is_file():
            continue
        name_l = p.name.lower()
        if not any(name_l.endswith(sfx) for sfx in ALLOWED_ARTIFACT_SUFFIXES):
            continue
        rel = p.relative_to(log_dir).as_posix()
        key = f"{prefix.rstrip('/')}/artifacts/{rel}"
        obj = store.put_file(key, p)
        uploaded.append(obj.to_dict())
    return uploaded


def execute_worker_job_impl(
    payload: dict[str, Any],
    *,
    database_url: str | None = None,
    store: ArtifactStore | None = None,
    worker_id: str | None = None,
) -> dict[str, Any]:
    """Execute one isolated co-design worker job with DB tracking, artifacts, and evidence bundle.

    Each invocation uses its own unique temp work directory and object-storage prefix
    (`sweeps/<sweep_id>/runs/<run_id>/...`), eliminating shared mutable branch or file collisions.
    """
    t0 = time.monotonic()
    wid = _worker_identity(worker_id)
    engine = create_db_engine(database_url or payload.get("database_url"))
    artifact_store = store or build_artifact_store(
        payload.get("artifact_backend"),
        local_root=payload.get("artifact_local_root"),
    )

    sweep_id: int | None = payload.get("sweep_id")
    stage: str = str(payload.get("stage", "proxy"))
    config: dict[str, Any] = dict(payload.get("config") or {})
    diff_text: str = str(payload.get("diff_text") or "")
    diff_hash = hashlib.sha256(diff_text.encode("utf-8")).hexdigest() if diff_text else None
    llm_provider = payload.get("llm_provider") or "offline_heuristic"
    llm_model = payload.get("llm_model") or "none"
    prompt_digest = payload.get("llm_prompt_digest") or compute_text_digest(payload.get("llm_prompt_text"))
    response_digest = payload.get("llm_response_digest") or compute_text_digest(payload.get("llm_response_text"))
    mode: str = str(payload.get("mode", "smoke"))

    run_id = payload.get("run_id")
    if run_id is None:
        run_id = create_run(
            engine,
            stage=stage,
            config=config,
            status="running",
            sweep_id=sweep_id,
            org_id=payload.get("org_id"),
            parent_run_id=payload.get("parent_run_id"),
            hypothesis_id=payload.get("hypothesis_id"),
            git_branch=payload.get("git_branch"),
            git_commit=payload.get("git_commit"),
            git_diff_hash=diff_hash,
            worker_id=wid,
            llm_prompt_digest=prompt_digest,
            llm_response_digest=response_digest,
        )
    else:
        run_id = int(run_id)
        update_run(
            engine,
            run_id,
            status="running",
            worker_id=wid,
            git_diff_hash=diff_hash,
            llm_prompt_digest=prompt_digest,
            llm_response_digest=response_digest,
        )

    prefix = (
        f"sweeps/{sweep_id}/runs/{run_id}" if sweep_id is not None else f"runs/{run_id}"
    )
    job_token = uuid.uuid4().hex[:8]
    work_dir = Path(tempfile.mkdtemp(prefix=f"codesign_run_{run_id}_{job_token}_"))
    log_dir = work_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    proxy_metrics: dict[str, Any] | None = None
    signoff_metrics: dict[str, Any] | None = None
    recorded_events: list[dict[str, Any]] = []
    status = "error"
    reason = ""
    exit_code = ExitCode.ERROR

    try:
        # 1. Deterministic pre-EDA guardrail checks
        g_rep = check_diff(diff_text) if diff_text else None
        if g_rep is not None:
            for v in g_rep.violations:
                add_guardrail_event(
                    engine,
                    run_id=run_id,
                    rule_id=v.rule_id,
                    severity=v.severity,
                    file_path=v.file_path,
                    message=v.message,
                    evidence=v.evidence,
                )
                recorded_events.append(
                    {
                        "rule_id": v.rule_id,
                        "severity": v.severity,
                        "file_path": v.file_path,
                        "message": v.message,
                        "evidence": v.evidence,
                    }
                )
        if g_rep is not None and not g_rep.passed:
            status = "blocked"
            reason = "Blocked by deterministic guardrails: " + ", ".join(
                v.rule_id for v in g_rep.violations if v.severity == "block"
            )
            exit_code = ExitCode.GUARDRAIL_BLOCK
        elif mode == "command":
            cmd = list(payload.get("command") or [])
            if not cmd:
                raise ValueError("mode='command' requires non-empty 'command' list.")
            res = run_worker_stage(
                payload.get("eda_stage", "synth"),
                cmd,
                cwd=payload.get("cwd", str(work_dir)),
                run_dir=log_dir,
                timeout_s=float(payload.get("timeout_s", 300.0)),
                report_path=payload.get("report_path"),
                power_report_path=payload.get("power_report_path"),
                drc_report_path=payload.get("drc_report_path"),
                baseline_area_um2=payload.get("baseline_area_um2"),
            )
            exit_code = ExitCode(int(res.exit_code))
            if stage == "signoff":
                signoff_metrics = dict(res.metrics) if res.metrics else None
            else:
                proxy_metrics = dict(res.metrics) if res.metrics else None
            if res.ok:
                status = "accepted"
                reason = "Worker command passed."
            elif exit_code == ExitCode.PPA_REGRESSION:
                status = "reverted"
                reason = res.error or "PPA regression detected."
            else:
                status = "error"
                reason = res.error or f"Stage failed with exit code {int(exit_code)}."
        else:
            # Deterministic bounded smoke mode for concurrency/storage/evidence verification
            area_val = float(config.get("fixture_area_um2", 40441.3))
            cell_val = int(config.get("fixture_cell_count", 5189))
            wns_val = float(config.get("fixture_wns_ns", 1.25))
            pwr_mw = float(config.get("fixture_power_mw", 2.456))
            cycles = float(config.get("fixture_cycles", 16.0))
            yosys_log = (
                f"   Number of cells:                {cell_val}\n"
                f"     sky130_fd_sc_hd__dfxtp_1       64\n"
                f"   Chip area for top module '\\accel_tile_wb': {area_val:.6f}\n"
            )
            (log_dir / "yosys_stat.rpt").write_text(yosys_log, encoding="utf-8")
            proxy_metrics = parse_yosys_stat(yosys_log)
            proxy_metrics["est_total_cycles"] = cycles
            proxy_metrics["est_total_energy_pj"] = round(pwr_mw * cycles * 15.0, 4)

            # Produce representative GDS/DEF/SPEF/STA/DRC logs per isolated job
            (log_dir / "design.gds").write_bytes(
                f"GDS2_SMOKE run_id={run_id} job={job_token}\n".encode("utf-8")
            )
            (log_dir / "design.def").write_text(
                f"VERSION 5.8 ;\nDESIGN accel_tile_wb_run_{run_id} ;\nEND DESIGN\n", encoding="utf-8"
            )
            (log_dir / "design.spef").write_text(
                f"*SPEF \"IEEE 1481-1999\"\n*DESIGN \"accel_tile_wb_run_{run_id}\"\n", encoding="utf-8"
            )
            (log_dir / "sta.rpt").write_text(
                f"wns max {wns_val:.3f}\ntns max 0.000\n", encoding="utf-8"
            )
            (log_dir / "drc.rpt").write_text("[INFO]: COUNT: 0\n", encoding="utf-8")
            if stage == "signoff":
                import json

                ol_json = json.dumps(
                    {
                        "design__instance__count": cell_val,
                        "design__instance__area": area_val,
                        "design__die__area": round(area_val * 2.1, 2),
                        "design__core__area": round(area_val * 1.8, 2),
                        "timing__setup__ws": wns_val,
                        "timing__setup__tns": 0.0,
                        "power__total": pwr_mw / 1000.0,
                        "magic__drc_error__count": 0,
                        "klayout__drc_error__count": 0,
                        "design__lvs_error__count": 0,
                        "route__wirelength": float(config.get("fixture_wirelength_um", 95767.0)),
                    }
                )
                (log_dir / "metrics.json").write_text(ol_json, encoding="utf-8")
                signoff_metrics = parse_openlane_metrics_json(ol_json)

            status = "accepted"
            reason = "Bounded worker smoke job passed."
            exit_code = ExitCode.PASS

        # 2. Upload all job artifacts (.gds, .def, .spef, .rpt, .log) to object storage
        uploaded_artifacts = _upload_dir_artifacts(artifact_store, log_dir, prefix)

        # 3. Build, upload, and record deterministic evidence_pack.tar.gz
        bundle = build_evidence_bundle(
            run_id=run_id,
            sweep_id=sweep_id,
            worker_id=wid,
            status=status,
            stage=stage,
            config=config,
            proxy_metrics=proxy_metrics,
            signoff_metrics=signoff_metrics,
            git_branch=payload.get("git_branch"),
            git_commit=payload.get("git_commit"),
            diff_text=diff_text,
            guardrail_events=recorded_events,
            llm_provider=llm_provider,
            llm_model=llm_model,
            llm_prompt_digest=prompt_digest,
            llm_response_digest=response_digest,
            log_dir=log_dir,
            store=artifact_store,
            storage_key=f"{prefix}/evidence_pack.tar.gz",
        )
        evidence_uri = bundle.stored_object.uri if bundle.stored_object else None
        wall_time_s = round(time.monotonic() - t0, 4)

        update_run(
            engine,
            run_id,
            status=status,
            proxy_metrics=proxy_metrics,
            signoff_metrics=signoff_metrics,
            wall_time_s=wall_time_s,
            reason=reason,
            log_dir=str(log_dir),
            artifact_prefix=prefix,
            evidence_bundle_uri=evidence_uri,
        )

        # 4. Optionally record materialized Pareto point when sweep_id is present
        if sweep_id is not None and status == "accepted":
            metrics_src = signoff_metrics if (stage == "signoff" and signoff_metrics) else proxy_metrics
            if metrics_src and isinstance(metrics_src.get("area_um2"), (int, float)):
                area = float(metrics_src["area_um2"])
                cycles_v = float(
                    (proxy_metrics or {}).get("est_total_cycles")
                    or config.get("fixture_cycles")
                    or 1.0
                )
                energy_v = float(
                    (proxy_metrics or {}).get("est_total_energy_pj")
                    or ((signoff_metrics or {}).get("total_power_mw") or 0.0) * cycles_v * 15.0
                )
                objs: dict[str, float] = {"area_um2": area}
                if "total_power_mw" in metrics_src and metrics_src["total_power_mw"] is not None:
                    objs["total_power_mw"] = float(metrics_src["total_power_mw"])
                if "wns_ns" in metrics_src and metrics_src["wns_ns"] is not None:
                    objs["wns_ns"] = float(metrics_src["wns_ns"])
                record_pareto_point(
                    engine,
                    sweep_id=sweep_id,
                    run_id=run_id,
                    stage=stage,
                    objectives=objs,
                    dominated=False,
                    adp_um2_cycles=round(area * cycles_v, 4),
                    edp_pj_cycles=round(energy_v * cycles_v, 4),
                )

        return {
            "ok": exit_code == ExitCode.PASS,
            "exit_code": int(exit_code),
            "exit_name": exit_code.name,
            "run_id": run_id,
            "sweep_id": sweep_id,
            "worker_id": wid,
            "status": status,
            "reason": reason,
            "wall_time_s": wall_time_s,
            "artifact_prefix": prefix,
            "artifact_count": len(uploaded_artifacts),
            "evidence_bundle_key": bundle.stored_object.key if bundle.stored_object else None,
            "evidence_bundle_uri": evidence_uri,
            "evidence_bundle_sha256": bundle.bundle_sha256,
            "llm_prompt_digest": prompt_digest,
            "llm_response_digest": response_digest,
        }
    except Exception as exc:
        wall_time_s = round(time.monotonic() - t0, 4)
        update_run(engine, run_id, status="error", wall_time_s=wall_time_s, reason=str(exc))
        raise
    finally:
        if not payload.get("keep_workdir", False):
            shutil.rmtree(work_dir, ignore_errors=True)
        engine.dispose()


@celery_app.task(name="codesign_worker.execute_worker_job", bind=True)
def execute_worker_job(self: Any, payload: dict[str, Any]) -> dict[str, Any]:
    """Celery task entrypoint wrapping `execute_worker_job_impl`."""
    worker_id = getattr(getattr(self, "request", None), "hostname", None) or _worker_identity()
    return execute_worker_job_impl(payload, worker_id=worker_id)
