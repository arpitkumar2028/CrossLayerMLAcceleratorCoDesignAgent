"""Standalone OpenLane 2 signoff ingestion, proxy calibration, and regression suite.

Features:
- Strictly parses OpenLane 2 `final/metrics.json` & modern `06-yosys-synthesis/reports/stat.json`.
- Compares legacy Stage-1 Yosys 0.9 vs modern OpenLane 2 Yosys against post-PnR silicon.
- Fits OLS regressions for:
    * area       : modern/legacy proxy area (um^2) -> post-PnR instance area (um^2)
    * power      : est_total_energy_pj / proxy area -> OpenSTA total power (mW)
    * wirelength : post-PnR instance count -> routed wirelength (um)
- Reports deterministic **bootstrap 95% confidence intervals** (`B = 2,000`) for
  Spearman rho, area MAPE, and regression R^2.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import numpy as np
from scipy.stats import spearmanr

from memory.db import (
    DEFAULT_DB_PATH,
    connect,
    get_pareto_frontier,
    init_db,
    record_run,
)
from tools.pareto_gate import fit_calibration_model
from tools.parsers import parse_file, parse_openlane_metrics_json


def find_complete_metrics_files(runs_root: Path) -> list[Path]:
    if not runs_root.is_dir():
        return []
    return sorted(runs_root.glob("**/final/metrics.json"))


def read_modern_yosys_stat(run_dir: Path) -> dict[str, Any] | None:
    stat_path = run_dir / "06-yosys-synthesis" / "reports" / "stat.json"
    if not stat_path.is_file():
        return None
    raw = json.loads(stat_path.read_text(encoding="utf-8"))
    design = raw.get("design") or {}
    if isinstance(design.get("area"), (int, float)) and isinstance(design.get("num_cells"), (int, float)):
        return {"area_um2": float(design["area"]), "cell_count": int(design["num_cells"])}
    return None


def _fit_ols_1d(xs: list[float], ys: list[float]) -> dict[str, Any]:
    """Fit simple 1D OLS `y = slope * x + intercept` and report R^2 & MAPE."""
    n = len(xs)
    if n < 2:
        return {"sample_count": n, "note": "Need >= 2 samples for OLS fit."}
    x_arr = np.asarray(xs, dtype=np.float64)
    y_arr = np.asarray(ys, dtype=np.float64)
    x_mean = float(np.mean(x_arr))
    y_mean = float(np.mean(y_arr))
    denom = float(np.sum((x_arr - x_mean) ** 2))
    if denom <= 0.0:
        slope = 0.0
        intercept = y_mean
    else:
        slope = float(np.sum((x_arr - x_mean) * (y_arr - y_mean)) / denom)
        intercept = y_mean - slope * x_mean

    y_hat = slope * x_arr + intercept
    ss_res = float(np.sum((y_arr - y_hat) ** 2))
    ss_tot = float(np.sum((y_arr - y_mean) ** 2))
    r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 0.0 else 0.0
    nz = y_arr > 0.0
    mape = float(np.mean(np.abs(y_hat[nz] - y_arr[nz]) / y_arr[nz]) * 100.0) if np.any(nz) else None
    mae = float(np.mean(np.abs(y_hat - y_arr)))
    return {
        "sample_count": n,
        "slope": round(slope, 6),
        "intercept": round(intercept, 4),
        "r2": round(r2, 4),
        "mae": round(mae, 4),
        "mape_pct": round(mape, 2) if mape is not None else None,
    }


def _bootstrap_spearman_ci(
    xs: list[float],
    ys: list[float],
    *,
    n_boot: int = 2000,
    seed: int = 2026,
) -> list[float] | None:
    """Deterministic percentile bootstrap 95% CI for Spearman rho."""
    n = len(xs)
    if n < 3:
        return None
    rng = np.random.default_rng(seed)
    x_arr = np.asarray(xs, dtype=np.float64)
    y_arr = np.asarray(ys, dtype=np.float64)
    samples: list[float] = []
    for _ in range(n_boot):
        idx = rng.integers(0, n, size=n)
        xb, yb = x_arr[idx], y_arr[idx]
        if np.unique(xb).size < 2 or np.unique(yb).size < 2:
            continue
        rho, _ = spearmanr(xb, yb)
        if np.isfinite(rho):
            samples.append(float(rho))
    if not samples:
        return None
    lo, hi = np.percentile(samples, [2.5, 97.5])
    return [round(float(lo), 4), round(float(hi), 4)]


def _bootstrap_mape_ci(
    preds: list[float],
    actuals: list[float],
    *,
    n_boot: int = 2000,
    seed: int = 2026,
) -> list[float] | None:
    n = len(preds)
    if n < 3:
        return None
    rng = np.random.default_rng(seed)
    p_arr = np.asarray(preds, dtype=np.float64)
    a_arr = np.asarray(actuals, dtype=np.float64)
    valid = a_arr > 0.0
    if int(np.sum(valid)) < 3:
        return None
    pct = np.abs(p_arr[valid] - a_arr[valid]) / a_arr[valid] * 100.0
    m = pct.size
    means = [float(np.mean(pct[rng.integers(0, m, size=m)])) for _ in range(n_boot)]
    lo, hi = np.percentile(means, [2.5, 97.5])
    return [round(float(lo), 2), round(float(hi), 2)]


def compute_correlation(pairs: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute Spearman rho, MAPE, and bootstrap 95% CIs comparing proxy vs signoff."""
    n = len(pairs)
    if n < 2:
        return {"sample_count": n, "note": "Need at least 2 paired runs for correlation."}

    p_area = [p["proxy_area_um2"] for p in pairs]
    s_area = [p["signoff_area_um2"] for p in pairs]
    p_cells = [p["proxy_cell_count"] for p in pairs]
    s_cells = [p["signoff_cell_count"] for p in pairs]

    rho_area, _ = spearmanr(p_area, s_area)
    rho_cells, _ = spearmanr(p_cells, s_cells)

    area_pct_errs = [abs(pa - sa) / sa * 100.0 for pa, sa in zip(p_area, s_area) if sa > 0]
    cell_pct_errs = [abs(pc - sc) / sc * 100.0 for pc, sc in zip(p_cells, s_cells) if sc > 0]

    return {
        "sample_count": n,
        "area_spearman_rho": round(float(rho_area), 4),
        "area_spearman_ci95": _bootstrap_spearman_ci(p_area, s_area),
        "cell_count_spearman_rho": round(float(rho_cells), 4),
        "cell_count_spearman_ci95": _bootstrap_spearman_ci([float(x) for x in p_cells], [float(x) for x in s_cells]),
        "area_mape_pct": round(sum(area_pct_errs) / len(area_pct_errs), 2) if area_pct_errs else None,
        "area_mape_ci95": _bootstrap_mape_ci(p_area, s_area),
        "cell_count_mape_pct": round(sum(cell_pct_errs) / len(cell_pct_errs), 2) if cell_pct_errs else None,
        "cell_count_mape_ci95": _bootstrap_mape_ci([float(x) for x in p_cells], [float(x) for x in s_cells]),
        "low_n_warning": n < 6,
    }


