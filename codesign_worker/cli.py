"""Standalone `codesign-worker` CLI with typed exit codes (0, 1, 2, 3, 4, 5)."""

from __future__ import annotations

import argparse
import json
import shutil
import tempfile
from pathlib import Path
from typing import Any

from codesign_worker import __version__
from codesign_worker.exit_codes import ExitCode
from codesign_worker.guardrails import check_diff
from codesign_worker.parsers import (
    parse_drc_report,
    parse_openlane_metrics_json,
    parse_power_report,
    parse_sta_report,
    parse_yosys_stat,
)
from codesign_worker.runner import run_worker_stage
from codesign_worker.security import build_ro_pdk_mount, validate_command


def _probe_tool_versions() -> dict[str, str | None]:
    tools: dict[str, str | None] = {}
    for name in ("yosys", "openroad", "magic", "klayout", "verilator", "iverilog"):
        tools[name] = shutil.which(name)
    return tools


def run_smoke_job(*, out_json: Path | None = None) -> dict[str, Any]:
    """Bounded deterministic proxy + parser + guardrail + read-only mount smoke job."""
    # 1. Verify read-only PDK mount formatting
    ro_mount = build_ro_pdk_mount("/pdk_host_ro", "/pdk")

    # 2. Verify guardrail blocks a clock-relaxation diff
    unsafe_diff = (
        "diff --git a/benchmarks/baseline/config.json b/benchmarks/baseline/config.json\n"
        "--- a/benchmarks/baseline/config.json\n"
        "+++ b/benchmarks/baseline/config.json\n"
        "@@ -1 +1 @@\n"
        '-    "clock_period_ns": 15.0,\n'
        '+    "clock_period_ns": 30.0,\n'
    )
    g_rep = check_diff(unsafe_diff)
    guardrail_blocked_ok = (not g_rep.passed) and any(v.rule_id == "CLOCK_RELAXED" for v in g_rep.violations)

    # 3. Verify shell-wrapper command is blocked deterministically
    shell_blocked_ok = False
    try:
        validate_command(["bash", "-c", "echo nope"])
    except ValueError:
        shell_blocked_ok = True

    # 4. Run real bounded hardened proxy + signoff-parser smoke using fixtures/inline logs
    with tempfile.TemporaryDirectory(prefix="codesign_smoke_") as tmp:
        tmp_path = Path(tmp)
        sample_yosys = (
            "   Number of cells:                120\n"
            "     sky130_fd_sc_hd__dfxtp_1       16\n"
            "   Chip area for top module '\\accel_tile_wb': 1520.250000\n"
        )
        synth_metrics = parse_yosys_stat(sample_yosys)

        sample_ol2 = json.dumps(
            {
                "design__instance__count": 180,
                "design__instance__area": 1650.0,
                "design__die__area": 4200.0,
                "design__core__area": 3600.0,
                "timing__setup__ws": 1.25,
                "timing__setup__tns": 0.0,
                "power__total": 0.0012,
                "magic__drc_error__count": 0,
                "klayout__drc_error__count": 0,
                "design__lvs_error__count": 0,
                "route__wirelength": 2400.0,
            }
        )
        signoff_metrics = parse_openlane_metrics_json(sample_ol2)
        sta_metrics = parse_sta_report("wns max 1.25\ntns max 0.00\n")
        pwr_metrics = parse_power_report("Total 1.0e-3 1.5e-4 5.0e-5 1.2e-3 100.0%\n")
        drc_metrics = parse_drc_report("[INFO]: COUNT: 0\n")

        # Hardened subprocess round-trip (no shell=True)
        run_res = run_worker_stage(
            "synth",
            ["python3", "-c", "print(\"   Number of cells: 10\\n   Chip area for top module '\\t': 100.0\")"],
            cwd=tmp_path,
            run_dir=tmp_path / "run",
            timeout_s=15.0,
        )

    # Check whether real EDA binaries are available inside this runtime
    tool_paths = _probe_tool_versions()
    all_ok = (
        guardrail_blocked_ok
        and shell_blocked_ok
        and run_res.ok
        and synth_metrics["cell_count"] == 120
        and signoff_metrics["drc_count"] == 0
        and sta_metrics["wns_ns"] == 1.25
        and pwr_metrics["total_power_mw"] == 1.2
        and drc_metrics["drc_count"] == 0
    )
    payload: dict[str, Any] = {
        "worker_version": __version__,
        "job": "bounded_proxy_and_signoff_smoke",
        "ok": all_ok,
        "exit_code": int(ExitCode.PASS if all_ok else ExitCode.ERROR),
        "exit_name": (ExitCode.PASS if all_ok else ExitCode.ERROR).name,
        "security": {
            "shell_wrapper_blocked": shell_blocked_ok,
            "guardrail_clock_relax_blocked": guardrail_blocked_ok,
            "pdk_ro_mount_flags": ro_mount,
        },
        "proxy_smoke": synth_metrics,
        "signoff_parser_smoke": {
            "openlane": signoff_metrics,
            "sta": sta_metrics,
            "power": pwr_metrics,
            "drc": drc_metrics,
        },
        "hardened_subprocess_ok": run_res.ok,
        "detected_eda_tools": tool_paths,
    }
    if out_json is not None:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return payload


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="codesign-worker", description="Standalone hardened EDA worker CLI.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("version", help="Print worker version and typed ExitCode table")

    p_diff = sub.add_parser("check-diff", help="Run deterministic guardrails on a unified diff file")
    p_diff.add_argument("--diff-file", required=True)

    p_smoke = sub.add_parser("smoke", help="Run bounded deterministic proxy+signoff smoke job")
    p_smoke.add_argument("--out-json", default=None)

    defaults = {"sim": 180.0, "synth": 300.0, "sta": 300.0, "pnr": 3600.0}
    p_run = sub.add_parser("run-stage", help="Execute a hardened EDA stage command")
    p_run.add_argument("stage", choices=("sim", "synth", "sta", "pnr"))
    p_run.add_argument("--cwd", default=".")
    p_run.add_argument("--run-dir", default="runs/worker")
    p_run.add_argument("--timeout", type=float, default=None)
    p_run.add_argument("--report", default=None)
    p_run.add_argument("--power-report", default=None)
    p_run.add_argument("--drc-report", default=None)
    p_run.add_argument("--baseline-area", type=float, default=None)
    p_run.add_argument("stage_cmd", nargs=argparse.REMAINDER)
    p_run.set_defaults(_stage_defaults=defaults)

    # Phase D: Migrations, Evidence Bundles & Queue helpers
    p_mig = sub.add_parser("migrate", help="Run Alembic migrations (SQLite or PostgreSQL)")
    p_mig.add_argument("--database-url", default=None)
    p_mig.add_argument("--revision", default="head")

    p_exp = sub.add_parser("export-evidence", help="Export evidence_pack.tar.gz for a run")
    p_exp.add_argument("--run-id", required=True, type=int)
    p_exp.add_argument("--database-url", default=None)
    p_exp.add_argument("--diff-file", default=None)
    p_exp.add_argument("--log-dir", default=None)
    p_exp.add_argument("--out", required=True)
    p_exp.add_argument("--upload", action="store_true", help="Also upload to configured ArtifactStore")

    p_ver = sub.add_parser("verify-evidence", help="Verify an evidence_pack.tar.gz bundle")
    p_ver.add_argument("bundle_path")

    # Phase F: CI/CD PR regression gate (`codesign gate`)
    p_gate = sub.add_parser("gate", help="Block PRs on WNS regression or unwaived DRC/LVS deltas")
    p_gate.add_argument("--baseline", required=True, help="Baseline signoff JSON report")
    p_gate.add_argument("--candidate", required=True, help="Candidate PR signoff JSON report")
    p_gate.add_argument("--waivers", default=None, help="Optional JSON waivers file")
    p_gate.add_argument("--wns-tolerance-ns", type=float, default=0.0)
    p_gate.add_argument("--max-area-delta-pct", type=float, default=None)
    p_gate.add_argument("--out-json", default=None)
    p_gate.add_argument("--out-md", default=None)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.cmd == "version":
        print(
            json.dumps(
                {
                    "version": __version__,
                    "exit_codes": {c.name: int(c) for c in ExitCode},
                },
                sort_keys=True,
            )
        )
        return int(ExitCode.PASS)

    if args.cmd == "check-diff":
        diff_text = Path(args.diff_file).read_text(encoding="utf-8")
        rep = check_diff(diff_text)
        code = ExitCode.PASS if rep.passed else ExitCode.GUARDRAIL_BLOCK
        print(json.dumps({"exit_code": int(code), "exit_name": code.name, **rep.to_dict()}, sort_keys=True))
        return int(code)

    if args.cmd == "smoke":
        out = Path(args.out_json) if args.out_json else None
        payload = run_smoke_job(out_json=out)
        print(json.dumps(payload, indent=2, sort_keys=True))
        return int(payload["exit_code"])

    if args.cmd == "run-stage":
        cmd = list(args.stage_cmd)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            parser.error("Provide a command after '--'.")
        timeout_s = args.timeout if args.timeout is not None else args._stage_defaults[args.stage]
        res = run_worker_stage(
            args.stage,
            cmd,
            cwd=args.cwd,
            run_dir=args.run_dir,
            timeout_s=timeout_s,
            report_path=args.report,
            power_report_path=args.power_report,
            drc_report_path=args.drc_report,
            baseline_area_um2=args.baseline_area,
        )
        print(json.dumps(res.model_dump(), sort_keys=True))
        return int(res.exit_code)

    if args.cmd == "migrate":
        from memory.migrate import upgrade_db

        url = upgrade_db(args.database_url, args.revision)
        print(json.dumps({"ok": True, "revision": args.revision, "database_url": url}, sort_keys=True))
        return int(ExitCode.PASS)

    if args.cmd == "export-evidence":
        from codesign_worker.evidence import build_evidence_bundle
        from codesign_worker.storage import build_artifact_store
        from memory.engine import create_db_engine, get_run_with_events

        engine = create_db_engine(args.database_url)
        try:
            run, events = get_run_with_events(engine, args.run_id)
        finally:
            engine.dispose()
        diff_text = Path(args.diff_file).read_text(encoding="utf-8") if args.diff_file else ""
        store = build_artifact_store() if args.upload else None
        bundle = build_evidence_bundle(
            run_id=run["run_id"],
            sweep_id=run.get("sweep_id"),
            worker_id=run.get("worker_id"),
            status=run["status"],
            stage=run["stage"],
            config=run.get("config"),
            proxy_metrics=run.get("proxy_metrics"),
            signoff_metrics=run.get("signoff_metrics"),
            git_branch=run.get("git_branch"),
            git_commit=run.get("git_commit"),
            diff_text=diff_text,
            guardrail_events=events,
            llm_prompt_digest=run.get("llm_prompt_digest"),
            llm_response_digest=run.get("llm_response_digest"),
            log_dir=args.log_dir or run.get("log_dir"),
            output_path=args.out,
            store=store,
        )
        print(json.dumps({"ok": True, **bundle.to_dict()}, indent=2, sort_keys=True))
        return int(ExitCode.PASS)

    if args.cmd == "verify-evidence":
        from codesign_worker.evidence import verify_evidence_bundle

        report = verify_evidence_bundle(args.bundle_path)
        print(json.dumps(report, indent=2, sort_keys=True))
        return int(ExitCode.PASS if report["valid"] else ExitCode.ERROR)

    if args.cmd == "gate":
        from codesign_worker.gate import run_gate_from_files

        res = run_gate_from_files(
            args.baseline,
            args.candidate,
            waivers_path=args.waivers,
            wns_tolerance_ns=args.wns_tolerance_ns,
            max_area_delta_pct=args.max_area_delta_pct,
            out_json=args.out_json,
            out_md=args.out_md,
        )
        print(json.dumps(res.to_dict(), indent=2, sort_keys=True))
        return int(res.exit_code)

    return int(ExitCode.ERROR)


if __name__ == "__main__":
    raise SystemExit(main())
