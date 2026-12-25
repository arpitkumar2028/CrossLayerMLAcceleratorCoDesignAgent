"""Unit tests for the standalone `codesign-worker` package and hardening."""

import sys

import pytest

from codesign_worker.cli import main as worker_main, run_smoke_job
from codesign_worker.exit_codes import ExitCode
from codesign_worker.runner import run_worker_stage
from codesign_worker.security import SecurityViolation, build_ro_pdk_mount, validate_command


def test_typed_exit_codes_contract():
    assert ExitCode.PASS == 0
    assert ExitCode.GUARDRAIL_BLOCK == 2
    assert ExitCode.PPA_REGRESSION == 3
    assert ExitCode.TIMEOUT == 4
    assert ExitCode.PARSE_ERROR == 5


def test_validate_command_blocks_shell_wrappers_and_strings():
    with pytest.raises(SecurityViolation):
        validate_command("echo unsafe")
    with pytest.raises(SecurityViolation):
        validate_command(["bash", "-c", "rm -rf /"])
    with pytest.raises(SecurityViolation):
        validate_command(["sh", "-c", "echo hi"])
    assert validate_command(["yosys", "-V"]) == ["yosys", "-V"]


def test_ro_pdk_mount_is_always_readonly(tmp_path):
    flags = build_ro_pdk_mount(tmp_path, "/pdk")
    assert flags[0] == "-v"
    assert flags[1].endswith(":/pdk:ro")


def test_worker_runner_enforces_ppa_regression_and_timeout(tmp_path):
    reg = run_worker_stage(
        "synth",
        [sys.executable, "-c", "print(\"   Number of cells: 50\\n   Chip area for top module 'm': 200.0\")"],
        cwd=tmp_path,
        run_dir=tmp_path / "r1",
        baseline_area_um2=100.0,
    )
    assert reg.ok is False
    assert reg.exit_code == ExitCode.PPA_REGRESSION

    tmo = run_worker_stage(
        "sim",
        [sys.executable, "-c", "import time; time.sleep(5)"],
        cwd=tmp_path,
        run_dir=tmp_path / "r2",
        timeout_s=0.3,
    )
    assert tmo.ok is False
    assert tmo.exit_code == ExitCode.TIMEOUT

    blk = run_worker_stage(
        "sim",
        ["bash", "-c", "echo hi"],
        cwd=tmp_path,
        run_dir=tmp_path / "r3",
    )
    assert blk.ok is False
    assert blk.exit_code == ExitCode.GUARDRAIL_BLOCK


def test_smoke_job_and_cli_exit_zero(tmp_path):
    out = tmp_path / "smoke.json"
    payload = run_smoke_job(out_json=out)
    assert payload["ok"] is True
    assert payload["exit_code"] == 0
    assert payload["security"]["shell_wrapper_blocked"] is True
    assert payload["security"]["guardrail_clock_relax_blocked"] is True
    assert payload["security"]["pdk_ro_mount_flags"][1].endswith(":ro")
    assert out.is_file()
    assert worker_main(["version"]) == 0