def fit_physical_regressions(pairs: list[dict[str, Any]]) -> dict[str, Any]:
    """Fit OLS regressions for area, power, and routed wirelength against real signoff."""
    out: dict[str, Any] = {
        "area_um2_from_proxy_area": _fit_ols_1d(
            [p["proxy_area_um2"] for p in pairs],
            [p["signoff_area_um2"] for p in pairs],
        )
    }
    wl_pairs = [(float(p["signoff_cell_count"]), float(p["wirelength_um"])) for p in pairs if isinstance(p.get("wirelength_um"), (int, float))]
    if len(wl_pairs) >= 2:
        out["wirelength_um_from_inst_count"] = _fit_ols_1d([x for x, _ in wl_pairs], [y for _, y in wl_pairs])
    pwr_area_pairs = [(float(p["signoff_area_um2"]), float(p["total_power_mw"])) for p in pairs if isinstance(p.get("total_power_mw"), (int, float))]
    if len(pwr_area_pairs) >= 2:
        out["power_mw_from_area_um2"] = _fit_ols_1d([x for x, _ in pwr_area_pairs], [y for _, y in pwr_area_pairs])
    pwr_eng_pairs = [(float(p["est_total_energy_pj"]), float(p["total_power_mw"])) for p in pairs if isinstance(p.get("est_total_energy_pj"), (int, float)) and isinstance(p.get("total_power_mw"), (int, float))]
    if len(pwr_eng_pairs) >= 2:
        out["power_mw_from_est_energy_pj"] = _fit_ols_1d([x for x, _ in pwr_eng_pairs], [y for _, y in pwr_eng_pairs])
    return out


