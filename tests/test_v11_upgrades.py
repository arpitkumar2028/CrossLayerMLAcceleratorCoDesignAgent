"""Tests for v1.1 upgrades: formal equivalence, RTL timing/antenna recipes, and hybrid benchmark helpers."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from agents.rtl_recipes import recommend_closure_recipes
from benchmarks.suite_v1.hybrid_benchmark import _estimate_proxy_area_um2, _merge_delta, BASELINE_CFG
from tools.formal_equiv import run_yosys_equiv
from tools.gen_openlane_cfg import build_openlane_config

ROOT = Path(__file__).resolve().parents[1]


def test_rtl_closure_recipes_timing_and_antenna() -> None:
    recs = recommend_closure_recipes(wns_ns=-1.8, arch_sel=1, num_lanes=8, antenna_violations=18)
    ids = {r.recipe_id for r in recs}
    assert "pipeline_mac_reduction" in ids
    assert "reduce_lane_fanout" in ids
    assert "antenna_diode_closure" in ids

    cfg, _ = build_openlane_config(repo_root=ROOT, design="accel_tile_wb", antenna_closure=True)
    assert cfg["GRT_ANTENNA_ITERS"] == 10
    assert cfg["RUN_HEURISTIC_DIODE_INSERTION"] is True
    assert cfg["RUN_ANTENNA_CHECK"] is True
    assert cfg["ERROR_ON_MAGIC_DRC"] is True
    assert cfg["ERROR_ON_LVS_ERROR"] is True


def test_hybrid_benchmark_config_merge_and_area_anchor() -> None:
    cfg = _merge_delta(BASELINE_CFG, {"precision_bits": 1, "num_lanes": 8, "vec_len": 16, "arch_sel": 1})
    assert 35_000.0 <= _estimate_proxy_area_um2(cfg) <= 45_000.0


@pytest.mark.skipif(shutil.which("yosys") is None, reason="yosys not installed in this environment")
def test_yosys_formal_equiv_proves_refactor_and_catches_corner_bug(tmp_path: Path) -> None:
    mac_path = ROOT / "benchmarks" / "rtl" / "accel_mac_unit.v"
    src = mac_path.read_text(encoding="utf-8")

    eq_v = tmp_path / "mac_eq.v"
    eq_v.write_text(src.replace("sa * sw", "sw * sa"), encoding="utf-8")
    res_ok = run_yosys_equiv(
        gold_files=[mac_path],
        gate_files=[eq_v],
        top_module="accel_mac_unit",
        params={"PRECISION_BITS": 4},
    )
    assert res_ok.passed is True
    assert res_ok.status == "proven"

    bad_v = tmp_path / "mac_bad.v"
    bad_v.write_text(
        src.replace("sa * sw", "(sa == -4'sd8 && sw == -4'sd8) ? 16'sd63 : (sa * sw)"),
        encoding="utf-8",
    )
    res_bad = run_yosys_equiv(
        gold_files=[mac_path],
        gate_files=[bad_v],
        top_module="accel_mac_unit",
        params={"PRECISION_BITS": 4},
    )
    assert res_bad.passed is False
    assert res_bad.status == "failed"
