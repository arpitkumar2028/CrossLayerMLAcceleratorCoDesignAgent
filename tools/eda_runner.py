"""Typed CLI wrappers for EDA stages (`sim`, `synth`, `sta`, `pnr`).

Executes commands with strict wall-clock timeouts, parses real tool logs via
`tools.parsers`, and emits a single compact JSON summary on stdout.
Missing metrics stay `None` (JSON `null`) and parse failures return explicit errors.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from tools import parsers

StageName = Literal["sim", "synth", "sta", "pnr"]


class RunSummary(BaseModel):
    """Strict output schema for every EDA runner invocation."""

    model_config = ConfigDict(extra="forbid")

    stage: StageName
    ok: bool
    returncode: int | None
    timed_out: bool = False
    wall_time_s: float = Field(ge=0.0)
    command: list[str]
    log_path: str | None = None
    metrics: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None


def _run_subprocess(
    cmd: list[str],
    *,
    cwd: Path,
    timeout_s: float,
    log_path: Path,
) -> tuple[int | None, bool, float, str]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            text=True,
            capture_output=True,
            timeout=timeout_s,
            check=False,
        )
        elapsed = time.monotonic() - start
        combined = f"$ {' '.join(cmd)}\n\n--- STDOUT ---\n{proc.stdout}\n--- STDERR ---\n{proc.stderr}\n"
        log_path.write_text(combined, encoding="utf-8")
        return proc.returncode, False, round(elapsed, 4), combined
    except subprocess.TimeoutExpired as exc:
        elapsed = time.monotonic() - start
        out = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        combined = f"$ {' '.join(cmd)}\n[TIMEOUT after {timeout_s}s]\n\n--- STDOUT ---\n{out}\n--- STDERR ---\n{err}\n"
        log_path.write_text(combined, encoding="utf-8")
        return None, True, round(elapsed, 4), combined


def run_stage(
    stage: StageName,
    cmd: list[str],
    *,
    cwd: Path | str = ".",
    run_dir: Path | str = "runs/latest",
    timeout_s: float = 300.0,
    report_path: Path | str | None = None,
    power_report_path: Path | str | None = None,
    drc_report_path: Path | str | None = None,
) -> RunSummary:
    """Execute one EDA stage and parse only verified metrics from its logs."""
    work_dir = Path(cwd).resolve()
    out_dir = Path(run_dir).resolve()
    log_path = out_dir / f"{stage}.log"

    returncode, timed_out, elapsed, combined_log = _run_subprocess(
        cmd,
        cwd=work_dir,
        timeout_s=timeout_s,
        log_path=log_path,
    )

    if timed_out:
        return RunSummary(
            stage=stage,
            ok=False,
            returncode=None,
            timed_out=True,
            wall_time_s=elapsed,
            command=cmd,
            log_path=str(log_path),
            error=f"{stage} timed out after {timeout_s}s",
        )

    if returncode != 0:
        return RunSummary(
            stage=stage,
            ok=False,
            returncode=returncode,
            timed_out=False,
            wall_time_s=elapsed,
            command=cmd,
            log_path=str(log_path),
            error=f"{stage} exited with status {returncode}",
        )

    metrics: dict[str, Any] = {}
    try:
        if stage == "sim":
            if report_path is not None and str(report_path).endswith(".xml"):
                metrics.update(parsers.parse_cocotb_xml(report_path))
            else:
                src = Path(report_path).read_text(encoding="utf-8", errors="replace") if report_path else combined_log
                metrics.update(parsers.parse_iverilog_tb(src))
        elif stage == "synth":
            src = Path(report_path).read_text(encoding="utf-8", errors="replace") if report_path else combined_log
            metrics.update(parsers.parse_yosys_stat(src))
        elif stage == "sta":
            src = Path(report_path).read_text(encoding="utf-8", errors="replace") if report_path else combined_log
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
        return RunSummary(
            stage=stage,
            ok=False,
            returncode=returncode,
            timed_out=False,
            wall_time_s=elapsed,
            command=cmd,
            log_path=str(log_path),
            metrics=metrics,
            error=f"Metric parse error: {exc}",
        )

    ok = True
    if stage == "sim" and metrics.get("sim_passed") is False:
        ok = False

    return RunSummary(
        stage=stage,
        ok=ok,
        returncode=returncode,
        timed_out=False,
        wall_time_s=elapsed,
        command=cmd,
        log_path=str(log_path),
        metrics=metrics,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="eda_runner",
        description="Typed CLI wrapper for sim, synth, sta, and pnr stages.",
    )
    sub = parser.add_subparsers(dest="stage", required=True)
    defaults = {"sim": 180.0, "synth": 300.0, "sta": 300.0, "pnr": 3600.0}
    for stage_name, default_timeout in defaults.items():
        p = sub.add_parser(stage_name, help=f"Run {stage_name} stage and emit compact JSON summary")
        p.add_argument("--cwd", default=".", help="Working directory for the command")
        p.add_argument("--run-dir", default=f"runs/{stage_name}", help="Directory for captured log output")
        p.add_argument("--timeout", type=float, default=default_timeout, help="Timeout in seconds")
        p.add_argument("--report", default=None, help="Primary report path (XML/stat/STA)")
        p.add_argument("--power-report", default=None, help="Optional OpenSTA power report path")
        p.add_argument("--drc-report", default=None, help="Optional Magic/OpenLane DRC report path")
        p.add_argument("cmd", nargs=argparse.REMAINDER, help="Command after '--'")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = list(args.cmd)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        parser.error("Provide a command after '--', e.g.: eda_runner synth -- make -C benchmarks synth")

    summary = run_stage(
        args.stage,
        cmd,
        cwd=args.cwd,
        run_dir=args.run_dir,
        timeout_s=args.timeout,
        report_path=args.report,
        power_report_path=args.power_report,
        drc_report_path=args.drc_report,
    )
    print(json.dumps(summary.model_dump(), separators=(",", ":")))
    return 0 if summary.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
