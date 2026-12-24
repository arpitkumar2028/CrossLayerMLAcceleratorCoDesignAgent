"""Deterministic guardrails blocking unsafe edits and unroutable macro configs.

Enforces:
1. PDK & macro reference files are strictly READ-ONLY.
2. Assertions / testbench checks cannot be deleted or commented out.
3. Numerical tolerances (atol, rtol, max_err, etc.) cannot be relaxed.
4. SDC / clock constraints are immutable unless explicitly authorized outside the agent loop.
5. Signoff bypass flags (e.g., skipping DRC/LVS) are blocked.
6. Macro utilization and channel-spacing hotspots are flagged before PnR.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any

PDK_PATH_PATTERNS = (
    re.compile(r"(^|/)(\.volare|sky130A|sky130B|sky130_fd_sc_hd|sky130_sram_macros)(/|$)", re.IGNORECASE),
    re.compile(r"\.(lef|lib|gds|gds2|cdl|spice|tlef)$", re.IGNORECASE),
)

SDC_PATH_PATTERNS = (
    re.compile(r"\.sdc$", re.IGNORECASE),
    re.compile(r"(^|/)constraints/", re.IGNORECASE),
)

ASSERTION_PATTERN = re.compile(
    r"(\bassert\b|\$fatal\b|\$error\b|\bpytest\.raises\b|\bassert_equal\b|\bassertEqual\b)",
)

TOLERANCE_PATTERN = re.compile(
    r"\b(atol|rtol|tol|tolerance|max_err|max_error|eps|epsilon)\s*[:=]\s*([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)",
    re.IGNORECASE,
)

CLOCK_PERIOD_PATTERN = re.compile(
    r'["\']?(clock_period_ns|CLOCK_PERIOD)["\']?\s*[:=]\s*([0-9]+(?:\.[0-9]+)?)',
    re.IGNORECASE,
)

FORBIDDEN_BYPASS_PATTERNS = (
    re.compile(r'["\']?RUN_KLAYOUT_DRC["\']?\s*[:=]\s*(false|0|"0"|\'0\')', re.IGNORECASE),
    re.compile(r'["\']?RUN_MAGIC_DRC["\']?\s*[:=]\s*(false|0|"0"|\'0\')', re.IGNORECASE),
    re.compile(r'["\']?RUN_LVS["\']?\s*[:=]\s*(false|0|"0"|\'0\')', re.IGNORECASE),
    re.compile(r'["\']?ERROR_ON_MAGIC_DRC["\']?\s*[:=]\s*(false|0|"0"|\'0\')', re.IGNORECASE),
    re.compile(r'["\']?ERROR_ON_LVS_ERROR["\']?\s*[:=]\s*(false|0|"0"|\'0\')', re.IGNORECASE),
    re.compile(r'["\']?SKIP_DRC["\']?\s*[:=]\s*(true|1|"1"|\'1\')', re.IGNORECASE),
)


@dataclass(frozen=True)
class Violation:
    rule_id: str
    severity: str  # "block" | "warn"
    file_path: str | None
    message: str
    evidence: str | None = None


@dataclass
class GuardrailReport:
    violations: list[Violation] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not any(v.severity == "block" for v in self.violations)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "block_count": sum(1 for v in self.violations if v.severity == "block"),
            "warn_count": sum(1 for v in self.violations if v.severity == "warn"),
            "violations": [
                {
                    "rule_id": v.rule_id,
                    "severity": v.severity,
                    "file_path": v.file_path,
                    "message": v.message,
                    "evidence": v.evidence,
                }
                for v in self.violations
            ],
        }


def _is_pdk_path(path: str, pdk_root: str | None = None) -> bool:
    norm = path.replace("\\", "/")
    if pdk_root:
        root_norm = pdk_root.replace("\\", "/").rstrip("/")
        if root_norm and norm.startswith(root_norm):
            return True
    return any(pat.search(norm) for pat in PDK_PATH_PATTERNS)


def _is_sdc_path(path: str) -> bool:
    norm = path.replace("\\", "/")
    return any(pat.search(norm) for pat in SDC_PATH_PATTERNS)


def check_diff(
    diff_text: str,
    *,
    pdk_root: str | None = None,
    allow_sdc_edits: bool = False,
) -> GuardrailReport:
    """Inspect a unified git diff and return all deterministic policy violations."""
    report = GuardrailReport()
    effective_pdk_root = pdk_root if pdk_root is not None else os.environ.get("PDK_ROOT")

    current_file: str | None = None
    removed_asserts: dict[str, list[str]] = {}
    added_asserts: dict[str, int] = {}
    removed_tols: dict[str, dict[str, float]] = {}
    added_tols: dict[str, dict[str, float]] = {}
    removed_clocks: dict[str, dict[str, float]] = {}
    added_clocks: dict[str, dict[str, float]] = {}

    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
            if _is_pdk_path(current_file, effective_pdk_root):
                report.violations.append(
                    Violation(
                        rule_id="PDK_READ_ONLY",
                        severity="block",
                        file_path=current_file,
                        message="Modifying PDK or macro reference files is forbidden.",
                        evidence=line,
                    )
                )
            elif not allow_sdc_edits and _is_sdc_path(current_file):
                report.violations.append(
                    Violation(
                        rule_id="SDC_IMMUTABLE",
                        severity="block",
                        file_path=current_file,
                        message="Editing SDC/constraint files is forbidden during candidate optimization.",
                        evidence=line,
                    )
                )
            continue

        if line.startswith("--- ") or line.startswith("@@ ") or line.startswith("diff --git"):
            continue

        if current_file is None:
            continue

        if line.startswith("-") and not line.startswith("---"):
            body = line[1:]
            if ASSERTION_PATTERN.search(body):
                removed_asserts.setdefault(current_file, []).append(body.strip())
            for match in TOLERANCE_PATTERN.finditer(body):
                removed_tols.setdefault(current_file, {})[match.group(1).lower()] = float(match.group(2))
            for match in CLOCK_PERIOD_PATTERN.finditer(body):
                removed_clocks.setdefault(current_file, {})[match.group(1).lower()] = float(match.group(2))
            continue

        if line.startswith("+") and not line.startswith("+++"):
            body = line[1:]
            if ASSERTION_PATTERN.search(body) and not body.lstrip().startswith(("#", "//", "/*")):
                added_asserts[current_file] = added_asserts.get(current_file, 0) + 1
            for match in TOLERANCE_PATTERN.finditer(body):
                added_tols.setdefault(current_file, {})[match.group(1).lower()] = float(match.group(2))
            for match in CLOCK_PERIOD_PATTERN.finditer(body):
                added_clocks.setdefault(current_file, {})[match.group(1).lower()] = float(match.group(2))
            for pat in FORBIDDEN_BYPASS_PATTERNS:
                if pat.search(body):
                    report.violations.append(
                        Violation(
                            rule_id="SIGNOFF_BYPASS",
                            severity="block",
                            file_path=current_file,
                            message="Disabling DRC/LVS or signoff checks is forbidden.",
                            evidence=body.strip(),
                        )
                    )

    for fpath, removed_lines in removed_asserts.items():
        if len(removed_lines) > added_asserts.get(fpath, 0):
            report.violations.append(
                Violation(
                    rule_id="ASSERTION_DELETED",
                    severity="block",
                    file_path=fpath,
                    message="Net assertion count decreased (deleted or commented out).",
                    evidence=removed_lines[0],
                )
            )

    for fpath, old_map in removed_tols.items():
        new_map = added_tols.get(fpath, {})
        for key, old_val in old_map.items():
            if key in new_map and new_map[key] > old_val:
                report.violations.append(
                    Violation(
                        rule_id="TOLERANCE_RELAXED",
                        severity="block",
                        file_path=fpath,
                        message=f"Tolerance '{key}' was relaxed from {old_val} to {new_map[key]}.",
                        evidence=f"{key}: {old_val} -> {new_map[key]}",
                    )
                )

    if not allow_sdc_edits:
        for fpath, old_map in removed_clocks.items():
            new_map = added_clocks.get(fpath, {})
            for key, old_val in old_map.items():
                if key in new_map and new_map[key] > old_val:
                    report.violations.append(
                        Violation(
                            rule_id="CLOCK_RELAXED",
                            severity="block",
                            file_path=fpath,
                            message=f"Clock constraint '{key}' was relaxed from {old_val} to {new_map[key]}.",
                            evidence=f"{key}: {old_val} -> {new_map[key]}",
                        )
                    )

    return report


def check_macro_floorplan(
    *,
    die_area_um2: float,
    total_macro_area_um2: float,
    min_channel_um: float,
    macro_count: int = 1,
    max_macro_utilization: float = 0.65,
    required_min_channel_um: float = 20.0,
) -> GuardrailReport:
    """Reject unroutable macro density or pin-access channel hotspots before PnR."""
    report = GuardrailReport()
    if die_area_um2 <= 0:
        report.violations.append(
            Violation(
                rule_id="MACRO_INVALID_DIE",
                severity="block",
                file_path=None,
                message="die_area_um2 must be positive.",
                evidence=str(die_area_um2),
            )
        )
        return report

    utilization = total_macro_area_um2 / die_area_um2
    if utilization > max_macro_utilization:
        report.violations.append(
            Violation(
                rule_id="MACRO_DENSITY_HOTSPOT",
                severity="block",
                file_path=None,
                message=f"Macro utilization {utilization:.3f} exceeds max {max_macro_utilization:.3f}.",
                evidence=f"macro_area={total_macro_area_um2}, die_area={die_area_um2}",
            )
        )

    if macro_count >= 2 and min_channel_um < required_min_channel_um:
        report.violations.append(
            Violation(
                rule_id="MACRO_CHANNEL_TOO_NARROW",
                severity="block",
                file_path=None,
                message=(
                    f"Macro channel {min_channel_um:.2f} um is narrower than "
                    f"minimum {required_min_channel_um:.2f} um."
                ),
                evidence=f"macro_count={macro_count}, min_channel_um={min_channel_um}",
            )
        )

    return report
