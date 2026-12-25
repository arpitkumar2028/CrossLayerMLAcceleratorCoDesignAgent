"""Phase-4 calibrated proxy-to-signoff Pareto promotion gate.

Decides whether a Stage-1 proxy candidate deserves expensive Stage-2 OpenLane 2
PnR based on:
1. Hard gates: `sim_passed == True`, `floorplan_ok != False`, valid numeric metrics.
2. Calibrated scaling: linear fit (`signoff_area = slope * proxy_area + intercept`)
   and residual uncertainty margin learned strictly from paired runs in `memory/runs.db`.
3. Non-dominance check with uncertainty slack so near-frontier candidates are not
   prematurely dropped while clearly dominated candidates skip costly PnR.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from memory.db import DEFAULT_DB_PATH, connect, get_pareto_frontier, init_db


@dataclass(frozen=True)
class CalibrationModel:
    sample_count: int
    area_slope: float
    area_intercept: float
    area_mape_pct: float
    cell_scale_ratio: float
    uncertainty_pct: float
    calibrated: bool

    def predict_area(self, proxy_area_um2: float) -> float:
        return max(0.0, self.area_slope * proxy_area_um2 + self.area_intercept)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_count": self.sample_count,
            "area_slope": round(self.area_slope, 6),
            "area_intercept": round(self.area_intercept, 2),
            "area_mape_pct": round(self.area_mape_pct, 2),
            "cell_scale_ratio": round(self.cell_scale_ratio, 4),
            "uncertainty_pct": round(self.uncertainty_pct, 2),
            "calibrated": self.calibrated,
        }


def fit_calibration_model(
    pairs: list[tuple[float, float, int, int]],
    *,
    min_uncertainty_pct: float = 5.0,
) -> CalibrationModel:
    """Fit linear area mapping from `(proxy_area, signoff_area, proxy_cells, signoff_cells)`."""
    n = len(pairs)
    if n < 2:
        return CalibrationModel(
            sample_count=n,
            area_slope=1.0,
            area_intercept=0.0,
            area_mape_pct=0.0,
            cell_scale_ratio=1.0,
            uncertainty_pct=max(20.0, min_uncertainty_pct),
            calibrated=False,
        )

    xs = [p[0] for p in pairs]
    ys = [p[1] for p in pairs]
    x_mean = sum(xs) / n
    y_mean = sum(ys) / n
    denom = sum((x - x_mean) ** 2 for x in xs)
    if denom <= 0.0:
        slope = 1.0
        intercept = y_mean - x_mean
    else:
        slope = sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys)) / denom
        intercept = y_mean - slope * x_mean

    # Raw MAPE after calibration fit (or raw proxy if negative slope degenerates)
    if slope <= 0.0:
        slope = 1.0
        intercept = 0.0
    errs = [abs((slope * x + intercept) - y) / y * 100.0 for x, y in zip(xs, ys) if y > 0]
    mape = sum(errs) / len(errs) if errs else 0.0
    cell_ratios = [sc / pc for _, _, pc, sc in pairs if pc > 0]
    cell_scale = sum(cell_ratios) / len(cell_ratios) if cell_ratios else 1.0

    # Conservative uncertainty band = max(1.25 * calibrated MAPE, min_uncertainty_pct)
    uncertainty = max(min_uncertainty_pct, mape * 1.25)
    return CalibrationModel(
        sample_count=n,
        area_slope=slope,
        area_intercept=intercept,
        area_mape_pct=mape,
        cell_scale_ratio=cell_scale,
        uncertainty_pct=uncertainty,
        calibrated=True,
    )


def load_calibration_from_db(db_path: Path = DEFAULT_DB_PATH) -> CalibrationModel:
    """Build CalibrationModel strictly from paired proxy+signoff rows in `runs.db`."""
    init_db(db_path)
    with connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT proxy_metrics_json, signoff_metrics_json
            FROM runs
            WHERE stage = 'signoff'
              AND proxy_metrics_json IS NOT NULL
              AND signoff_metrics_json IS NOT NULL
            ORDER BY run_id ASC
            """
        ).fetchall()

    pairs: list[tuple[float, float, int, int]] = []
    for row in rows:
        pm = json.loads(row["proxy_metrics_json"])
        sm = json.loads(row["signoff_metrics_json"])
        pa = pm.get("area_um2")
        sa = sm.get("area_um2")
        pc = pm.get("cell_count")
        sc = sm.get("cell_count")
        if all(isinstance(v, (int, float)) for v in (pa, sa, pc, sc)):
            pairs.append((float(pa), float(sa), int(pc), int(sc)))
    return fit_calibration_model(pairs)


def _dominates_with_margin(
    incumbent: dict[str, float],
    candidate: dict[str, float],
    *,
    minimize: tuple[str, ...],
    maximize: tuple[str, ...],
    margin_frac: float,
    uncertain_keys: tuple[str, ...] = ("area_um2", "est_total_energy_pj"),
) -> bool:
    """Return True if `incumbent` dominates `candidate` even after giving uncertain objectives slack."""
    strictly_better = False
    for key in minimize:
        slack = margin_frac if key in uncertain_keys else 0.0
        cand_best = candidate[key] * (1.0 - slack)
        if incumbent[key] > cand_best:
            return False
        if incumbent[key] < cand_best:
            strictly_better = True
    for key in maximize:
        slack = margin_frac if key in uncertain_keys else 0.0
        cand_best = candidate[key] * (1.0 + slack)
        if incumbent[key] < cand_best:
            return False
        if incumbent[key] > cand_best:
            strictly_better = True
    return strictly_better


