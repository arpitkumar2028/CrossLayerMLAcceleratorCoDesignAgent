"""Strict EDA log parsers.

Zero-hallucination contract:
- Every extracted metric comes verbatim from an actual tool log or report file.
- Missing or malformed required fields raise `ParseError` instead of defaulting to 0.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


class ParseError(ValueError):
    """Raised when an EDA log or report is missing required metrics."""


_YOSYS_CELLS_RE = re.compile(r"Number of cells:\s+(\d+)")
_YOSYS_AREA_RE = re.compile(r"Chip area for module\s+'[^']+':\s+([0-9]+(?:\.[0-9]+)?)")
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


def parse_file(path: Path | str, parser_fn) -> dict[str, Any]:
    p = Path(path)
    if not p.is_file():
        raise ParseError(f"Report file not found: {p}")
    return parser_fn(p.read_text(encoding="utf-8", errors="replace"))
