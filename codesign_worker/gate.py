"""PR / CI-CD signoff regression gate (`codesign gate`).

Blocks PRs on:
  - Setup timing (WNS) regressions exceeding tolerance (`ExitCode.PPA_REGRESSION = 3`)
  - Unwaived Magic/KLayout DRC or Netgen LVS deltas (`ExitCode.GUARDRAIL_BLOCK = 2`)
  - Optional cell/instance area regression exceeding threshold (`ExitCode.PPA_REGRESSION = 3`)
  - Missing/null required signoff metrics (`ExitCode.PARSE_ERROR = 5`, never assumes pass)
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from codesign_worker.exit_codes import ExitCode


@dataclass(frozen=True)
class GateFinding:
    check: str
    status: str  # "pass" | "waived" | "fail"
    baseline: float | int | None
    candidate: float | int | None
    delta: float | int | None
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "check": self.check,
            "status": self.status,
            "baseline": self.baseline,
            "candidate": self.candidate,
            "delta": self.delta,
            "message": self.message,
        }


@dataclass
class GateResult:
    passed: bool
    exit_code: ExitCode
    findings: list[GateFinding] = field(default_factory=list)
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "exit_code": int(self.exit_code),
            "exit_name": self.exit_code.name,
            "summary": self.summary,
            "findings": [f.to_dict() for f in self.findings],
        }

    def to_markdown(self) -> str:
        icon = "PASS" if self.passed else "FAIL"
        lines = [
            f"## Co-Design PR Gate: **{icon}** (`{self.exit_code.name}`, exit `{int(self.exit_code)}`)",
            "",
            self.summary,
            "",
            "| Check | Status | Baseline | Candidate | Delta | Details |",
            "|---|---|---:|---:|---:|---|",
        ]
        for f in self.findings:
            b = "—" if f.baseline is None else f"{f.baseline}"
            c = "—" if f.candidate is None else f"{f.candidate}"
            d = "—" if f.delta is None else f"{f.delta:+.3f}" if isinstance(f.delta, float) else f"{f.delta:+d}"
            lines.append(f"| `{f.check}` | **{f.status.upper()}** | {b} | {c} | {d} | {f.message} |")
        return "\n".join(lines) + "\n"


def _active_waiver(
    waivers: list[dict[str, Any]],
    check_name: str,
    *,
    today: date,
) -> dict[str, Any] | None:
    for w in waivers:
        if w.get("check") != check_name:
            continue
        if not w.get("reason") or not w.get("approved_by"):
            continue
        exp_raw = w.get("expires_on")
        if not exp_raw:
            continue
        try:
            exp = date.fromisoformat(str(exp_raw))
        except ValueError:
            continue
        if exp >= today:
            return w
    return None


def evaluate_pr_gate(
    baseline: dict[str, Any],
    candidate: dict[str, Any],
    *,
    waivers: list[dict[str, Any]] | None = None,
    wns_tolerance_ns: float = 0.0,
    max_area_delta_pct: float | None = None,
    today: date | None = None,
) -> GateResult:
    """Compare candidate signoff metrics against baseline and return a typed GateResult."""
    ref_date = today or date.today()
    waiver_list = list(waivers or [])
    findings: list[GateFinding] = []
    has_missing = False
    has_guardrail_fail = False
    has_ppa_fail = False

    # 1. WNS check (higher is better)
    b_wns = baseline.get("wns_ns")
    c_wns = candidate.get("wns_ns")
    if not isinstance(b_wns, (int, float)) or not isinstance(c_wns, (int, float)):
        has_missing = True
        findings.append(
            GateFinding("wns_ns", "fail", b_wns, c_wns, None, "Missing required WNS metric (never imputed).")
        )
    else:
        delta_wns = round(float(c_wns) - float(b_wns), 4)
        if delta_wns < -abs(wns_tolerance_ns):
            has_ppa_fail = True
            findings.append(
                GateFinding(
                    "wns_ns",
                    "fail",
                    float(b_wns),
                    float(c_wns),
                    delta_wns,
                    f"WNS regressed by {delta_wns:+.3f} ns (tolerance: -{abs(wns_tolerance_ns):.3f} ns).",
                )
            )
        else:
            findings.append(
                GateFinding("wns_ns", "pass", float(b_wns), float(c_wns), delta_wns, "Within WNS tolerance.")
            )

    # 2. DRC & LVS delta checks (lower is better; waivers require reason, approver, non-expired date)
    for key in ("drc_count", "lvs_error_count"):
        b_val = baseline.get(key)
        c_val = candidate.get(key)
        if not isinstance(b_val, (int, float)) or not isinstance(c_val, (int, float)):
            has_missing = True
            findings.append(
                GateFinding(key, "fail", b_val, c_val, None, f"Missing required {key} metric.")
            )
            continue
        delta_i = int(c_val) - int(b_val)
        if delta_i > 0:
            waiver = _active_waiver(waiver_list, key, today=ref_date)
            if waiver is not None:
                findings.append(
                    GateFinding(
                        key,
                        "waived",
                        int(b_val),
                        int(c_val),
                        delta_i,
                        f"Waived by {waiver['approved_by']} until {waiver['expires_on']}: {waiver['reason']}",
                    )
                )
            else:
                has_guardrail_fail = True
                findings.append(
                    GateFinding(
                        key,
                        "fail",
                        int(b_val),
                        int(c_val),
                        delta_i,
                        f"Unwaived {key} regression (+{delta_i}).",
                    )
                )
        else:
            findings.append(
                GateFinding(key, "pass", int(b_val), int(c_val), delta_i, f"No {key} regression.")
            )

    # 3. Optional area delta check
    if max_area_delta_pct is not None:
        b_area = baseline.get("area_um2")
        c_area = candidate.get("area_um2")
        if not isinstance(b_area, (int, float)) or not isinstance(c_area, (int, float)) or float(b_area) <= 0:
            has_missing = True
            findings.append(
                GateFinding("area_um2", "fail", b_area, c_area, None, "Missing valid area_um2 metric.")
            )
        else:
            pct = round(((float(c_area) - float(b_area)) / float(b_area)) * 100.0, 2)
            if pct > max_area_delta_pct:
                has_ppa_fail = True
                findings.append(
                    GateFinding(
                        "area_um2",
                        "fail",
                        float(b_area),
                        float(c_area),
                        pct,
                        f"Area grew {pct:+.2f}% (limit: +{max_area_delta_pct:.2f}%).",
                    )
                )
            else:
                findings.append(
                    GateFinding("area_um2", "pass", float(b_area), float(c_area), pct, f"Area delta {pct:+.2f}% within limit.")
                )

    if has_missing:
        return GateResult(False, ExitCode.PARSE_ERROR, findings, "Blocked: missing required signoff metric(s).")
    if has_guardrail_fail:
        return GateResult(False, ExitCode.GUARDRAIL_BLOCK, findings, "Blocked: unwaived DRC/LVS delta detected.")
    if has_ppa_fail:
        return GateResult(False, ExitCode.PPA_REGRESSION, findings, "Blocked: WNS or area regression detected.")

    waived_n = sum(1 for f in findings if f.status == "waived")
    summary = (
        f"All checks passed ({waived_n} active waiver(s))."
        if waived_n
        else "All signoff checks passed with zero regressions."
    )
    return GateResult(True, ExitCode.PASS, findings, summary)


def run_gate_from_files(
    baseline_path: Path | str,
    candidate_path: Path | str,
    *,
    waivers_path: Path | str | None = None,
    wns_tolerance_ns: float = 0.0,
    max_area_delta_pct: float | None = None,
    out_json: Path | str | None = None,
    out_md: Path | str | None = None,
) -> GateResult:
    baseline = json.loads(Path(baseline_path).read_text(encoding="utf-8"))
    candidate = json.loads(Path(candidate_path).read_text(encoding="utf-8"))
    waivers: list[dict[str, Any]] = []
    if waivers_path is not None and Path(waivers_path).is_file():
        raw_w = json.loads(Path(waivers_path).read_text(encoding="utf-8"))
        waivers = raw_w.get("waivers", []) if isinstance(raw_w, dict) else list(raw_w)

    result = evaluate_pr_gate(
        baseline,
        candidate,
        waivers=waivers,
        wns_tolerance_ns=wns_tolerance_ns,
        max_area_delta_pct=max_area_delta_pct,
    )
    if out_json is not None:
        p = Path(out_json)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(result.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if out_md is not None:
        p = Path(out_md)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(result.to_markdown(), encoding="utf-8")
    return result
