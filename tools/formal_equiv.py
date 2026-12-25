"""Formal equivalence & SVA assertion gate for `rtl_guarded` edits.

Uses Yosys (`equiv_make` -> `equiv_simple` -> `equiv_induct` -> `equiv_status -assert`)
to prove golden vs candidate RTL equivalence across ALL input/corner combinations —
catching subtle corner-case bugs that directed testbenches miss.

Optionally invokes SymbiYosys (`sby`) when installed for bounded model checking
of SystemVerilog assertions (SVA). Missing tools are reported transparently (never
silently marked passed).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_PROVEN_RE = re.compile(r"Found\s+(\d+)\s+proven\s+cells?,\s*(\d+)\s+unproven", re.IGNORECASE)
_YOSYS_OK_RE = re.compile(r"(?:Equivalence successfully proven!|Found\s+0\s+unproven\s+\$equiv\s+cells)", re.IGNORECASE)
_UNPROVEN_RE = re.compile(r"Found\s+(\d+)\s+unproven\s+\$equiv\s+cells", re.IGNORECASE)


@dataclass(frozen=True)
class EquivResult:
    passed: bool
    engine: str
    status: str  # "proven" | "failed" | "tool_missing" | "error"
    proven_cells: int | None = None
    unproven_cells: int | None = None
    stdout_tail: str = ""
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "engine": self.engine,
            "status": self.status,
            "proven_cells": self.proven_cells,
            "unproven_cells": self.unproven_cells,
            "error": self.error,
        }


def build_yosys_equiv_script(
    *,
    gold_files: list[Path],
    gate_files: list[Path],
    top_module: str,
    params: dict[str, int] | None = None,
    use_induct: bool = True,
) -> str:
    """Build a deterministic Yosys formal equivalence script (no external PDK required)."""
    gold_paths = " ".join(f'"{p.as_posix()}"' for p in gold_files)
    gate_paths = " ".join(f'"{p.as_posix()}"' for p in gate_files)
    chparam_lines = ""
    if params:
        chparam_lines = "\n".join(f"chparam -set {k} {v} {top_module}" for k, v in sorted(params.items()))
        chparam_lines += "\n"

    induct_block = "equiv_induct -undef equiv\n" if use_induct else ""
    return (
        f"read_verilog {gold_paths}\n"
        f"{chparam_lines}"
        f"hierarchy -check -top {top_module}\n"
        f"prep -top {top_module}\n"
        f"design -stash gold\n"
        f"read_verilog {gate_paths}\n"
        f"{chparam_lines}"
        f"hierarchy -check -top {top_module}\n"
        f"prep -top {top_module}\n"
        f"design -stash gate\n"
        f"design -copy-from gold -as gold {top_module}\n"
        f"design -copy-from gate -as gate {top_module}\n"
        f"equiv_make gold gate equiv\n"
        f"prep -top equiv\n"
        f"opt_clean\n"
        f"equiv_simple -undef equiv\n"
        f"{induct_block}"
        f"equiv_status -assert equiv\n"
    )


def run_yosys_equiv(
    *,
    gold_files: list[Path | str],
    gate_files: list[Path | str],
    top_module: str,
    params: dict[str, int] | None = None,
    timeout_s: float = 90.0,
    yosys_bin: str | None = None,
) -> EquivResult:
    """Execute Yosys `equiv_simple` + `equiv_induct` + `equiv_status -assert`."""
    exe = yosys_bin or shutil.which("yosys")
    if not exe:
        return EquivResult(
            passed=False,
            engine="yosys_equiv_simple",
            status="tool_missing",
            error="yosys binary not found in PATH.",
        )

    gold = [Path(p).resolve() for p in gold_files]
    gate = [Path(p).resolve() for p in gate_files]
    script = build_yosys_equiv_script(gold_files=gold, gate_files=gate, top_module=top_module, params=params)

    with tempfile.TemporaryDirectory(prefix="codesign_equiv_") as tmp:
        ys_path = Path(tmp) / "equiv.ys"
        ys_path.write_text(script, encoding="utf-8")
        try:
            proc = subprocess.run(
                [exe, "-s", str(ys_path)],
                shell=False,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return EquivResult(
                passed=False,
                engine="yosys_equiv_simple",
                status="error",
                error=f"Yosys formal equivalence timed out after {timeout_s}s.",
            )

    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    tail = "\n".join(combined.strip().splitlines()[-15:])
    m = _PROVEN_RE.search(combined)
    proven = int(m.group(1)) if m else None
    unproven = int(m.group(2)) if m else None
    if unproven is None:
        m_u = _UNPROVEN_RE.search(combined)
        if m_u:
            unproven = int(m_u.group(1))

    if proc.returncode == 0 and (_YOSYS_OK_RE.search(combined) or (unproven == 0 and proven is not None)):
        return EquivResult(
            passed=True,
            engine="yosys_equiv_simple",
            status="proven",
            proven_cells=proven,
            unproven_cells=unproven or 0,
            stdout_tail=tail,
        )

    if unproven is not None and unproven > 0:
        return EquivResult(
            passed=False,
            engine="yosys_equiv_simple",
            status="failed",
            proven_cells=proven,
            unproven_cells=unproven,
            stdout_tail=tail,
            error=f"Equivalence check failed: {unproven} unproven cell(s) (corner-case mismatch).",
        )

    return EquivResult(
        passed=False,
        engine="yosys_equiv_simple",
        status="error",
        proven_cells=proven,
        unproven_cells=unproven,
        stdout_tail=tail,
        error=f"Yosys exited with status {proc.returncode}.",
    )


def run_sby_check(sby_file: Path | str, *, timeout_s: float = 120.0) -> EquivResult:
    """Run SymbiYosys (`sby`) bounded model check if installed."""
    exe = shutil.which("sby")
    if not exe:
        return EquivResult(
            passed=False,
            engine="symbiyosys",
            status="tool_missing",
            error="sby (SymbiYosys) not installed in this environment; use run_yosys_equiv().",
        )
    proc = subprocess.run(
        [exe, "-f", str(Path(sby_file).resolve())],
        shell=False,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    tail = "\n".join(((proc.stdout or "") + "\n" + (proc.stderr or "")).strip().splitlines()[-15:])
    if proc.returncode == 0:
        return EquivResult(passed=True, engine="symbiyosys", status="proven", stdout_tail=tail)
    return EquivResult(
        passed=False,
        engine="symbiyosys",
        status="failed",
        stdout_tail=tail,
        error=f"SymbiYosys returned exit {proc.returncode}.",
    )


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Run Yosys formal equivalence gate between golden & candidate RTL.")
    parser.add_argument("--gold", nargs="+", required=True)
    parser.add_argument("--gate", nargs="+", required=True)
    parser.add_argument("--top", required=True)
    parser.add_argument("--param", action="append", default=[], help="KEY=INT parameter override")
    args = parser.parse_args(argv)

    params: dict[str, int] = {}
    for item in args.param:
        k, v = item.split("=", 1)
        params[k.strip()] = int(v.strip())

    res = run_yosys_equiv(gold_files=args.gold, gate_files=args.gate, top_module=args.top, params=params)
    print(json.dumps(res.to_dict(), indent=2, sort_keys=True))
    return 0 if res.passed else 2


if __name__ == "__main__":
    raise SystemExit(main())
