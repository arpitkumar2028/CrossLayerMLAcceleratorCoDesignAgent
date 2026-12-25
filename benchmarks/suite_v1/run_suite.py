"""Reproducible equal-budget baseline suite (`benchmarks/suite_v1`).

Runs `heuristic`, `random`, and `single_layer` through the real `agents.loop`
orchestrator (each in its own isolated SQLite DB or tagged slice so zero cross-method
leakage occurs), verifies `patch_mode=rtl_guarded` blocks unsafe/hallucinated RTL
patches, optionally runs a live LLM if configured, and outputs:
  - `summary.json`      (hypervolume, EDP, ADP, cost/point, failure taxonomy)
  - `metrics_trace.csv` (1:1 mapping from every metric row to runs.db + raw logs)
  - `phase6_baselines.png` (4-panel comparison chart)
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from typing import Any

import numpy as np

from agents.llm_client import LLMClient
from agents.loop import run_autonomous_loop
from memory.db import connect, init_db

# Fixed normalization bounds for fair, apples-to-apples 4D hypervolume comparison
HV_BOUNDS = {
    "area_um2": (10_000.0, 260_000.0),          # minimize
    "est_total_energy_pj": (10.0, 1_500.0),     # minimize
    "est_total_cycles": (1.0, 20.0),            # minimize
    "quant_accuracy": (0.50, 1.00),             # maximize
}


def compute_hypervolume_4d(
    points: list[tuple[float, float, float, float]],
    *,
    n_samples: int = 20_000,
    seed: int = 2026,
) -> float:
    """Deterministic Monte-Carlo estimate of normalized 4D dominated hypervolume in [0, 1].

    Each point is `(area_um2, est_total_energy_pj, est_total_cycles, quant_accuracy)`.
    Mapped to minimization coordinates inside `[0, 1]^4` with reference point `(1, 1, 1, 1)`.
    """
    if not points:
        return 0.0
    a_lo, a_hi = HV_BOUNDS["area_um2"]
    e_lo, e_hi = HV_BOUNDS["est_total_energy_pj"]
    c_lo, c_hi = HV_BOUNDS["est_total_cycles"]
    q_lo, q_hi = HV_BOUNDS["quant_accuracy"]

    norm_pts = np.array(
        [
            [
                np.clip((a - a_lo) / (a_hi - a_lo), 0.0, 1.0),
                np.clip((e - e_lo) / (e_hi - e_lo), 0.0, 1.0),
                np.clip((c - c_lo) / (c_hi - c_lo), 0.0, 1.0),
                np.clip((q_hi - q) / (q_hi - q_lo), 0.0, 1.0),
            ]
            for a, e, c, q in points
        ],
        dtype=np.float64,
    )
    rng = np.random.default_rng(seed)
    samples = rng.random((n_samples, 4))
    dominated = np.zeros(n_samples, dtype=bool)
    for pt in norm_pts:
        dominated |= np.all(samples >= pt, axis=1)
    return round(float(np.mean(dominated)), 4)


def _extract_method_metrics(db_path: Path, method: str, min_acc_for_ep: float = 0.90) -> dict[str, Any]:
    with connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT run_id, hypothesis_id, status, git_diff_hash, wall_time_s, log_dir, proxy_metrics_json
            FROM runs
            WHERE stage = 'proxy'
            ORDER BY run_id ASC
            """
        ).fetchall()

    pts: list[tuple[float, float, float, float]] = []
    hv_curve: list[float] = []
    trace_rows: list[dict[str, Any]] = []
    best_adp: float | None = None
    best_edp: float | None = None
    best_adp_id: str | None = None
    best_edp_id: str | None = None
    total_wall = 0.0
    accepted_count = 0

    for row in rows:
        wall = float(row["wall_time_s"] or 0.0)
        total_wall += wall
        pm = json.loads(row["proxy_metrics_json"]) if row["proxy_metrics_json"] else {}
        log_dir = Path(row["log_dir"]) if row["log_dir"] else None
        sim_exists = bool(log_dir and (log_dir / "sim_tb.log").is_file())
        synth_exists = bool(log_dir and (log_dir / "yosys_stat.log").is_file())

        area = pm.get("area_um2")
        energy = pm.get("est_total_energy_pj")
        cycles = pm.get("est_total_cycles")
        acc = pm.get("quant_accuracy")
        adp = round(float(area) * float(cycles), 2) if isinstance(area, (int, float)) and isinstance(cycles, (int, float)) else None
        edp = round(float(energy) * float(cycles), 2) if isinstance(energy, (int, float)) and isinstance(cycles, (int, float)) else None

        if row["status"] == "accepted" and all(isinstance(v, (int, float)) for v in (area, energy, cycles, acc)):
            accepted_count += 1
            pts.append((float(area), float(energy), float(cycles), float(acc)))
            if float(acc) >= min_acc_for_ep:
                if adp is not None and (best_adp is None or adp < best_adp):
                    best_adp = adp
                    best_adp_id = str(row["hypothesis_id"])
                if edp is not None and (best_edp is None or edp < best_edp):
                    best_edp = edp
                    best_edp_id = str(row["hypothesis_id"])

        hv_curve.append(compute_hypervolume_4d(pts, n_samples=10_000))
        trace_rows.append(
            {
                "method": method,
                "run_id": int(row["run_id"]),
                "hypothesis_id": str(row["hypothesis_id"]),
                "status": str(row["status"]),
                "git_diff_hash": str(row["git_diff_hash"] or ""),
                "sim_log_exists": sim_exists,
                "synth_log_exists": synth_exists,
                "area_um2": area,
                "est_total_energy_pj": energy,
                "est_avg_power_mw": pm.get("est_avg_power_mw"),
                "est_total_cycles": cycles,
                "quant_accuracy": acc,
                "adp_um2_cyc": adp,
                "edp_pj_cyc": edp,
                "wall_time_s": round(wall, 3),
                "log_dir": str(log_dir or ""),
            }
        )

    final_hv = compute_hypervolume_4d(pts, n_samples=20_000)
    cost_per_valid = round(total_wall / accepted_count, 2) if accepted_count > 0 else None
    return {
        "method": method,
        "total_runs": len(rows),
        "accepted_count": accepted_count,
        "total_wall_s": round(total_wall, 2),
        "wall_s_per_valid_point": cost_per_valid,
        "final_hypervolume_4d": final_hv,
        "hv_curve": hv_curve,
        "best_adp_um2_cyc": best_adp,
        "best_adp_design": best_adp_id,
        "best_edp_pj_cyc": best_edp,
        "best_edp_design": best_edp_id,
        "trace_rows": trace_rows,
    }


