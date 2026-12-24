"""Unit tests for strict EDA log parsers and runner timeout/error behavior."""

from pathlib import Path
import sys

import pytest

from tools import parsers
from tools.eda_runner import run_stage

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def test_parse_cocotb_xml_pass():
    metrics = parsers.parse_cocotb_xml(FIXTURES / "cocotb_pass.xml")
    assert metrics["sim_passed"] is True
    assert metrics["tests_total"] == 2
    assert metrics["tests_passed"] == 2
    assert metrics["tests_failed"] == 0


def test_parse_yosys_stat_fixture():
    text = (FIXTURES / "yosys_stat.log").read_text(encoding="utf-8")
    metrics = parsers.parse_yosys_stat(text)
    assert metrics["cell_count"] == 420
    assert metrics["ff_count"] == 32
    assert metrics["area_um2"] == pytest.approx(3120.5)


def test_parse_sta_power_drc_fixtures():
    sta = parsers.parse_sta_report((FIXTURES / "opensta_metrics.rpt").read_text(encoding="utf-8"))
    assert sta == {"wns_ns": 1.24, "tns_ns": 0.0}

    pwr = parsers.parse_power_report((FIXTURES / "opensta_power.rpt").read_text(encoding="utf-8"))
    assert pwr["total_power_mw"] == pytest.approx(2.005)

    drc = parsers.parse_drc_report((FIXTURES / "magic_drc.rpt").read_text(encoding="utf-8"))
    assert drc == {"drc_count": 0}


def test_parse_yosys_top_module_and_iverilog_tb():
    yosys_top = """   Number of cells:                100
     sky130_fd_sc_hd__dfxtp_1       16
   Chip area for top module '\\accel_tile_wb': 12345.678900
"""
    parsed = parsers.parse_yosys_stat(yosys_top)
    assert parsed["cell_count"] == 100
    assert parsed["ff_count"] == 16
    assert parsed["area_um2"] == pytest.approx(12345.6789)

    tb_pass = """STATS: impl=1 precision=4 lanes=8 vec=16 cycles=1
SUMMARY: 65 checks total, 0 errors total
PASS (IMPL=1): accel_tile_wb matched golden model
"""
    sim = parsers.parse_iverilog_tb(tb_pass)
    assert sim == {
        "impl": 1,
        "tests_total": 65,
        "tests_passed": 65,
        "tests_failed": 0,
        "sim_passed": True,
        "precision_bits": 4,
        "num_lanes": 8,
        "vec_len": 16,
        "latency_cycles": 1,
    }

    tb_fail = """Test 2 (Wishbone tile): 512 checks total, 3 errors total
FAIL (IMPL=0): 3 errors
"""
    sim_fail = parsers.parse_iverilog_tb(tb_fail)
    assert sim_fail["sim_passed"] is False
    assert sim_fail["tests_failed"] == 3

    with pytest.raises(parsers.ParseError):
        parsers.parse_iverilog_tb("incomplete sim output")


def test_missing_metrics_raise_parse_error():
    with pytest.raises(parsers.ParseError):
        parsers.parse_yosys_stat("no stats here")
    with pytest.raises(parsers.ParseError):
        parsers.parse_sta_report("timing ok!")
    with pytest.raises(parsers.ParseError):
        parsers.parse_power_report("empty report")
    with pytest.raises(parsers.ParseError):
        parsers.parse_drc_report("clean")


def test_runner_synth_strict_parse_failure(tmp_path):
    summary = run_stage(
        "synth",
        [sys.executable, "-c", "print('hello without yosys stat')"],
        cwd=tmp_path,
        run_dir=tmp_path / "run",
        timeout_s=10.0,
    )
    assert summary.ok is False
    assert summary.error is not None
    assert "parse error" in summary.error.lower()


def test_runner_timeout(tmp_path):
    summary = run_stage(
        "sim",
        [sys.executable, "-c", "import time; time.sleep(5)"],
        cwd=tmp_path,
        run_dir=tmp_path / "run",
        timeout_s=0.3,
    )
    assert summary.ok is False
    assert summary.timed_out is True
    assert summary.returncode is None
