"""Strict EDA log parsers.

Zero-hallucination contract:
- Every extracted metric comes verbatim from an actual tool log or report file.
- Missing or malformed required fields raise `ParseError` instead of defaulting to 0.
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


class ParseError(ValueError):
    """Raised when an EDA log or report is missing required metrics."""


_YOSYS_CELLS_RE = re.compile(r"Number of cells:\s+(\d+)")
_YOSYS_AREA_RE = re.compile(r"Chip area for (?:top )?module\s+'[^']+':\s+([0-9]+(?:\.[0-9]+)?)")
_IVERILOG_TOTAL_RE = re.compile(r"(\d+)\s+checks\s+total,\s*(\d+)\s+errors\s+total")
_IVERILOG_PASS_RE = re.compile(r"^PASS\s*\(IMPL=(\d+)\):", re.MULTILINE)
_IVERILOG_FAIL_RE = re.compile(r"^FAIL\s*\(IMPL=(\d+)\):\s*(\d+)\s+errors", re.MULTILINE)
_IVERILOG_STATS_RE = re.compile(
    r"^STATS:\s+impl=(\d+)\s+precision=(\d+)\s+lanes=(\d+)\s+vec=(\d+)\s+cycles=(\d+)",
    re.MULTILINE,
)
_YOSYS_FF_RE = re.compile(r"sky130_fd_sc_hd__df\w+\s+(\d+)")

_WNS_RE = re.compile(r"\bwns\s+(?:max\s+)?(-?[0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
_TNS_RE = re.compile(r"\btns\s+(?:max\s+)?(-?[0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)

_POWER_TOTAL_RE = re.compile(
    r"^Total\s+(?:[0-9.eE+-]+\s+){3}([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)",
    re.MULTILINE,
)

_MAGIC_DRC_COUNT_RE = re.compile(r"\[INFO\]:\s*COUNT:\s*(\d+)", re.IGNORECASE)
_MAGIC_DRC_VIOL_RE = re.compile(r"DRC\s+violations?\s*[:=]\s*(\d+)", re.IGNORECASE)


def parse_cocotb_xml(report_path: Path | str) -> dict[str, Any]:
    """Parse a Cocotb JUnit-style results.xml report."""
    path = Path(report_path)
    if not path.is_file():
        raise ParseError(f"Cocotb report not found: {path}")
    try:
        tree = ET.parse(path)
    except ET.ParseError as exc:
        raise ParseError(f"Malformed Cocotb XML {path}: {exc}") from exc

    root = tree.getroot()
    testcases = list(root.iter("testcase"))
    if not testcases:
        raise ParseError(f"No <testcase> entries found in {path}")

    failures = sum(1 for tc in testcases if tc.find("failure") is not None)
    errors = sum(1 for tc in testcases if tc.find("error") is not None)
    skipped = sum(1 for tc in testcases if tc.find("skipped") is not None)
    total = len(testcases)
    return {
        "tests_total": total,
        "tests_passed": total - failures - errors - skipped,
        "tests_failed": failures,
        "tests_error": errors,
        "tests_skipped": skipped,
        "sim_passed": (failures == 0 and errors == 0 and total > skipped),
    }


def parse_iverilog_tb(log_text: str) -> dict[str, Any]:
    """Parse baseline Verilog testbench summary (`PASS/FAIL (IMPL=...)`) strictly."""
    pass_match = _IVERILOG_PASS_RE.search(log_text)
    fail_match = _IVERILOG_FAIL_RE.search(log_text)
    if not pass_match and not fail_match:
        raise ParseError("Missing 'PASS (IMPL=...)' or 'FAIL (IMPL=...)' line in simulation log.")

    total_match = _IVERILOG_TOTAL_RE.findall(log_text)
    if not total_match:
        raise ParseError("Missing '<N> checks total, <M> errors total' line in simulation log.")

    checks, errors = (int(x) for x in total_match[-1])
    impl = int(pass_match.group(1) if pass_match else fail_match.group(1))
    sim_passed = pass_match is not None and errors == 0 and checks > 0
    result: dict[str, Any] = {
        "impl": impl,
        "tests_total": checks,
        "tests_passed": max(checks - errors, 0),
        "tests_failed": errors,
        "sim_passed": sim_passed,
    }
    stats_match = _IVERILOG_STATS_RE.search(log_text)
    if stats_match:
        result.update(
            {
                "precision_bits": int(stats_match.group(2)),
                "num_lanes": int(stats_match.group(3)),
                "vec_len": int(stats_match.group(4)),
                "latency_cycles": int(stats_match.group(5)),
            }
        )
    return result


def parse_yosys_stat(log_text: str) -> dict[str, Any]:
    """Parse Yosys `stat -liberty` output strictly."""
    cells_matches = _YOSYS_CELLS_RE.findall(log_text)
    if not cells_matches:
        raise ParseError("Missing 'Number of cells:' in Yosys stat log.")

    area_matches = _YOSYS_AREA_RE.findall(log_text)
    area_um2 = float(area_matches[-1]) if area_matches else None
    ff_count = sum(int(m) for m in _YOSYS_FF_RE.findall(log_text))
    return {
        "cell_count": int(cells_matches[-1]),
        "ff_count": ff_count,
        "area_um2": area_um2,
    }


def parse_sta_report(log_text: str) -> dict[str, Any]:
    """Parse OpenSTA / OpenROAD WNS and TNS timing metrics strictly."""
    wns_match = _WNS_RE.findall(log_text)
    tns_match = _TNS_RE.findall(log_text)
    if not wns_match or not tns_match:
        raise ParseError("Missing WNS/TNS values in STA report.")
    return {
        "wns_ns": float(wns_match[-1]),
        "tns_ns": float(tns_match[-1]),
    }


def parse_power_report(log_text: str) -> dict[str, Any]:
    """Parse OpenSTA `report_power` total row (Watts -> milliwatts)."""
    match = _POWER_TOTAL_RE.search(log_text)
    if not match:
        raise ParseError("Missing 'Total' power row in power report.")
    total_w = float(match.group(1))
    return {
        "total_power_mw": round(total_w * 1000.0, 6),
    }


def parse_drc_report(log_text: str) -> dict[str, Any]:
    """Parse Magic / OpenLane DRC count strictly."""
    match = _MAGIC_DRC_COUNT_RE.search(log_text) or _MAGIC_DRC_VIOL_RE.search(log_text)
    if not match:
        raise ParseError("Missing DRC violation count in DRC report.")
    return {
        "drc_count": int(match.group(1)),
    }


def parse_openlane_metrics_json(json_text: str) -> dict[str, Any]:
    """Parse OpenLane 2 `final/metrics.json` strictly into canonical signoff metrics."""
    try:
        raw = json.loads(json_text)
    except json.JSONDecodeError as exc:
        raise ParseError(f"Malformed OpenLane metrics.json: {exc}") from exc

    required = (
        "design__instance__count",
        "design__instance__area",
        "timing__setup__ws",
        "timing__setup__tns",
        "power__total",
        "magic__drc_error__count",
        "klayout__drc_error__count",
        "design__lvs_error__count",
    )
    missing = [k for k in required if not isinstance(raw.get(k), (int, float))]
    if missing:
        raise ParseError(f"Missing or non-numeric keys in OpenLane metrics.json: {missing}")

    magic_drc = int(raw["magic__drc_error__count"])
    klayout_drc = int(raw["klayout__drc_error__count"])
    return {
        "cell_count": int(raw["design__instance__count"]),
        "area_um2": float(raw["design__instance__area"]),
        "die_area_um2": float(raw["design__die__area"]) if isinstance(raw.get("design__die__area"), (int, float)) else None,
        "core_area_um2": float(raw["design__core__area"]) if isinstance(raw.get("design__core__area"), (int, float)) else None,
        "wns_ns": float(raw["timing__setup__ws"]),
        "tns_ns": float(raw["timing__setup__tns"]),
        "total_power_mw": round(float(raw["power__total"]) * 1000.0, 6),
        "magic_drc_count": magic_drc,
        "klayout_drc_count": klayout_drc,
        "drc_count": magic_drc + klayout_drc,
        "lvs_error_count": int(raw["design__lvs_error__count"]),
        "wirelength_um": float(raw["route__wirelength"]) if isinstance(raw.get("route__wirelength"), (int, float)) else None,
    }


def parse_file(path: Path | str, parser_fn) -> dict[str, Any]:
    p = Path(path)
    if not p.is_file():
        raise ParseError(f"Report file not found: {p}")
    return parser_fn(p.read_text(encoding="utf-8", errors="replace"))
