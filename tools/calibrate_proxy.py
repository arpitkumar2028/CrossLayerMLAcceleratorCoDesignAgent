"""Phase-2 OpenLane 2 signoff ingestion and Stage-1 proxy calibration.

Reads verified OpenLane 2 `final/metrics.json` reports strictly via `tools.parsers`,
records them into `memory/runs.db` as `stage='signoff'`, computes proxy-vs-signoff
Spearman rank correlation and error metrics, and prints the true Pareto frontier.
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
from tools.parsers import parse_file, parse_openlane_metrics_json

IMPL_NAMES = {0: "naive", 1: "addertree", 2: "tlg"}


def find_latest_complete_metrics(runs_dir: Path) -> Path | None:
    """Return newest `RUN_*/final/metrics.json` under an OpenLane 2 runs directory."""
    if not runs_dir.is_dir():
        return None
    candidates = sorted(
        (p / "final" / "metrics.json" for p in runs_dir.iterdir() if p.is_dir() and (p / "final" / "metrics.json").is_file()),
        key=lambda p: p.parent.parent.name,
        reverse=True,
    )
    return candidates[0] if candidates else None


def _latest_proxy_run(impl: int, db_path: Path) -> dict[str, Any] | None:
    name = IMPL_NAMES[impl]
    with connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT run_id, proxy_metrics_json
            FROM runs
            WHERE stage = 'proxy' AND hypothesis_id = ? AND proxy_metrics_json IS NOT NULL
            ORDER BY run_id DESC LIMIT 1
            """,
            (f"stage1_impl_{impl}_{name}",),
        ).fetchone()
    if row is None:
        return None
    return {"run_id": int(row["run_id"]), "proxy_metrics": json.loads(row["proxy_metrics_json"])}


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

    # Left: Proxy vs Signoff Instance Area
    ax0 = axes[0]
    x_max_0 = max(p["proxy_area_um2"] for p in pairs)
    for p in pairs:
        ax0.scatter(p["proxy_area_um2"], p["signoff_area_um2"], s=90)
        is_right = p["proxy_area_um2"] >= x_max_0 * 0.99
        ha = "right" if is_right else ("left" if p["impl_name"] != "addertree" else "center")
        dx, dy = (-8, -12) if is_right else ((0, 10) if p["impl_name"] == "addertree" else (8, -4))
        ax0.annotate(
            p["impl_name"],
            (p["proxy_area_um2"], p["signoff_area_um2"]),
            xytext=(dx, dy),
            textcoords="offset points",
            ha=ha,
            fontsize=9,
        )
    ax0.margins(x=0.14, y=0.14)
    ax0.set_xlabel("Stage-1 Yosys Area (um^2)")
    ax0.set_ylabel("Stage-2 OpenLane 2 Instance Area (um^2)")
    ax0.set_title("Proxy vs Signoff Area Calibration")
    ax0.grid(True, alpha=0.3)

    # Right: Post-PnR Area vs Power (color = WNS)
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
            f"{p['impl_name']} (WNS {p['wns_ns']:+.2f}ns)",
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