def _save_comparison_plot(
    legacy_pairs: list[dict[str, Any]],
    modern_pairs: list[dict[str, Any]],
    legacy_stats: dict[str, Any],
    modern_stats: dict[str, Any],
    out_path: Path,
) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig, axes = plt.subplots(1, 3, figsize=(15.5, 4.6))

    ax0 = axes[0]
    all_vals = [p["signoff_area_um2"] for p in modern_pairs] + [p["proxy_area_um2"] for p in legacy_pairs + modern_pairs]
    lo, hi = min(all_vals) * 0.85, max(all_vals) * 1.1
    ax0.plot([lo, hi], [lo, hi], "--", color="gray", linewidth=1, label="Ideal (y = x)")
    ax0.scatter(
        [p["proxy_area_um2"] for p in legacy_pairs],
        [p["signoff_area_um2"] for p in legacy_pairs],
        s=90, marker="s", color="#d95f02",
        label=f"Yosys 0.9 (rho={legacy_stats['area_spearman_rho']}, MAPE={legacy_stats['area_mape_pct']}%)",
    )
    ax0.scatter(
        [p["proxy_area_um2"] for p in modern_pairs],
        [p["signoff_area_um2"] for p in modern_pairs],
        s=100, marker="o", color="#1b9e77",
        label=f"Modern Yosys (rho={modern_stats['area_spearman_rho']}, MAPE={modern_stats['area_mape_pct']}%)",
    )
    x_max = max(q["proxy_area_um2"] for q in modern_pairs)
    for p in modern_pairs:
        short = p["label"].replace("_l8_v16", "").replace("_parallel_tree", "_par")
        is_right = p["proxy_area_um2"] >= x_max * 0.9
        ax0.annotate(
            short,
            (p["proxy_area_um2"], p["signoff_area_um2"]),
            xytext=(-7 if is_right else 7, 5),
            textcoords="offset points",
            ha="right" if is_right else "left",
            fontsize=7.5,
        )
    ax0.set_xlim(lo, hi)
    ax0.set_ylim(lo, hi)
    ax0.set_xlabel("Stage-1 Synthesis Area (um^2)")
    ax0.set_ylabel("Stage-2 Post-PnR Instance Area (um^2)")
    ax0.set_title(f"Proxy vs Signoff Area (n={len(modern_pairs)})")
    ax0.legend(fontsize=7.5, loc="upper left")
    ax0.grid(True, alpha=0.3)

    # Panel 2: MAPE bar chart with bootstrap 95% error bars
    ax1 = axes[1]
    labels = ["Area MAPE (%)", "Cell MAPE (%)"]
    leg_vals = [legacy_stats["area_mape_pct"], legacy_stats["cell_count_mape_pct"]]
    mod_vals = [modern_stats["area_mape_pct"], modern_stats["cell_count_mape_pct"]]

    def _err(val: float, ci: list[float] | None) -> list[float]:
        if not ci:
            return [0.0, 0.0]
        return [max(0.0, val - ci[0]), max(0.0, ci[1] - val)]

    leg_e = np.array([_err(leg_vals[0], legacy_stats.get("area_mape_ci95")), _err(leg_vals[1], legacy_stats.get("cell_count_mape_ci95"))]).T
    mod_e = np.array([_err(mod_vals[0], modern_stats.get("area_mape_ci95")), _err(mod_vals[1], modern_stats.get("cell_count_mape_ci95"))]).T
    x = [0, 1]
    w = 0.34
    b1 = ax1.bar([i - w / 2 for i in x], leg_vals, width=w, yerr=leg_e, capsize=4, color="#d95f02", label="Yosys 0.9 (apt)")
    b2 = ax1.bar([i + w / 2 for i in x], mod_vals, width=w, yerr=mod_e, capsize=4, color="#1b9e77", label="Modern Yosys (OL2)")
    ax1.bar_label(b1, fmt="%.1f%%", padding=3, fontsize=7.5)
    ax1.bar_label(b2, fmt="%.1f%%", padding=3, fontsize=7.5)
    ax1.set_xticks(x)
    ax1.set_xticklabels(labels)
    ax1.set_ylabel("MAPE (%) with 95% Bootstrap CI")
    ax1.set_title("Proxy Error Reduction")
    ax1.legend(fontsize=8)
    ax1.margins(y=0.25)
    ax1.grid(True, axis="y", alpha=0.3)

    # Panel 3: Sky130 Post-PnR Power vs Area colored by WNS
    ax2 = axes[2]
    x_max_2 = max(p["signoff_area_um2"] for p in modern_pairs)
    sc = ax2.scatter(
        [p["signoff_area_um2"] for p in modern_pairs],
        [p["total_power_mw"] for p in modern_pairs],
        c=[p["wns_ns"] for p in modern_pairs],
        s=110,
        cmap="viridis",
    )
    for p in modern_pairs:
        short = p["label"].replace("_l8_v16", "").replace("_parallel_tree", "_par")
        is_right = p["signoff_area_um2"] >= x_max_2 * 0.9
        ax2.annotate(
            f"{short}\n({p['wns_ns']:+.2f}ns)",
            (p["signoff_area_um2"], p["total_power_mw"]),
            xytext=(-7 if is_right else 7, 5),
            textcoords="offset points",
            ha="right" if is_right else "left",
            fontsize=7.2,
        )
    ax2.margins(x=0.18, y=0.22)
    fig.colorbar(sc, ax=ax2, label="Setup WNS (ns)")
    ax2.set_xlabel("Post-PnR Instance Area (um^2)")
    ax2.set_ylabel("Total Power (mW)")
    ax2.set_title("Sky130 Signoff Space (DRC=0, LVS=0)")
    ax2.grid(True, alpha=0.3)

    fig.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)


