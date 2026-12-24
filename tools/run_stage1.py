"""Run Stage-1 (`sim` + `synth`) via eda_runner and record strict metrics in memory/runs.db."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from memory.db import DEFAULT_DB_PATH, get_run, record_run
from tools.eda_runner import run_stage

IMPL_NAMES = {0: "naive", 1: "addertree", 2: "tlg"}


def run_stage1_impl(
    impl: int,
    *,
    repo_root: Path,
    db_path: Path = DEFAULT_DB_PATH,
    parent_run_id: int | None = None,
    baseline_config_path: Path | None = None,
    status_override: str | None = None,
    reason: str | None = None,
    git_branch: str | None = None,
    git_commit: str | None = None,
    git_diff_hash: str | None = None,
) -> dict:
    cfg_path = baseline_config_path or (repo_root / "benchmarks" / "baseline" / "config.json")
    config = json.loads(cfg_path.read_text(encoding="utf-8"))
    config["compute_tile"]["neuron_impl"] = IMPL_NAMES[impl]
    config["compute_tile"]["impl_sel"] = impl

    run_dir = repo_root / "runs" / f"stage1_impl_{impl}_{IMPL_NAMES[impl]}"
    run_dir.mkdir(parents=True, exist_ok=True)

    sim_res = run_stage(
        "sim",
        ["make", "-C", "benchmarks", "sim", f"IMPL={impl}", f"RUN_DIR={run_dir}"],
        cwd=repo_root,
        run_dir=run_dir,
        timeout_s=180.0,
        report_path=run_dir / "sim_tb.log",
    )

    synth_res = run_stage(
        "synth",
        ["make", "-C", "benchmarks", "synth", f"IMPL={impl}", f"RUN_DIR={run_dir}"],
        cwd=repo_root,
        run_dir=run_dir,
        timeout_s=300.0,
        report_path=run_dir / "yosys_stat.log",
    )

    proxy_metrics = {
        **sim_res.metrics,
        **synth_res.metrics,
        "sim_wall_time_s": sim_res.wall_time_s,
        "synth_wall_time_s": synth_res.wall_time_s,
    }
    total_wall = round(sim_res.wall_time_s + synth_res.wall_time_s, 4)

    metric_deltas = None
    if parent_run_id is not None:
        parent = get_run(parent_run_id, db_path=db_path)
        if parent and parent.get("proxy_metrics"):
            pm = parent["proxy_metrics"]
            metric_deltas = {}
            for key in ("cell_count", "ff_count", "area_um2"):
                if isinstance(proxy_metrics.get(key), (int, float)) and isinstance(pm.get(key), (int, float)):
                    metric_deltas[key] = round(proxy_metrics[key] - pm[key], 6)

    both_ok = sim_res.ok and synth_res.ok
    if status_override is not None:
        status = status_override
    elif not both_ok:
        status = "rejected" if not sim_res.ok else "error"
    elif metric_deltas and isinstance(metric_deltas.get("area_um2"), (int, float)) and metric_deltas["area_um2"] > 0:
        status = "rejected"
    else:
        status = "accepted"

    final_reason = reason
    if final_reason is None:
        if not sim_res.ok:
            final_reason = sim_res.error or "Simulation failed"
        elif not synth_res.ok:
            final_reason = synth_res.error or "Synthesis failed"
        elif metric_deltas is not None and "area_um2" in metric_deltas:
            final_reason = f"Stage-1 area delta vs run {parent_run_id}: {metric_deltas['area_um2']:+.2f} um2"
        else:
            final_reason = f"Stage-1 baseline recorded (IMPL={impl}, {IMPL_NAMES[impl]})"

    run_id = record_run(
        parent_run_id=parent_run_id,
        hypothesis_id=f"stage1_impl_{impl}_{IMPL_NAMES[impl]}",
        stage="proxy",
        config=config,
        proxy_metrics=proxy_metrics,
        metric_deltas=metric_deltas,
        wall_time_s=total_wall,
        git_branch=git_branch,
        git_commit=git_commit,
        git_diff_hash=git_diff_hash,
        status=status,
        reason=final_reason,
        log_dir=str(run_dir),
        db_path=db_path,
    )
    return {
        "run_id": run_id,
        "impl": impl,
        "neuron_impl": IMPL_NAMES[impl],
        "status": status,
        "proxy_metrics": proxy_metrics,
        "metric_deltas": metric_deltas,
        "wall_time_s": total_wall,
        "reason": final_reason,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Stage-1 sim+synth on baseline bnn_tile_wb and log to runs.db.")
    parser.add_argument("--impl", type=int, choices=(0, 1, 2), required=True, help="0=naive, 1=addertree, 2=tlg")
    parser.add_argument("--parent-run-id", type=int, default=None)
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH))
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parents[1]
    result = run_stage1_impl(
        args.impl,
        repo_root=repo_root,
        db_path=Path(args.db),
        parent_run_id=args.parent_run_id,
    )
    print(json.dumps(result, indent=2))
    return 0 if result["status"] == "accepted" else 1


if __name__ == "__main__":
    raise SystemExit(main())
