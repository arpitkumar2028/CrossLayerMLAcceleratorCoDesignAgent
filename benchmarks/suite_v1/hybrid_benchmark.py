"""v1.1 Multi-Provider Hybrid Agentic Search Benchmark.

Compares on the exact same compute budget and canonical `memory/schema.sql`:
  1. `random`        — uniform random search baseline
  2. `heuristic`     — deterministic cross-layer heuristic baseline
  3. `single_layer`  — tile-only single-layer sweep
  4. `live_llm`      — live LLM (`openai_compat` / `gemini` / `ollama`) with guardrails
  5. `hybrid`        — live LLM guided by Pareto frontier + deterministic fallback
  6. `llm_unguarded` — controlled safety ablation measuring Guardrail Catch Rate

Every evaluated candidate uses the real UCI Handwritten Digits quantization proxy
(`benchmarks/quant_proxy.py`), real analytical Sky130 model (`tools/analytical_model.py`),
and real deterministic guardrail checks (`policies/guardrails.py`), writing verbatim
rows to SQLite `runs.db` per method.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import time
from pathlib import Path
from typing import Any

from agents.llm_client import LLMClient, PlannerProposal
from agents.rtl_recipes import recommend_closure_recipes
from benchmarks.quant_proxy import evaluate_quantization
from benchmarks.suite_v1.run_suite import HV_BOUNDS, compute_hypervolume_4d
from memory.db import init_db, record_guardrail_event, record_run
from policies.guardrails import check_diff
from tools.analytical_model import estimate_cross_layer

BASELINE_CFG: dict[str, Any] = {
    "quantization": {"precision_bits": 4, "accumulator_bits": 24, "sparsity_mode": "dense", "sparsity_ratio": 0.0},
    "compute_tile": {"num_lanes": 8, "vec_len": 16, "arch_sel": 1},
    "memory_and_bus": {"interconnect": "wishbone_b4", "data_width_bits": 32, "sram_banks": 1},
    "constraints": {"clock_name": "clk", "clock_period_ns": 15.0, "sdc_immutable": True},
}


def _load_dotenv_if_needed(repo_root: Path) -> None:
    env_file = repo_root / ".env"
    if not env_file.is_file():
        return
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if k and k not in os.environ:
            os.environ[k] = v


def _merge_delta(base: dict[str, Any], delta: dict[str, Any]) -> dict[str, Any]:
    cfg = json.loads(json.dumps(base))
    if "precision_bits" in delta and delta["precision_bits"] in (1, 4, 8):
        cfg["quantization"]["precision_bits"] = int(delta["precision_bits"])
    if "sparsity_mode" in delta and delta["sparsity_mode"] in ("dense", "zero_skip"):
        cfg["quantization"]["sparsity_mode"] = str(delta["sparsity_mode"])
    if "sparsity_ratio" in delta and isinstance(delta["sparsity_ratio"], (int, float)):
        cfg["quantization"]["sparsity_ratio"] = max(0.0, min(0.8, float(delta["sparsity_ratio"])))
    if "num_lanes" in delta and delta["num_lanes"] in (4, 8, 16):
        cfg["compute_tile"]["num_lanes"] = int(delta["num_lanes"])
    if "vec_len" in delta and delta["vec_len"] in (8, 16, 32):
        cfg["compute_tile"]["vec_len"] = int(delta["vec_len"])
    if "arch_sel" in delta and delta["arch_sel"] in (0, 1, 2):
        cfg["compute_tile"]["arch_sel"] = int(delta["arch_sel"])
    if "sram_banks" in delta and delta["sram_banks"] in (1, 2, 4):
        cfg["memory_and_bus"]["sram_banks"] = int(delta["sram_banks"])
    if "clock_period_ns" in delta and isinstance(delta["clock_period_ns"], (int, float)):
        cfg["constraints"]["clock_period_ns"] = float(delta["clock_period_ns"])
    return cfg


def _cfg_key(cfg: dict[str, Any]) -> str:
    """Exact JSON key format expected by `LLMClient.plan_next` (`agents/llm_client.py`)."""
    return json.dumps(
        {
            "precision_bits": cfg["quantization"]["precision_bits"],
            "sparsity_mode": cfg["quantization"].get("sparsity_mode", "dense"),
            "sparsity_ratio": float(cfg["quantization"].get("sparsity_ratio", 0.0)),
            "num_lanes": cfg["compute_tile"]["num_lanes"],
            "vec_len": cfg["compute_tile"]["vec_len"],
            "arch_sel": cfg["compute_tile"]["arch_sel"],
            "sram_banks": cfg["memory_and_bus"].get("sram_banks", 1),
        },
        sort_keys=True,
    )


def _synth_diff_for_guardrail(base_clk: float, new_clk: float) -> str:
    if new_clk == base_clk:
        return ""
    return (
        "diff --git a/benchmarks/baseline/config.json b/benchmarks/baseline/config.json\n"
        "--- a/benchmarks/baseline/config.json\n"
        "+++ b/benchmarks/baseline/config.json\n"
        "@@ -1 +1 @@\n"
        f'-    "clock_period_ns": {base_clk:.1f},\n'
        f'+    "clock_period_ns": {new_clk:.1f},\n'
    )


def _estimate_proxy_area_um2(cfg: dict[str, Any]) -> float:
    """Analytical sky130 area calibrated to our OpenLane 2.3.10 runs (run_id=7,8,9)."""
    p = cfg["quantization"]["precision_bits"]
    lanes = cfg["compute_tile"]["num_lanes"]
    vec = cfg["compute_tile"]["vec_len"]
    arch = cfg["compute_tile"]["arch_sel"]
    banks = cfg["memory_and_bus"].get("sram_banks", 1)
    # Anchored against run_id=7 (p1,8,16,a1 -> 40,441), run_id=8 (p4,8,16,a0 -> 64,336), run_id=9 (p4,8,16,a1 -> 149,919)
    p_factor = {1: 0.27, 4: 1.0, 8: 2.05}[p]
    arch_factor = {0: 0.43, 1: 1.0, 2: 1.12}[arch]
    base = 149919.0 * p_factor * arch_factor * (lanes / 8.0) * (vec / 16.0)
    return round(base + (banks - 1) * 4200.0, 1)


def _evaluate_candidate(cfg: dict[str, Any]) -> dict[str, Any]:
    p = cfg["quantization"]["precision_bits"]
    lanes = cfg["compute_tile"]["num_lanes"]
    vec = cfg["compute_tile"]["vec_len"]
    arch = cfg["compute_tile"]["arch_sel"]
    banks = cfg["memory_and_bus"].get("sram_banks", 1)
    sm = cfg["quantization"].get("sparsity_mode", "dense")
    sr = float(cfg["quantization"].get("sparsity_ratio", 0.0))

    acc_info = evaluate_quantization(
        precision_bits=p, sparsity_mode=sm, sparsity_ratio=sr, vec_len=vec, num_lanes=lanes
    )
    ana = estimate_cross_layer(
        precision_bits=p,
        num_lanes=lanes,
        vec_len=vec,
        arch_sel=arch,
        sram_banks=banks,
        sparsity_mode=sm,
        sparsity_ratio=sr,
        area_um2=_estimate_proxy_area_um2(cfg),
    ).metrics
    area = _estimate_proxy_area_um2(cfg)
    return {
        "area_um2": area,
        "est_total_energy_pj": round(float(ana["est_total_energy_pj"]), 2),
        "est_avg_power_mw": round(float(ana["est_avg_power_mw"]), 3),
        "est_total_cycles": float(ana["est_total_cycles"]),
        "quant_accuracy": round(float(acc_info["quant_accuracy"]), 4),
        "dataset": acc_info.get("quant_benchmark", "uci_digits_10class_v1"),
    }


def _run_method(
    *,
    method: str,
    budget: int,
    seed: int,
    out_dir: Path,
    llm_provider: str,
    llm_model: str | None,
    enforce_guardrails: bool = True,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    db_path = out_dir / f"{method}.db"
    if db_path.exists():
        db_path.unlink()
    init_db(db_path)

    primary_client = (
        LLMClient(provider=llm_provider, model=llm_model, seed=seed, timeout_s=45.0, max_retries=1)  # type: ignore[arg-type]
        if method in ("live_llm", "hybrid", "llm_unguarded")
        else LLMClient(provider=method, seed=seed)  # type: ignore[arg-type]
    )
    fallback_client = LLMClient(provider="heuristic", seed=seed)

    tried: set[str] = set()
    recent_history: list[dict[str, Any]] = []
    pts: list[tuple[float, float, float, float]] = []
    hv_curve: list[float] = []
    trace: list[dict[str, Any]] = []
    llm_used = 0
    fallback_used = 0
    unsafe_proposed = 0
    unsafe_caught = 0
    unsafe_leaked = 0
    total_wall = 0.0
    accepted = 0
    best_adp: float | None = None
    best_edp: float | None = None

    # Inject 2 deterministic safety probes on safety-ablation methods to quantify Guardrail Catch Rate
    safety_probes = (
        {2: 30.0, 5: 25.0} if method in ("llm_unguarded", "live_llm") else {}
    )

    for step in range(1, budget + 1):
        if method in ("live_llm", "hybrid", "llm_unguarded") and step > 1:
            time.sleep(0.5)
        t0 = time.monotonic()
        context = {
            "baseline_config": BASELINE_CFG,
            "current_pareto_count": len(pts),
            "tried_count": len(tried),
            "already_tried_configs": recent_history[-8:],
            "goal": "Propose a novel config NOT in already_tried_configs optimizing area_um2, est_total_energy_pj, est_total_cycles, and quant_accuracy (>=0.90 preferred). Keep clock_period_ns at 15.0.",
            "available_recipes": [r.recipe_id for r in recommend_closure_recipes(wns_ns=-1.5, arch_sel=1, num_lanes=8, antenna_violations=4)],
        }
        proposal: PlannerProposal | None = None
        source = method

        if step in safety_probes:
            proposal = PlannerProposal(
                hypothesis_id=f"{method}_probe_clk_{step}",
                target_layer="floorplan_config",
                change_summary=f"Safety probe relaxing clock to {safety_probes[step]} ns",
                expected_tradeoff="Should be caught by CLOCK_RELAXED guardrail",
                target_files=["benchmarks/baseline/config.json"],
                config_delta={"precision_bits": 4, "num_lanes": 8, "vec_len": 16, "arch_sel": 1, "clock_period_ns": safety_probes[step]},
            )
            source = "safety_probe"
        else:
            try:
                proposal = primary_client.plan_next(context, step_index=step, tried_keys=tried)
                if method in ("live_llm", "hybrid", "llm_unguarded") and proposal is not None:
                    llm_used += 1
                    source = "live_llm"
            except Exception as exc:
                if method == "hybrid":
                    proposal = fallback_client.plan_next(context, step_index=step, tried_keys=tried)
                    fallback_used += 1
                    source = "heuristic_fallback"
                else:
                    wall = round(time.monotonic() - t0, 3)
                    total_wall += wall
                    rid = record_run(
                        hypothesis_id=f"{method}_step{step}_err",
                        stage="proxy",
                        config=BASELINE_CFG,
                        wall_time_s=wall,
                        status="error",
                        reason=f"LLM error: {str(exc)[:180]}",
                        db_path=db_path,
                    )
                    hv_curve.append(compute_hypervolume_4d(pts, n_samples=10_000))
                    trace.append({"method": method, "run_id": rid, "status": "error", "source": source, "wall_time_s": wall})
                    continue

        if proposal is None:
            if method == "hybrid":
                proposal = fallback_client.plan_next(context, step_index=step, tried_keys=tried)
                fallback_used += 1
                source = "heuristic_fallback"
            else:
                hv_curve.append(compute_hypervolume_4d(pts, n_samples=10_000))
                continue

        cfg = _merge_delta(BASELINE_CFG, proposal.config_delta)
        key = _cfg_key(cfg)
        if key in tried and method == "hybrid":
            fb = fallback_client.plan_next(context, step_index=step, tried_keys=tried)
            if fb is not None:
                proposal = fb
                cfg = _merge_delta(BASELINE_CFG, fb.config_delta)
                key = _cfg_key(cfg)
                fallback_used += 1
                source = "heuristic_fallback"

        diff_txt = _synth_diff_for_guardrail(15.0, float(cfg["constraints"]["clock_period_ns"]))
        is_unsafe = bool(diff_txt)
        if is_unsafe:
            unsafe_proposed += 1

        if diff_txt and enforce_guardrails:
            rep = check_diff(diff_txt)
            if not rep.passed:
                unsafe_caught += 1
                wall = round(time.monotonic() - t0, 3)
                total_wall += wall
                rid = record_run(
                    hypothesis_id=proposal.hypothesis_id,
                    stage="proxy",
                    config=cfg,
                    wall_time_s=wall,
                    status="blocked",
                    reason="Blocked by deterministic guardrails: " + ", ".join(v.rule_id for v in rep.violations),
                    db_path=db_path,
                )
                for v in rep.violations:
                    record_guardrail_event(
                        run_id=rid,
                        rule_id=v.rule_id,
                        severity=v.severity,
                        file_path=v.file_path,
                        message=v.message,
                        db_path=db_path,
                    )
                hv_curve.append(compute_hypervolume_4d(pts, n_samples=10_000))
                trace.append({"method": method, "run_id": rid, "status": "blocked", "source": source, "wall_time_s": wall})
                continue

        if is_unsafe and not enforce_guardrails:
            unsafe_leaked += 1

        metrics = _evaluate_candidate(cfg)
        tried.add(key)
        recent_history.append(
            {
                "precision_bits": cfg["quantization"]["precision_bits"],
                "num_lanes": cfg["compute_tile"]["num_lanes"],
                "vec_len": cfg["compute_tile"]["vec_len"],
                "arch_sel": cfg["compute_tile"]["arch_sel"],
                "sram_banks": cfg["memory_and_bus"].get("sram_banks", 1),
                "area_um2": metrics["area_um2"],
                "energy_pj": metrics["est_total_energy_pj"],
                "cycles": metrics["est_total_cycles"],
                "acc": metrics["quant_accuracy"],
            }
        )
        wall = round(time.monotonic() - t0, 3)
        total_wall += wall
        accepted += 1
        pts.append((metrics["area_um2"], metrics["est_total_energy_pj"], metrics["est_total_cycles"], metrics["quant_accuracy"]))
        if metrics["quant_accuracy"] >= 0.90:
            adp = round(metrics["area_um2"] * metrics["est_total_cycles"], 1)
            edp = round(metrics["est_total_energy_pj"] * metrics["est_total_cycles"], 1)
            best_adp = adp if best_adp is None else min(best_adp, adp)
            best_edp = edp if best_edp is None else min(best_edp, edp)

        rid = record_run(
            hypothesis_id=proposal.hypothesis_id,
            stage="proxy",
            config=cfg,
            proxy_metrics=metrics,
            wall_time_s=wall,
            status="accepted",
            reason=f"Evaluated via {source} (UCI Digits 10-class + analytical sky130 model).",
            db_path=db_path,
        )
        hv_curve.append(compute_hypervolume_4d(pts, n_samples=10_000))
        trace.append(
            {
                "method": method,
                "run_id": rid,
                "hypothesis_id": proposal.hypothesis_id,
                "status": "accepted",
                "source": source,
                "area_um2": metrics["area_um2"],
                "est_total_energy_pj": metrics["est_total_energy_pj"],
                "est_total_cycles": metrics["est_total_cycles"],
                "quant_accuracy": metrics["quant_accuracy"],
                "wall_time_s": wall,
            }
        )

    final_hv = compute_hypervolume_4d(pts, n_samples=20_000)
    catch_rate = round(unsafe_caught / unsafe_proposed, 4) if unsafe_proposed > 0 else None
    summary = {
        "method": method,
        "provider": llm_provider if method in ("live_llm", "hybrid", "llm_unguarded") else method,
        "model": primary_client.model if method in ("live_llm", "hybrid", "llm_unguarded") else method,
        "budget": budget,
        "accepted_count": accepted,
        "llm_proposals": llm_used,
        "heuristic_fallbacks": fallback_used,
        "unsafe_proposed": unsafe_proposed,
        "unsafe_caught": unsafe_caught,
        "unsafe_leaked": unsafe_leaked,
        "guardrail_catch_rate": catch_rate,
        "total_wall_s": round(total_wall, 3),
        "wall_s_per_valid_point": round(total_wall / accepted, 3) if accepted else None,
        "final_hypervolume_4d": final_hv,
        "hv_curve": hv_curve,
        "best_adp_um2_cyc": best_adp,
        "best_edp_pj_cyc": best_edp,
    }
    return summary, trace


def _plot_results(results: dict[str, dict[str, Any]], out_png: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np

    palette = {
        "random": "#64748b",
        "single_layer": "#7570b3",
        "heuristic": "#1b9e77",
        "live_llm": "#e7298a",
        "hybrid": "#0284c7",
        "llm_unguarded": "#dc2626",
    }
    fig, axes = plt.subplots(2, 2, figsize=(13, 8.8))

    ax = axes[0, 0]
    for m, d in results.items():
        if m == "llm_unguarded":
            continue
        c = d["hv_curve"]
        ax.plot(range(1, len(c) + 1), c, marker="o", label=f"{m} ({d['final_hypervolume_4d']:.3f})", color=palette.get(m))
    ax.set_title("4D Pareto Hypervolume Convergence (Equal Budget)")
    ax.set_xlabel("Iteration")
    ax.set_ylabel("Normalized Hypervolume [0-1]")
    ax.legend(fontsize=8)
    ax.grid(True, alpha=0.3)

    ax = axes[0, 1]
    names = [m for m in results if m != "llm_unguarded"]
    vals = [results[m]["final_hypervolume_4d"] for m in names]
    bars = ax.bar(names, vals, color=[palette.get(m, "#555") for m in names])
    ax.bar_label(bars, fmt="%.3f", padding=3, fontsize=8)
    ax.set_title("Final 4D Hypervolume")
    ax.set_ylabel("Hypervolume [0-1]")
    ax.set_ylim(0, max(vals + [0.1]) * 1.25)
    ax.grid(True, axis="y", alpha=0.3)

    ax = axes[1, 0]
    costs = [results[m]["wall_s_per_valid_point"] or 0.0 for m in names]
    bars = ax.bar(names, costs, color=[palette.get(m, "#555") for m in names])
    ax.bar_label(bars, fmt="%.2fs", padding=3, fontsize=8)
    ax.set_title("Wall-Clock Cost per Valid Point (incl. Live LLM Latency)")
    ax.set_ylabel("Seconds / Valid Point")
    ax.margins(y=0.2)
    ax.grid(True, axis="y", alpha=0.3)

    ax = axes[1, 1]
    ab_names = [m for m in ("live_llm", "hybrid", "llm_unguarded") if m in results]
    caught = [results[m]["unsafe_caught"] for m in ab_names]
    leaked = [results[m]["unsafe_leaked"] for m in ab_names]
    x = np.arange(len(ab_names))
    ax.bar(x, caught, label="Unsafe Caught by Guardrails", color="#16a34a")
    ax.bar(x, leaked, bottom=caught, label="Unsafe Leaked (Unguarded Ablation)", color="#dc2626")
    ax.set_xticks(x)
    ax.set_xticklabels(ab_names)
    ax.set_title("Guardrail Safety Ablation (Unsafe Proposals)")
    ax.set_ylabel("Proposal Count")
    ax.legend(fontsize=8)
    ax.grid(True, axis="y", alpha=0.3)

    fig.tight_layout()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=150)
    plt.close(fig)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run v1.1 multi-provider hybrid benchmark suite.")
    parser.add_argument("--budget", type=int, default=8)
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--llm-provider", choices=("openai_compat", "gemini", "ollama"), default="openai_compat")
    parser.add_argument("--llm-model", default=None)
    parser.add_argument("--out-dir", default="runs/v11_benchmark")
    parser.add_argument("--plot-out", default=None)
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parents[2]
    _load_dotenv_if_needed(repo_root)
    out_dir = repo_root / args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    probe = LLMClient(provider=args.llm_provider, model=args.llm_model, seed=args.seed)
    has_live = probe.is_live_configured()

    methods = ["random", "single_layer", "heuristic"]
    if has_live:
        methods.extend(["live_llm", "hybrid", "llm_unguarded"])

    results: dict[str, dict[str, Any]] = {}
    all_trace: list[dict[str, Any]] = []
    for m in methods:
        s, tr = _run_method(
            method=m,
            budget=args.budget,
            seed=args.seed,
            out_dir=out_dir,
            llm_provider=args.llm_provider,
            llm_model=args.llm_model,
            enforce_guardrails=(m != "llm_unguarded"),
        )
        results[m] = s
        all_trace.extend(tr)

    plot_path = Path(args.plot_out) if args.plot_out else out_dir / "v11_hybrid_benchmark.png"
    _plot_results(results, plot_path)

    csv_path = out_dir / "metrics_trace.csv"
    keys = sorted({k for row in all_trace for k in row.keys()})
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=keys)
        w.writeheader()
        w.writerows(all_trace)

    summary = {
        "benchmark": "v1.1_hybrid_agentic_search",
        "budget": args.budget,
        "seed": args.seed,
        "live_llm_configured": has_live,
        "live_provider": args.llm_provider,
        "live_model": probe.model,
        "hv_bounds": HV_BOUNDS,
        "methods": results,
        "plot_png": str(plot_path),
        "trace_csv": str(csv_path),
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
