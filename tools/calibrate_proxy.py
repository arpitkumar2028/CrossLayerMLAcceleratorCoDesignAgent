"""Standalone OpenLane 2 signoff ingestion and Phase-4 proxy calibration comparison.

Reads verified OpenLane 2 `final/metrics.json` reports strictly via `tools.parsers`,
compares **legacy Stage-1 Yosys 0.9** vs **modern OpenLane 2 Yosys (`06-yosys-synthesis/reports/stat.json`)**
against real post-PnR silicon area/cell counts, fits the calibrated linear model used by
`tools.pareto_gate`, and emits a clean before-vs-after calibration figure.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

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
    """Return all `**/final/metrics.json` files under `runs_root`."""
    if not runs_root.is_dir():
        return []
    return sorted(runs_root.glob("**/final/metrics.json"))


def read_modern_yosys_stat(run_dir: Path) -> dict[str, Any] | None:
    """Read modern Yosys `06-yosys-synthesis/reports/stat.json` emitted by OpenLane 2."""
    stat_path = run_dir / "06-yosys-synthesis" / "reports" / "stat.json"
    if not stat_path.is_file():
        return None
    raw = json.loads(stat_path.read_text(encoding="utf-8"))
    design = raw.get("design") or {}
    if isinstance(design.get("area"), (int, float)) and isinstance(design.get("num_cells"), (int, float)):
        return {
            "area_um2": float(design["area"]),
            "cell_count": int(design["num_cells"]),
        }
    return None


def compute_correlation(pairs: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute Spearman rho and MAPE comparing Stage-1 proxy area/cells vs Stage-2 signoff."""
    if len(pairs) < 2:
        return {"sample_count": len(pairs), "note": "Need at least 2 paired runs for correlation."}

    p_area = [p["proxy_area_um2"] for p in pairs]
    s_area = [p["signoff_area_um2"] for p in pairs]
    p_cells = [p["proxy_cell_count"] for p in pairs]
    s_cells = [p["signoff_cell_count"] for p in pairs]

    rho_area, _ = spearmanr(p_area, s_area)
    rho_cells, _ = spearmanr(p_cells, s_cells)

    area_pct_errs = [abs(pa - sa) / sa * 100.0 for pa, sa in zip(p_area, s_area) if sa > 0]
    cell_pct_errs = [abs(pc - sc) / sc * 100.0 for pc, sc in zip(p_cells, s_cells) if sc > 0]

    return {
        "sample_count": len(pairs),
        "area_spearman_rho": round(float(rho_area), 4),
        "cell_count_spearman_rho": round(float(rho_cells), 4),
        "area_mape_pct": round(sum(area_pct_errs) / len(area_pct_errs), 2) if area_pct_errs else None,
        "cell_count_mape_pct": round(sum(cell_pct_errs) / len(cell_pct_errs), 2) if cell_pct_errs else None,
    }


