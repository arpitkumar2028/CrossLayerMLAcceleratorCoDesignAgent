"""Hardened typed worker runner wrapping `tools.eda_runner` with ExitCode contracts."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from codesign_worker.exit_codes import ExitCode
from codesign_worker.security import SecurityViolation, run_hardened, validate_command
from tools import parsers

StageName = Literal["sim", "synth", "sta", "pnr"]


class WorkerJobResult(BaseModel):
    """Deterministic JSON result envelope returned by `codesign-worker`."""

    model_config = ConfigDict(extra="forbid")

    stage: StageName
    ok: bool
    exit_code: int
    exit_name: str
    returncode: int | None
    timed_out: bool = False
    wall_time_s: float = Field(ge=0.0)
    command: list[str]
    log_path: str | None = None
    metrics: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None


def run_worker_stage(
    stage: StageName,
    cmd: list[str],
    *,
    cwd: Path | str = ".",
    run_dir: Path | str = "runs/worker",
    timeout_s: float = 300.0,
    report_path: Path | str | None = None,
    power_report_path: Path | str | None = None,
    drc_report_path: Path | str | None = None,
    baseline_area_um2: float | None = None,
    allow_shell_wrappers: bool = False,
) -> WorkerJobResult:
    """Execute one EDA stage with subprocess hardening and typed ExitCode."""
    out_dir = Path(run_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / f"{stage}.log"

    try:
        argv = validate_command(cmd, allow_shell_wrappers=allow_shell_wrappers)
    except SecurityViolation as exc:
        return WorkerJobResult(
            stage=stage,
            ok=False,
            exit_code=int(ExitCode.GUARDRAIL_BLOCK),
            exit_name=ExitCode.GUARDRAIL_BLOCK.name,
            returncode=None,
            wall_time_s=0.0,
            command=[str(c) for c in cmd] if isinstance(cmd, (list, tuple)) else [str(cmd)],
            log_path=str(log_path),
            error=f"Security guardrail blocked command: {exc}",
        )

    res = run_hardened(argv, cwd=cwd, timeout_s=timeout_s, allow_shell_wrappers=allow_shell_wrappers)
    combined = f"$ {' '.join(argv)}\n\n--- STDOUT ---\n{res.stdout}\n--- STDERR ---\n{res.stderr}\n"
    log_path.write_text(combined, encoding="utf-8")

    if res.timed_out:
        return WorkerJobResult(
            stage=stage,
            ok=False,
            exit_code=int(ExitCode.TIMEOUT),
            exit_name=ExitCode.TIMEOUT.name,
            returncode=None,
            timed_out=True,
            wall_time_s=res.wall_time_s,
            command=argv,
            log_path=str(log_path),
            error=res.error,
        )

    if res.exit_code != ExitCode.PASS:
        return WorkerJobResult(
            stage=stage,
            ok=False,
            exit_code=int(res.exit_code),
            exit_name=res.exit_code.name,
            returncode=res.returncode,
            wall_time_s=res.wall_time_s,
            command=argv,
            log_path=str(log_path),
            error=res.error,
        )

    metrics: dict[str, Any] = {}
    try:
        if stage == "sim":
            if report_path is not None and str(report_path).endswith(".xml"):
                metrics.update(parsers.parse_cocotb_xml(report_path))
            else:
                src = Path(report_path).read_text(encoding="utf-8", errors="replace") if report_path else combined
                metrics.update(parsers.parse_iverilog_tb(src))
        elif stage == "synth":
            src = Path(report_path).read_text(encoding="utf-8", errors="replace") if report_path else combined
            metrics.update(parsers.parse_yosys_stat(src))
        elif stage == "sta":
            src = Path(report_path).read_text(encoding="utf-8", errors="replace") if report_path else combined
            metrics.update(parsers.parse_sta_report(src))
            if power_report_path is not None:
                metrics.update(parsers.parse_file(power_report_path, parsers.parse_power_report))
        elif stage == "pnr":
            if report_path is not None:
                if str(report_path).endswith(".json"):
                    metrics.update(parsers.parse_file(report_path, parsers.parse_openlane_metrics_json))
                else:
                    metrics.update(parsers.parse_file(report_path, parsers.parse_sta_report))
            if power_report_path is not None:
                metrics.update(parsers.parse_file(power_report_path, parsers.parse_power_report))
            if drc_report_path is not None:
                metrics.update(parsers.parse_file(drc_report_path, parsers.parse_drc_report))
    except parsers.ParseError as exc:
        return WorkerJobResult(
            stage=stage,
            ok=False,
            exit_code=int(ExitCode.PARSE_ERROR),
            exit_name=ExitCode.PARSE_ERROR.name,
            returncode=res.returncode,
            wall_time_s=res.wall_time_s,
            command=argv,
            log_path=str(log_path),
            metrics=metrics,
            error=f"Metric parse error: {exc}",
        )

    if stage == "sim" and metrics.get("sim_passed") is False:
        return WorkerJobResult(
            stage=stage,
            ok=False,
            exit_code=int(ExitCode.PPA_REGRESSION),
            exit_name=ExitCode.PPA_REGRESSION.name,
            returncode=res.returncode,
            wall_time_s=res.wall_time_s,
            command=argv,
            log_path=str(log_path),
            metrics=metrics,
            error="Simulation bit-exactness check failed.",
        )

    if baseline_area_um2 is not None and isinstance(metrics.get("area_um2"), (int, float)):
        if float(metrics["area_um2"]) > baseline_area_um2:
            return WorkerJobResult(
                stage=stage,
                ok=False,
                exit_code=int(ExitCode.PPA_REGRESSION),
                exit_name=ExitCode.PPA_REGRESSION.name,
                returncode=res.returncode,
                wall_time_s=res.wall_time_s,
                command=argv,
                log_path=str(log_path),
                metrics=metrics,
                error=f"PPA area regression: {metrics['area_um2']:.2f} > baseline {baseline_area_um2:.2f} um2",
            )

    if stage == "pnr":
        drc = metrics.get("drc_count")
        lvs = metrics.get("lvs_error_count")
        wns = metrics.get("wns_ns")
        if (isinstance(drc, int) and drc > 0) or (isinstance(lvs, int) and lvs > 0) or (isinstance(wns, (int, float)) and wns < 0.0):
            return WorkerJobResult(
                stage=stage,
                ok=False,
                exit_code=int(ExitCode.PPA_REGRESSION),
                exit_name=ExitCode.PPA_REGRESSION.name,
                returncode=res.returncode,
                wall_time_s=res.wall_time_s,
                command=argv,
                log_path=str(log_path),
                metrics=metrics,
                error=f"Signoff regression: drc={drc}, lvs={lvs}, wns_ns={wns}",
            )

    return WorkerJobResult(
        stage=stage,
        ok=True,
        exit_code=int(ExitCode.PASS),
        exit_name=ExitCode.PASS.name,
        returncode=res.returncode,
        wall_time_s=res.wall_time_s,
        command=argv,
        log_path=str(log_path),
        metrics=metrics,
    )
