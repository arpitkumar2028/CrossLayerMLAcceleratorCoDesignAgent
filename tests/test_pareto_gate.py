"""Unit tests for Phase-4 calibrated Pareto promotion gate."""

import pytest

from tools.pareto_gate import evaluate_promotion, fit_calibration_model


def test_fit_calibration_model_perfect_linear():
    pairs = [
        (40_000.0, 44_000.0, 3_000, 4_500),
        (60_000.0, 66_000.0, 4_500, 6_750),
        (100_000.0, 110_000.0, 8_000, 12_000),
    ]
    cal = fit_calibration_model(pairs)
    assert cal.calibrated is True
    assert cal.area_slope == pytest.approx(1.1)
    assert cal.area_intercept == pytest.approx(0.0, abs=1e-6)
    assert cal.area_mape_pct == pytest.approx(0.0, abs=1e-6)
    assert cal.cell_scale_ratio == pytest.approx(1.5)
    assert cal.predict_area(50_000.0) == pytest.approx(55_000.0)


def test_gate_blocks_failed_sim_and_bad_floorplan():
    cal = fit_calibration_model([(40_000.0, 40_000.0, 3_000, 4_500), (80_000.0, 80_000.0, 6_000, 9_000)])
    bad_sim = evaluate_promotion({"sim_passed": False, "area_um2": 10_000.0}, frontier_runs=[], calibration=cal)
    assert bad_sim["promote"] is False

    bad_fp = evaluate_promotion(
        {"sim_passed": True, "floorplan_ok": False, "area_um2": 10_000.0},
        frontier_runs=[],
        calibration=cal,
    )
    assert bad_fp["promote"] is False


def test_gate_promotes_nondominated_and_skips_dominated():
    cal = fit_calibration_model(
        [(39_839.5, 40_441.3, 3_413, 5_189), (55_334.3, 64_335.5, 4_526, 7_660), (163_982.3, 149_919.0, 15_676, 22_436)]
    )
    frontier = [
        {
            "run_id": 1,
            "proxy_metrics": {
                "area_um2": 55_334.3,
                "est_total_energy_pj": 180.0,
                "est_total_cycles": 2,
                "quant_accuracy": 0.99,
            },
        }
    ]
    dominated = evaluate_promotion(
        {
            "sim_passed": True,
            "floorplan_ok": True,
            "area_um2": 163_982.3,
            "est_total_energy_pj": 450.0,
            "est_total_cycles": 8,
            "quant_accuracy": 0.95,
        },
        frontier_runs=frontier,
        calibration=cal,
    )
    assert dominated["promote"] is False
    assert dominated["dominated_by_run_ids"] == [1]

    tradeoff = evaluate_promotion(
        {
            "sim_passed": True,
            "floorplan_ok": True,
            "area_um2": 39_839.5,
            "est_total_energy_pj": 75.0,
            "est_total_cycles": 2,
            "quant_accuracy": 0.70,
        },
        frontier_runs=frontier,
        calibration=cal,
    )
    assert tradeoff["promote"] is True
