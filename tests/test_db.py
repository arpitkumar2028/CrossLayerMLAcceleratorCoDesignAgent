"""Unit tests for memory/db.py SQLite tracking and Pareto selection."""

from memory.db import (
    get_pareto_frontier,
    get_run,
    init_db,
    list_runs,
    record_guardrail_event,
    record_run,
)


def test_db_roundtrip_and_pareto(tmp_path):
    db_file = tmp_path / "runs.db"
    init_db(db_file)

    r1 = record_run(
        stage="signoff",
        status="accepted",
        config={"weight_bits": 1, "num_neurons": 16},
        signoff_metrics={"area_um2": 1000.0, "total_power_mw": 2.0, "wns_ns": 0.5},
        wall_time_s=12.5,
        git_diff_hash="abc123",
        reason="baseline",
        db_path=db_file,
    )
    # Dominated by r1 (worse area & power, worse wns)
    r2 = record_run(
        parent_run_id=r1,
        stage="signoff",
        status="accepted",
        config={"weight_bits": 4, "num_neurons": 16},
        signoff_metrics={"area_um2": 1500.0, "total_power_mw": 3.0, "wns_ns": 0.2},
        db_path=db_file,
    )
    # Non-dominated trade-off (lower power, slightly higher area)
    r3 = record_run(
        parent_run_id=r1,
        stage="signoff",
        status="accepted",
        config={"weight_bits": 1, "num_neurons": 8},
        signoff_metrics={"area_um2": 1100.0, "total_power_mw": 1.4, "wns_ns": 0.8},
        db_path=db_file,
    )
    # Missing metric must be excluded from Pareto frontier (not imputed as 0)
    record_run(
        parent_run_id=r1,
        stage="signoff",
        status="accepted",
        config={"weight_bits": 1, "num_neurons": 4},
        signoff_metrics={"area_um2": 500.0, "total_power_mw": None, "wns_ns": 1.0},
        db_path=db_file,
    )

    record_guardrail_event(
        run_id=r2,
        rule_id="MACRO_DENSITY_HOTSPOT",
        severity="warn",
        message="Near density limit",
        db_path=db_file,
    )

    loaded = get_run(r1, db_path=db_file)
    assert loaded is not None
    assert loaded["config"]["weight_bits"] == 1
    assert loaded["signoff_metrics"]["area_um2"] == 1000.0
    assert len(list_runs(db_path=db_file)) == 4

    frontier_ids = {r["run_id"] for r in get_pareto_frontier(stage="signoff", db_path=db_file)}
    assert frontier_ids == {r1, r3}