def _save_pareto_plot(pairs: list[dict[str, Any]], out_path: Path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig, axes = plt.subplots(1, 2, figsize=(11, 4.5))

    ax0 = axes[0]
    x_max_0 = max(p["proxy_area_um2"] for p in pairs)
    for p in pairs:
        ax0.scatter(p["proxy_area_um2"], p["signoff_area_um2"], s=90)
        is_right = p["proxy_area_um2"] >= x_max_0 * 0.99
        ax0.annotate(
            p["label"],
            (p["proxy_area_um2"], p["signoff_area_um2"]),
            xytext=(-8 if is_right else 8, 6),
            textcoords="offset points",
            ha="right" if is_right else "left",
            fontsize=8,
        )
    ax0.margins(x=0.14, y=0.14)
    ax0.set_xlabel("Stage-1 Yosys Area (um^2)")
    ax0.set_ylabel("Stage-2 OpenLane 2 Instance Area (um^2)")
    ax0.set_title("Proxy vs Signoff Area Calibration")
    ax0.grid(True, alpha=0.3)

    ax1 = axes[1]
    x_max_1 = max(p["signoff_area_um2"] for p in pairs)
    sc = ax1.scatter(
        [p["signoff_area_um2"] for p in pairs],
        [p["total_power_mw"] for p in pairs],
        c=[p["wns_ns"] for p in pairs],
        s=110,
        cmap="viridis",
    )
    for p in pairs:
        is_right = p["signoff_area_um2"] >= x_max_1 * 0.99
        ax1.annotate(
            f"{p['label']} (WNS {p['wns_ns']:+.2f}ns)",
            (p["signoff_area_um2"], p["total_power_mw"]),
            xytext=(-8 if is_right else 8, 6),
            textcoords="offset points",
            ha="right" if is_right else "left",
            fontsize=8,
        )
    ax1.margins(x=0.16, y=0.16)
    fig.colorbar(sc, ax=ax1, label="Setup WNS (ns)")
    ax1.set_xlabel("Post-PnR Instance Area (um^2)")
    ax1.set_ylabel("Total Power (mW)")
    ax1.set_title("Sky130 Signoff Pareto Frontier")
    ax1.grid(True, alpha=0.3)

    fig.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)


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

    # Panel 1: Legacy Yosys 0.9 vs Modern Yosys
    ax0 = axes[0]
    all_vals = [p["signoff_area_um2"] for p in modern_pairs] + [p["proxy_area_um2"] for p in legacy_pairs + modern_pairs]
    lo, hi = min(all_vals) * 0.9, max(all_vals) * 1.08
    ax0.plot([lo, hi], [lo, hi], "--", color="gray", linewidth=1, label="Ideal (y = x)")
    ax0.scatter(
        [p["proxy_area_um2"] for p in legacy_pairs],
        [p["signoff_area_um2"] for p in legacy_pairs],
        s=95,
        marker="s",
        color="#d95f02",
        label=f"Yosys 0.9 (rho={legacy_stats['area_spearman_rho']}, MAPE={legacy_stats['area_mape_pct']}%)",
    )
    ax0.scatter(
        [p["proxy_area_um2"] for p in modern_pairs],
        [p["signoff_area_um2"] for p in modern_pairs],
        s=105,
        marker="o",
        color="#1b9e77",
        label=f"Modern Yosys (rho={modern_stats['area_spearman_rho']}, MAPE={modern_stats['area_mape_pct']}%)",
    )
    for p in modern_pairs:
        short = p["label"].replace("_l8_v16", "").replace("_parallel_tree", "_par")
        is_right = p["proxy_area_um2"] >= max(q["proxy_area_um2"] for q in modern_pairs) * 0.95
        ax0.annotate(
            short,
            (p["proxy_area_um2"], p["signoff_area_um2"]),
            xytext=(-8 if is_right else 8, 6),
            textcoords="offset points",
            ha="right" if is_right else "left",
            fontsize=8,
        )
    ax0.set_xlim(lo, hi)
    ax0.set_ylim(lo, hi)
    ax0.set_xlabel("Stage-1 Synthesis Area (um^2)")
    ax0.set_ylabel("Stage-2 Post-PnR Instance Area (um^2)")
    ax0.set_title("Phase-4 Calibration: Before vs After")
    ax0.legend(fontsize=7.5, loc="upper left")
    ax0.grid(True, alpha=0.3)

    # Panel 2: MAPE & Spearman comparison bar chart
    ax1 = axes[1]
    labels = ["Area MAPE (%)", "Cell MAPE (%)"]
    leg_vals = [legacy_stats["area_mape_pct"], legacy_stats["cell_count_mape_pct"]]
    mod_vals = [modern_stats["area_mape_pct"], modern_stats["cell_count_mape_pct"]]
    x = [0, 1]
    w = 0.34
    b1 = ax1.bar([i - w / 2 for i in x], leg_vals, width=w, color="#d95f02", label="Yosys 0.9 (apt)")
    b2 = ax1.bar([i + w / 2 for i in x], mod_vals, width=w, color="#1b9e77", label="Modern Yosys (OL2)")
    ax1.bar_label(b1, fmt="%.1f%%", fontsize=8)
    ax1.bar_label(b2, fmt="%.1f%%", fontsize=8)
    ax1.set_xticks(x)
    ax1.set_xticklabels(labels)
    ax1.set_ylabel("Mean Absolute Percentage Error (%)")
    ax1.set_title("Proxy Error Reduction")
    ax1.legend(fontsize=8)
    ax1.margins(y=0.18)
    ax1.grid(True, axis="y", alpha=0.3)

    # Panel 3: Sky130 Post-PnR Pareto Frontier
    ax2 = axes[2]
    x_max_2 = max(p["signoff_area_um2"] for p in modern_pairs)
    sc = ax2.scatter(
        [p["signoff_area_um2"] for p in modern_pairs],
        [p["total_power_mw"] for p in modern_pairs],
        c=[p["wns_ns"] for p in modern_pairs],
        s=115,
        cmap="viridis",
    )
    for p in modern_pairs:
        short = p["label"].replace("_l8_v16", "").replace("_parallel_tree", "_par")
        is_right = p["signoff_area_um2"] >= x_max_2 * 0.95
        ax2.annotate(
            f"{short}\n(WNS {p['wns_ns']:+.2f}ns)",
            (p["signoff_area_um2"], p["total_power_mw"]),
            xytext=(-8 if is_right else 8, 6),
            textcoords="offset points",
            ha="right" if is_right else "left",
            fontsize=8,
        )
    ax2.margins(x=0.18, y=0.2)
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
                }
            )

    legacy_corr = compute_correlation(legacy_pairs)
    modern_corr = compute_correlation(modern_pairs) if modern_pairs else None
    frontier = get_pareto_frontier(
        stage="signoff",
        minimize=("area_um2", "total_power_mw"),
        maximize=("wns_ns",),
        db_path=db_path,
    )

    active_pairs = modern_pairs if (compare_modern and len(modern_pairs) >= 2) else legacy_pairs
    cal_model = fit_calibration_model(
        [(p["proxy_area_um2"], p["signoff_area_um2"], p["proxy_cell_count"], p["signoff_cell_count"]) for p in active_pairs]
    )

    if plot_path is not None:
        if compare_modern and len(modern_pairs) >= 2 and len(legacy_pairs) >= 2:
            _save_comparison_plot(legacy_pairs, modern_pairs, legacy_corr, modern_corr or {}, plot_path)
        elif len(legacy_pairs) >= 2:
            _save_pareto_plot(legacy_pairs, plot_path)

    result: dict[str, Any] = {
        "ingested_count": len(ingested),
        "ingested": ingested,
        "proxy_correlation": legacy_corr,
        "modern_yosys_correlation": modern_corr,
        "fitted_calibration_model": cal_model.to_dict(),
        "pareto_frontier_ids": [r["run_id"] for r in frontier],
        "plot_path": str(plot_path) if plot_path else None,
    }
    if comparison_json_path is not None:
        comparison_json_path.parent.mkdir(parents=True, exist_ok=True)
        comparison_json_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ingest standalone OpenLane 2 signoff runs and calibrate Stage-1 proxy.")
    parser.add_argument("--runs-root", default=str(Path(__file__).resolve().parents[1] / "runs" / "signoff"))
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH))
    parser.add_argument("--plot", default=None)
    parser.add_argument("--compare-modern", action="store_true", help="Compare legacy Yosys 0.9 vs modern OpenLane 2 Yosys")
    parser.add_argument("--out-json", default=None, help="Optional JSON report output path")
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