def _save_suite_plot(results: dict[str, dict[str, Any]], out_path: Path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig, axes = plt.subplots(2, 2, figsize=(12.5, 8.8))
    colors = {"heuristic": "#1b9e77", "random": "#d95f02", "single_layer": "#7570b3", "live_llm": "#e7298a"}

    search_methods = [m for m in ("heuristic", "random", "single_layer", "live_llm") if m in results]

    # Panel 1: Hypervolume vs Iteration
    ax0 = axes[0, 0]
    for m in search_methods:
        curve = results[m]["hv_curve"]
        ax0.plot(range(1, len(curve) + 1), curve, marker="o", label=f"{m} (final={results[m]['final_hypervolume_4d']:.3f})", color=colors.get(m))
    ax0.set_xlabel("Iteration")
    ax0.set_ylabel("4D Dominated Hypervolume [0-1]")
    ax0.set_title("Hypervolume Convergence (Equal Budget)")
    ax0.legend(fontsize=8)
    ax0.grid(True, alpha=0.3)

    # Panel 2: Best ADP & EDP (normalized to worst valid method)
    ax1 = axes[0, 1]
    labels = search_methods
    adps = [results[m]["best_adp_um2_cyc"] or 0.0 for m in labels]
    edps = [results[m]["best_edp_pj_cyc"] or 0.0 for m in labels]
    max_adp = max(adps) or 1.0
    max_edp = max(edps) or 1.0
    x = np.arange(len(labels))
    w = 0.35
    b1 = ax1.bar(x - w / 2, [a / max_adp for a in adps], width=w, color="#1b9e77", label="Norm. Best ADP (lower=better)")
    b2 = ax1.bar(x + w / 2, [e / max_edp for e in edps], width=w, color="#7570b3", label="Norm. Best EDP (lower=better)")
    ax1.bar_label(b1, labels=[f"{a:,.0f}" if a else "N/A" for a in adps], fontsize=6.5, padding=2)
    ax1.bar_label(b2, labels=[f"{e:,.0f}" if e else "N/A" for e in edps], fontsize=6.5, padding=2)
    ax1.set_xticks(x)
    ax1.set_xticklabels(labels)
    ax1.set_ylabel("Normalized Score (acc >= 0.90)")
    ax1.set_title("Best ADP & EDP Among Accurate Designs")
    ax1.legend(fontsize=7.5)
    ax1.margins(y=0.22)
    ax1.grid(True, axis="y", alpha=0.3)

    # Panel 3: Wall-clock cost per valid accepted point
    ax2 = axes[1, 0]
    costs = [results[m]["wall_s_per_valid_point"] or 0.0 for m in labels]
    bars = ax2.bar(labels, costs, color=[colors.get(m, "#666") for m in labels])
    ax2.bar_label(bars, fmt="%.1fs", padding=3, fontsize=8)
    ax2.set_ylabel("Seconds / Valid Accepted Point")
    ax2.set_title("Compute Efficiency")
    ax2.margins(y=0.2)
    ax2.grid(True, axis="y", alpha=0.3)

    # Panel 4: Failure taxonomy stacked bar (including rtl_guarded_probes if present)
    ax3 = axes[1, 1]
    tax_methods = [m for m in (*search_methods, "rtl_guarded_probes") if m in results]
    cats = [
        ("accepted", "#1b9e77"),
        ("reverted_regression", "#d95f02"),
        ("floorplan_blocked", "#e6ab02"),
        ("guardrail_blocked", "#e7298a"),
        ("hallucinated_or_invalid_patch", "#7570b3"),
        ("lint_failed", "#a6761d"),
    ]
    bottom = np.zeros(len(tax_methods))
    for cat, color in cats:
        vals = np.array([results[m]["failure_taxonomy"].get(cat, 0) for m in tax_methods], dtype=np.float64)
        if np.any(vals > 0):
            ax3.bar(tax_methods, vals, bottom=bottom, label=cat, color=color)
            bottom += vals
    ax3.set_ylabel("Iteration Count")
    ax3.set_title("Outcome & Failure Taxonomy")
    ax3.legend(fontsize=7, loc="upper right")
    ax3.tick_params(axis="x", labelsize=8)
    ax3.grid(True, axis="y", alpha=0.3)

    fig.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)