def ingest_and_calibrate(
    *,
    baseline_repo: Path,
    db_path: Path = DEFAULT_DB_PATH,
    baseline_config_path: Path | None = None,
    plot_path: Path | None = None,
) -> dict[str, Any]:
    init_db(db_path)
    base_cfg = (
        json.loads(baseline_config_path.read_text(encoding="utf-8"))
        if baseline_config_path and baseline_config_path.is_file()
        else {}
    )

    ingested: list[dict[str, Any]] = []
    pairs: list[dict[str, Any]] = []

    for impl, name in IMPL_NAMES.items():
        runs_dir = baseline_repo / "flow" / f"tile_wb_{name}" / "runs"
        metrics_path = find_latest_complete_metrics(runs_dir)
        if metrics_path is None:
            continue

        signoff = parse_file(metrics_path, parse_openlane_metrics_json)
        proxy_row = _latest_proxy_run(impl, db_path)
        proxy_metrics = proxy_row["proxy_metrics"] if proxy_row else None
        parent_id = proxy_row["run_id"] if proxy_row else None

        cfg = json.loads(json.dumps(base_cfg))
        cfg.setdefault("compute_tile", {})["neuron_impl"] = name
        cfg["compute_tile"]["impl_sel"] = impl

        signoff_ok = signoff["drc_count"] == 0 and signoff["lvs_error_count"] == 0 and signoff["wns_ns"] >= 0.0
        status = "accepted" if signoff_ok else "rejected"
        reason = (
            f"Ingested OpenLane 2 signoff ({metrics_path.parent.parent.name}): "
            f"area={signoff['area_um2']:.1f} um2, WNS={signoff['wns_ns']:+.3f} ns, "
            f"power={signoff['total_power_mw']:.3f} mW, DRC={signoff['drc_count']}, LVS={signoff['lvs_error_count']}"
        )

        # Avoid duplicate ingestion for the same exact metrics_path
        with connect(db_path) as conn:
            existing = conn.execute(
                "SELECT run_id FROM runs WHERE stage = 'signoff' AND log_dir = ?",
                (str(metrics_path.parent.parent),),
            ).fetchone()
        if existing is not None:
            run_id = int(existing["run_id"])
        else:
            run_id = record_run(
                parent_run_id=parent_id,
                hypothesis_id=f"signoff_impl_{impl}_{name}",
                stage="signoff",
                config=cfg,
                proxy_metrics=proxy_metrics,
                signoff_metrics=signoff,
                status=status,
                reason=reason,
                log_dir=str(metrics_path.parent.parent),
                db_path=db_path,
            )

        ingested.append({"run_id": run_id, "impl": impl, "impl_name": name, "status": status, "signoff": signoff})
        if proxy_metrics and isinstance(proxy_metrics.get("area_um2"), (int, float)) and isinstance(proxy_metrics.get("cell_count"), (int, float)):
            pairs.append(
                {
                    "impl": impl,
                    "impl_name": name,
                    "proxy_area_um2": float(proxy_metrics["area_um2"]),
                    "signoff_area_um2": float(signoff["area_um2"]),
                    "proxy_cell_count": int(proxy_metrics["cell_count"]),
                    "signoff_cell_count": int(signoff["cell_count"]),
                    "wns_ns": float(signoff["wns_ns"]),
                    "total_power_mw": float(signoff["total_power_mw"]),
                }
            )

    correlation = compute_correlation(pairs)
    frontier = get_pareto_frontier(
        stage="signoff",
        minimize=("area_um2", "total_power_mw"),
        maximize=("wns_ns",),
        db_path=db_path,
    )

    if plot_path is not None and len(pairs) >= 2:
        _save_pareto_plot(pairs, plot_path)

    return {
        "ingested_count": len(ingested),
        "ingested": ingested,
        "proxy_correlation": correlation,
        "pareto_frontier_ids": [r["run_id"] for r in frontier],
        "pareto_frontier": [
            {
                "run_id": r["run_id"],
                "hypothesis_id": r["hypothesis_id"],
                "area_um2": r["signoff_metrics"]["area_um2"],
                "total_power_mw": r["signoff_metrics"]["total_power_mw"],
                "wns_ns": r["signoff_metrics"]["wns_ns"],
                "drc_count": r["signoff_metrics"]["drc_count"],
                "lvs_error_count": r["signoff_metrics"]["lvs_error_count"],
            }
            for r in frontier
        ],
        "plot_path": str(plot_path) if plot_path and len(pairs) >= 2 else None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ingest OpenLane 2 signoff runs and calibrate Stage-1 proxy.")
    parser.add_argument("--baseline-repo", default=str(Path.home() / "synapse-v"))
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH))
    parser.add_argument("--config", default=str(Path(__file__).resolve().parents[1] / "benchmarks" / "baseline" / "config.json"))
    parser.add_argument("--plot", default=None, help="Optional PNG output path for Pareto & calibration chart")
    args = parser.parse_args(argv)

    result = ingest_and_calibrate(
        baseline_repo=Path(args.baseline_repo),
        db_path=Path(args.db),
        baseline_config_path=Path(args.config),
        plot_path=Path(args.plot) if args.plot else None,
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