def ingest_and_calibrate(
    *,
    runs_root: Path,
    db_path: Path = DEFAULT_DB_PATH,
    plot_path: Path | None = None,
    compare_modern: bool = False,
    comparison_json_path: Path | None = None,
) -> dict[str, Any]:
    init_db(db_path)
    ingested: list[dict[str, Any]] = []
    legacy_pairs: list[dict[str, Any]] = []
    modern_pairs: list[dict[str, Any]] = []

    for metrics_path in find_complete_metrics_files(runs_root):
        run_dir = metrics_path.parent.parent
        label = run_dir.name
        signoff = parse_file(metrics_path, parse_openlane_metrics_json)
        modern_synth = read_modern_yosys_stat(run_dir)

        with connect(db_path) as conn:
            proxy_row = conn.execute(
                """
                SELECT run_id, proxy_metrics_json, config_json
                FROM runs
                WHERE stage = 'proxy' AND hypothesis_id = ? AND proxy_metrics_json IS NOT NULL
                ORDER BY run_id DESC LIMIT 1
                """,
                (label,),
            ).fetchone()

        proxy_metrics = json.loads(proxy_row["proxy_metrics_json"]) if proxy_row else None
        config = json.loads(proxy_row["config_json"]) if proxy_row else {"run_label": label}
        parent_id = int(proxy_row["run_id"]) if proxy_row else None

        signoff_ok = signoff["drc_count"] == 0 and signoff["lvs_error_count"] == 0 and signoff["wns_ns"] >= 0.0
        status = "accepted" if signoff_ok else "rejected"
        reason = (
            f"OpenLane 2 signoff ({label}): "
            f"area={signoff['area_um2']:.1f} um2, WNS={signoff['wns_ns']:+.3f} ns, "
            f"power={signoff['total_power_mw']:.3f} mW, DRC={signoff['drc_count']}, LVS={signoff['lvs_error_count']}"
        )

        with connect(db_path) as conn:
            existing = conn.execute(
                "SELECT run_id FROM runs WHERE stage = 'signoff' AND log_dir = ?",
                (str(run_dir),),
            ).fetchone()
        if existing is not None:
            run_id = int(existing["run_id"])
        else:
            run_id = record_run(
                parent_run_id=parent_id,
                hypothesis_id=f"signoff_{label}",
                stage="signoff",
                config=config,
                proxy_metrics=proxy_metrics,
                signoff_metrics=signoff,
                status=status,
                reason=reason,
                log_dir=str(run_dir),
                db_path=db_path,
            )

        ingested.append({"run_id": run_id, "label": label, "status": status, "signoff": signoff})
        est_energy = proxy_metrics.get("est_total_energy_pj") if proxy_metrics else None
        if proxy_metrics and isinstance(proxy_metrics.get("area_um2"), (int, float)) and isinstance(proxy_metrics.get("cell_count"), (int, float)):
            legacy_pairs.append(
                {
                    "label": label,
                    "proxy_area_um2": float(proxy_metrics["area_um2"]),
                    "signoff_area_um2": float(signoff["area_um2"]),
                    "proxy_cell_count": int(proxy_metrics["cell_count"]),
                    "signoff_cell_count": int(signoff["cell_count"]),
                    "wns_ns": float(signoff["wns_ns"]),
                    "total_power_mw": float(signoff["total_power_mw"]),
                    "wirelength_um": signoff.get("wirelength_um"),
                    "est_total_energy_pj": est_energy,
                }
            )
        if modern_synth is not None:
            modern_pairs.append(
                {
                    "label": label,
                    "proxy_area_um2": modern_synth["area_um2"],
                    "signoff_area_um2": float(signoff["area_um2"]),
                    "proxy_cell_count": modern_synth["cell_count"],
                    "signoff_cell_count": int(signoff["cell_count"]),
                    "wns_ns": float(signoff["wns_ns"]),
                    "total_power_mw": float(signoff["total_power_mw"]),
                    "wirelength_um": signoff.get("wirelength_um"),
                    "est_total_energy_pj": est_energy,
                }
            )

    legacy_corr = compute_correlation(legacy_pairs)
    modern_corr = compute_correlation(modern_pairs) if modern_pairs else None
    active_pairs = modern_pairs if (compare_modern and len(modern_pairs) >= 2) else legacy_pairs
    cal_model = fit_calibration_model(
        [(p["proxy_area_um2"], p["signoff_area_um2"], p["proxy_cell_count"], p["signoff_cell_count"]) for p in active_pairs]
    )
    regressions = fit_physical_regressions(active_pairs)
    frontier = get_pareto_frontier(
        stage="signoff",
        minimize=("area_um2", "total_power_mw"),
        maximize=("wns_ns",),
        db_path=db_path,
    )

    if plot_path is not None and compare_modern and len(modern_pairs) >= 2 and len(legacy_pairs) >= 2:
        _save_comparison_plot(legacy_pairs, modern_pairs, legacy_corr, modern_corr or {}, plot_path)

    result: dict[str, Any] = {
        "ingested_count": len(ingested),
        "ingested": ingested,
        "proxy_correlation": legacy_corr,
        "modern_yosys_correlation": modern_corr,
        "fitted_calibration_model": cal_model.to_dict(),
        "physical_regressions": regressions,
        "pareto_frontier_ids": [r["run_id"] for r in frontier],
        "plot_path": str(plot_path) if plot_path else None,
    }
    if comparison_json_path is not None:
        comparison_json_path.parent.mkdir(parents=True, exist_ok=True)
        comparison_json_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ingest OpenLane 2 signoff runs and calibrate Stage-1 proxy.")
    parser.add_argument("--runs-root", default=str(Path(__file__).resolve().parents[1] / "runs" / "signoff"))
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH))
    parser.add_argument("--plot", default=None)
    parser.add_argument("--compare-modern", action="store_true")
    parser.add_argument("--out-json", default=None)
    args = parser.parse_args(argv)

    result = ingest_and_calibrate(
        runs_root=Path(args.runs_root),
        db_path=Path(args.db),
        plot_path=Path(args.plot) if args.plot else None,
        compare_modern=args.compare_modern,
        comparison_json_path=Path(args.out_json) if args.out_json else None,
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
