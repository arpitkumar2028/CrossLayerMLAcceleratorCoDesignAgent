"""Run standalone Stage-1 cross-layer proxy funnel (`sim` + `synth` + `analytical` + `quant`)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from benchmarks.quant_proxy import evaluate_quantization
from memory.db import DEFAULT_DB_PATH, get_run, record_guardrail_event, record_run
from tools.analytical_model import estimate_cross_layer
from tools.eda_runner import run_stage

ARCH_NAMES = {0: "serial", 1: "parallel_tree", 2: "pipelined"}


def make_hypothesis_id(
    precision: int,
    lanes: int,
    vec_len: int,
    arch: int,
    sram_banks: int = 1,
    sparsity_mode: str = "dense",
) -> str:
    base = f"p{precision}_l{lanes}_v{vec_len}_a{arch}_{ARCH_NAMES[arch]}"
    if sram_banks != 1 or sparsity_mode != "dense":
        sp_tag = "zs" if sparsity_mode == "zero_skip" else "dn"
        return f"{base}_b{sram_banks}_{sp_tag}"
    return base


def run_stage1_config(
    *,
    precision: int = 4,
    lanes: int = 8,
    vec_len: int = 16,
    arch: int = 1,
    sram_banks: int = 1,
    sparsity_mode: str = "dense",
    sparsity_ratio: float = 0.0,
    num_tests: int = 8,
    synth_engine: str = "legacy",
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
    config["quantization"]["precision_bits"] = precision
    config["quantization"]["sparsity_mode"] = sparsity_mode
    config["quantization"]["sparsity_ratio"] = sparsity_ratio
    config["compute_tile"]["num_lanes"] = lanes
    config["compute_tile"]["vec_len"] = vec_len
    config["compute_tile"]["arch_sel"] = arch
    config["compute_tile"]["arch_name"] = ARCH_NAMES[arch]
    config["memory_and_bus"]["sram_banks"] = sram_banks

    hyp_id = make_hypothesis_id(precision, lanes, vec_len, arch, sram_banks, sparsity_mode)
    run_dir = repo_root / "runs" / f"stage1_{hyp_id}"
    run_dir.mkdir(parents=True, exist_ok=True)

    make_vars = [
        f"PYTHON={sys.executable}",
        f"PRECISION={precision}",
        f"LANES={lanes}",
        f"VEC_LEN={vec_len}",
        f"ARCH={arch}",
        f"NUM_TESTS={num_tests}",
        f"RUN_DIR={run_dir}",
    ]

    sim_res = run_stage(
        "sim",
        ["make", "-C", "benchmarks", "sim", *make_vars],
        cwd=repo_root,
        run_dir=run_dir,
        timeout_s=180.0,
        report_path=run_dir / "sim_tb.log",
    )

    synth_target = "synth_modern" if synth_engine == "modern" else "synth"
    synth_res = run_stage(
        "synth",
        ["make", "-C", "benchmarks", synth_target, *make_vars],
        cwd=repo_root,
        run_dir=run_dir,
        timeout_s=300.0,
        report_path=run_dir / "yosys_stat.log",
    )

    quant_metrics = evaluate_quantization(
        precision_bits=precision,
        sparsity_mode=sparsity_mode,
        sparsity_ratio=sparsity_ratio,
        vec_len=vec_len,
        num_lanes=lanes,
    )

    analytical = estimate_cross_layer(
        precision_bits=precision,
        num_lanes=lanes,
        vec_len=vec_len,
        arch_sel=arch,
        sram_banks=sram_banks,
        data_width_bits=int(config.get("memory_and_bus", {}).get("data_width_bits", 32)),
        sparsity_mode=sparsity_mode,
        sparsity_ratio=sparsity_ratio,
        cell_count=synth_res.metrics.get("cell_count"),
        ff_count=synth_res.metrics.get("ff_count"),
        area_um2=synth_res.metrics.get("area_um2"),
        compute_cycles=sim_res.metrics.get("latency_cycles"),
        max_macro_utilization=float(config.get("constraints", {}).get("max_macro_utilization", 0.65)),
        required_min_channel_um=float(config.get("constraints", {}).get("min_macro_channel_um", 20.0)),
    )

    proxy_metrics = {
        **sim_res.metrics,
        **synth_res.metrics,
        **quant_metrics,
        **analytical.metrics,
        "synth_engine": synth_engine,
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
            for key in ("cell_count", "ff_count", "area_um2", "latency_cycles", "est_total_energy_pj", "quant_accuracy"):
                if isinstance(proxy_metrics.get(key), (int, float)) and isinstance(pm.get(key), (int, float)):
                    metric_deltas[key] = round(proxy_metrics[key] - pm[key], 6)

    both_ok = sim_res.ok and synth_res.ok
    floorplan_ok = bool(analytical.floorplan_guardrail.get("passed", True))

    if status_override is not None:
        status = status_override
    elif not both_ok:
        status = "rejected" if not sim_res.ok else "error"
    elif not floorplan_ok:
        status = "blocked"
    elif metric_deltas and isinstance(metric_deltas.get("area_um2"), (int, float)) and metric_deltas["area_um2"] > 0:
        d_lat = metric_deltas.get("latency_cycles")
        d_eng = metric_deltas.get("est_total_energy_pj")
        d_acc = metric_deltas.get("quant_accuracy")
        improved_other = (
            (isinstance(d_lat, (int, float)) and d_lat < 0)
            or (isinstance(d_eng, (int, float)) and d_eng < 0)
            or (isinstance(d_acc, (int, float)) and d_acc > 0)
        )
        status = "accepted" if improved_other else "rejected"
    else:
        status = "accepted"

    final_reason = reason
    if final_reason is None:
        if not sim_res.ok:
            final_reason = sim_res.error or "Simulation failed"
        elif not synth_res.ok:
            final_reason = synth_res.error or "Synthesis failed"
        elif not floorplan_ok:
            rules = ", ".join(v["rule_id"] for v in analytical.floorplan_guardrail.get("violations", []))
            final_reason = f"Macro floorplan guardrail blocked: {rules}"
        elif metric_deltas is not None and "area_um2" in metric_deltas:
            lat_part = f", latency {metric_deltas['latency_cycles']:+g} cyc" if "latency_cycles" in metric_deltas else ""
            eng_part = f", est_E {metric_deltas['est_total_energy_pj']:+.1f} pJ" if "est_total_energy_pj" in metric_deltas else ""
            final_reason = f"Stage-1 delta vs run {parent_run_id}: area {metric_deltas['area_um2']:+.2f} um2{lat_part}{eng_part}"
        else:
            final_reason = f"Stage-1 cross-layer baseline recorded ({hyp_id})"

    run_id = record_run(
        parent_run_id=parent_run_id,
        hypothesis_id=hyp_id,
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
    for v in analytical.floorplan_guardrail.get("violations", []):
        record_guardrail_event(
            run_id=run_id,
            rule_id=v["rule_id"],
            severity=v["severity"],
            file_path=v.get("file_path"),
            message=v["message"],
            evidence=v.get("evidence"),
            db_path=db_path,
        )

    return {
        "run_id": run_id,
        "hypothesis_id": hyp_id,
        "status": status,
        "proxy_metrics": proxy_metrics,
        "metric_deltas": metric_deltas,
        "wall_time_s": total_wall,
        "reason": final_reason,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run standalone Stage-1 cross-layer proxy funnel and log to runs.db.")
    parser.add_argument("--precision", type=int, choices=(1, 4, 8), default=4)
    parser.add_argument("--lanes", type=int, default=8)
    parser.add_argument("--vec-len", type=int, default=16)
    parser.add_argument("--arch", type=int, choices=(0, 1, 2), default=1, help="0=serial, 1=parallel_tree, 2=pipelined")
    parser.add_argument("--sram-banks", type=int, default=1)
    parser.add_argument("--sparsity-mode", choices=("dense", "zero_skip"), default="dense")
    parser.add_argument("--sparsity-ratio", type=float, default=0.0)
    parser.add_argument("--num-tests", type=int, default=8)
    parser.add_argument("--synth-engine", choices=("legacy", "modern"), default="legacy")
    parser.add_argument("--parent-run-id", type=int, default=None)
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH))
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parents[1]
    result = run_stage1_config(
        precision=args.precision,
        lanes=args.lanes,
        vec_len=args.vec_len,
        arch=args.arch,
        sram_banks=args.sram_banks,
        sparsity_mode=args.sparsity_mode,
        sparsity_ratio=args.sparsity_ratio,
        num_tests=args.num_tests,
        synth_engine=args.synth_engine,
        repo_root=repo_root,
        db_path=Path(args.db),
        parent_run_id=args.parent_run_id,
    )
    print(json.dumps(result, indent=2))
    return 0 if result["status"] == "accepted" else 1


if __name__ == "__main__":
    raise SystemExit(main())