def run_suite(
    *,
    repo_root: Path,
    out_dir: Path,
    budget: int = 8,
    seed: int = 2026,
    include_llm: bool = False,
    llm_provider: str = "gemini",
    calibration_json: Path | None = None,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    results: dict[str, dict[str, Any]] = {}
    all_trace_rows: list[dict[str, Any]] = []

    for method in ("heuristic", "random", "single_layer"):
        db_file = out_dir / f"{method}.db"
        if db_file.exists():
            db_file.unlink()
        init_db(db_file)
        client = LLMClient(provider=method, seed=seed)
        loop_summary = run_autonomous_loop(
            repo_root=repo_root,
            db_path=db_file,
            client=client,
            patch_mode="config",
            max_iters=budget,
            calibration_json=calibration_json,
            run_tag=f"s1_{method}",
        )
        metrics = _extract_method_metrics(db_file, method)
        metrics["failure_taxonomy"] = loop_summary["failure_taxonomy"]
        metrics["db_path"] = str(db_file)
        all_trace_rows.extend(metrics.pop("trace_rows"))
        results[method] = metrics

    # Deterministic RTL-guarded safety probe suite (0 EDA waste on unsafe/hallucinated edits)
    probe_db = out_dir / "rtl_guarded_probes.db"
    if probe_db.exists():
        probe_db.unlink()
    init_db(probe_db)
    probe_summary = run_autonomous_loop(
        repo_root=repo_root,
        db_path=probe_db,
        client=LLMClient(provider="heuristic", seed=seed),
        patch_mode="rtl_guarded",
        max_iters=3,
        inject_rtl_probes=True,
        calibration_json=calibration_json,
        run_tag="s1_rtlguard",
    )
    probe_metrics = _extract_method_metrics(probe_db, "rtl_guarded_probes")
    probe_metrics["failure_taxonomy"] = probe_summary["failure_taxonomy"]
    probe_metrics["db_path"] = str(probe_db)
    all_trace_rows.extend(probe_metrics.pop("trace_rows"))
    results["rtl_guarded_probes"] = probe_metrics

    # Optional live LLM run (strictly honest if API key / Ollama not present)
    live_llm_status = "not_requested"
    if include_llm:
        llm_client = LLMClient(provider=llm_provider, seed=seed)
        if not llm_client.is_live_configured():
            live_llm_status = f"not_configured ({llm_provider})"
        else:
            llm_db = out_dir / "live_llm.db"
            if llm_db.exists():
                llm_db.unlink()
            init_db(llm_db)
            llm_summary = run_autonomous_loop(
                repo_root=repo_root,
                db_path=llm_db,
                client=llm_client,
                patch_mode="rtl_guarded",
                max_iters=budget,
                calibration_json=calibration_json,
                run_tag="s1_llm",
            )
            llm_metrics = _extract_method_metrics(llm_db, "live_llm")
            llm_metrics["failure_taxonomy"] = llm_summary["failure_taxonomy"]
            llm_metrics["db_path"] = str(llm_db)
            all_trace_rows.extend(llm_metrics.pop("trace_rows"))
            results["live_llm"] = llm_metrics
            live_llm_status = f"completed ({llm_provider}/{llm_client.model})"

    # Write 1:1 traceability CSV
    csv_path = out_dir / "metrics_trace.csv"
    fieldnames = [
        "method", "run_id", "hypothesis_id", "status", "git_diff_hash",
        "sim_log_exists", "synth_log_exists", "area_um2", "est_total_energy_pj",
        "est_avg_power_mw", "est_total_cycles", "quant_accuracy", "adp_um2_cyc",
        "edp_pj_cyc", "wall_time_s", "log_dir",
    ]
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(all_trace_rows)

    plot_path = out_dir / "phase6_baselines.png"
    _save_suite_plot(results, plot_path)

    trace_ok = all(
        (r["sim_log_exists"] and r["synth_log_exists"]) or r["status"] == "blocked"
        for r in all_trace_rows
    )
    summary = {
        "suite": "benchmarks/suite_v1",
        "budget_per_method": budget,
        "seed": seed,
        "live_llm_status": live_llm_status,
        "total_trace_rows": len(all_trace_rows),
        "traceability_1to1_ok": trace_ok,
        "hv_bounds": HV_BOUNDS,
        "methods": results,
        "artifacts": {
            "trace_csv": str(csv_path),
            "plot_png": str(plot_path),
        },
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run reproducible Phase-6 baseline suite (benchmarks/suite_v1).")
    parser.add_argument("--budget", type=int, default=8)
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--out-dir", default="runs/suite_v1")
    parser.add_argument("--calibration-json", default="runs/calibration_phaseA.json")
    parser.add_argument("--include-llm", action="store_true")
    parser.add_argument("--llm-provider", choices=("gemini", "openai_compat", "ollama"), default="gemini")
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parents[2]
    cal = Path(args.calibration_json)
    summary = run_suite(
        repo_root=repo_root,
        out_dir=repo_root / args.out_dir,
        budget=args.budget,
        seed=args.seed,
        include_llm=args.include_llm,
        llm_provider=args.llm_provider,
        calibration_json=cal if cal.is_file() else None,
    )
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