def evaluate_promotion(
    proxy_metrics: dict[str, Any],
    *,
    frontier_runs: list[dict[str, Any]],
    calibration: CalibrationModel,
    minimize: tuple[str, ...] = ("area_um2", "est_total_energy_pj", "est_total_cycles"),
    maximize: tuple[str, ...] = ("quant_accuracy",),
    uncertain_keys: tuple[str, ...] = ("area_um2", "est_total_energy_pj"),
    min_accuracy: float = 0.0,
) -> dict[str, Any]:
    """Return strict promotion decision for a Stage-1 proxy candidate."""
    if proxy_metrics.get("sim_passed") is not True:
        return {
            "promote": False,
            "reason": "Blocked at gate: sim_passed is not True.",
            "calibrated_area_um2": None,
            "uncertainty_pct": round(calibration.uncertainty_pct, 2),
            "dominated_by_run_ids": [],
        }

    if proxy_metrics.get("floorplan_ok") is False:
        return {
            "promote": False,
            "reason": "Blocked at gate: macro floorplan guardrail failed.",
            "calibrated_area_um2": None,
            "uncertainty_pct": round(calibration.uncertainty_pct, 2),
            "dominated_by_run_ids": [],
        }

    raw_area = proxy_metrics.get("area_um2")
    if not isinstance(raw_area, (int, float)):
        return {
            "promote": False,
            "reason": "Blocked at gate: missing numeric proxy area_um2.",
            "calibrated_area_um2": None,
            "uncertainty_pct": round(calibration.uncertainty_pct, 2),
            "dominated_by_run_ids": [],
        }

    cal_area = calibration.predict_area(float(raw_area))
    cand_acc = proxy_metrics.get("quant_accuracy")
    if isinstance(cand_acc, (int, float)) and float(cand_acc) < min_accuracy:
        return {
            "promote": False,
            "reason": f"Blocked at gate: quant_accuracy {float(cand_acc):.3f} < min_accuracy {min_accuracy:.3f}.",
            "calibrated_area_um2": round(cal_area, 2),
            "uncertainty_pct": round(calibration.uncertainty_pct, 2),
            "dominated_by_run_ids": [],
        }

    # Build candidate objective vector using calibrated area when comparing
    cand_vec: dict[str, float] = {}
    required = (*minimize, *maximize)
    for key in required:
        val = cal_area if key == "area_um2" else proxy_metrics.get(key)
        if not isinstance(val, (int, float)):
            return {
                "promote": False,
                "reason": f"Blocked at gate: missing numeric objective '{key}'.",
                "calibrated_area_um2": round(cal_area, 2),
                "uncertainty_pct": round(calibration.uncertainty_pct, 2),
                "dominated_by_run_ids": [],
            }
        cand_vec[key] = float(val)

    margin_frac = calibration.uncertainty_pct / 100.0
    dominators: list[int] = []
    for run in frontier_runs:
        pm = run.get("proxy_metrics") or {}
        inc_area = pm.get("area_um2")
        if not isinstance(inc_area, (int, float)):
            continue
        inc_vec: dict[str, float] = {}
        ok = True
        for key in required:
            val = calibration.predict_area(float(inc_area)) if key == "area_um2" else pm.get(key)
            if not isinstance(val, (int, float)):
                ok = False
                break
            inc_vec[key] = float(val)
        if not ok:
            continue
        if _dominates_with_margin(
            inc_vec,
            cand_vec,
            minimize=minimize,
            maximize=maximize,
            margin_frac=margin_frac,
            uncertain_keys=uncertain_keys,
        ):
            dominators.append(int(run["run_id"]))

    if dominators:
        return {
            "promote": False,
            "reason": (
                f"Skipped Stage-2 PnR: dominated even with +/-{calibration.uncertainty_pct:.1f}% "
                f"uncertainty slack by run(s) {dominators}."
            ),
            "calibrated_area_um2": round(cal_area, 2),
            "uncertainty_pct": round(calibration.uncertainty_pct, 2),
            "dominated_by_run_ids": dominators,
        }

    return {
        "promote": True,
        "reason": (
            f"Promote to Stage-2 PnR: non-dominated under +/-{calibration.uncertainty_pct:.1f}% "
            f"calibrated uncertainty band (est. post-PnR area {cal_area:.1f} um2)."
        ),
        "calibrated_area_um2": round(cal_area, 2),
        "uncertainty_pct": round(calibration.uncertainty_pct, 2),
        "dominated_by_run_ids": [],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate whether a Stage-1 run should promote to Stage-2 PnR.")
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH))
    parser.add_argument("--run-id", type=int, required=True, help="Stage-1 proxy run_id to check")
    parser.add_argument("--min-accuracy", type=float, default=0.0)
    args = parser.parse_args(argv)

    db_path = Path(args.db)
    init_db(db_path)
    with connect(db_path) as conn:
        row = conn.execute("SELECT run_id, proxy_metrics_json FROM runs WHERE run_id = ?", (args.run_id,)).fetchone()
    if row is None or row["proxy_metrics_json"] is None:
        print(json.dumps({"error": f"No proxy metrics found for run_id={args.run_id}"}))
        return 1

    cal = load_calibration_from_db(db_path)
    frontier = [
        r
        for r in get_pareto_frontier(
            stage="proxy",
            minimize=("area_um2", "est_total_energy_pj", "est_total_cycles"),
            maximize=("quant_accuracy",),
            db_path=db_path,
        )
        if int(r["run_id"]) != args.run_id
    ]
    decision = evaluate_promotion(
        json.loads(row["proxy_metrics_json"]),
        frontier_runs=frontier,
        calibration=cal,
        min_accuracy=args.min_accuracy,
    )
    print(json.dumps({"run_id": args.run_id, "calibration": cal.to_dict(), "decision": decision}, indent=2))
    return 0 if decision["promote"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
