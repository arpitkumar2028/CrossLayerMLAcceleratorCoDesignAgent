"""Tests for Phase F: `codesign gate`, waivers, secret/netlist redaction, seccomp, and air-gapped flags."""

from __future__ import annotations

import json
import tarfile
from datetime import date
from pathlib import Path

from codesign_worker.evidence import build_evidence_bundle, verify_evidence_bundle
from codesign_worker.exit_codes import ExitCode
from codesign_worker.gate import evaluate_pr_gate, run_gate_from_files
from codesign_worker.redaction import redact_netlist, redact_secrets
from codesign_worker.security import build_airgapped_docker_flags

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "benchmarks" / "ci_samples"


def test_ci_gate_sample_pr_fixtures(tmp_path: Path) -> None:
    pass_res = run_gate_from_files(
        SAMPLES / "baseline.json",
        SAMPLES / "pr_pass.json",
        max_area_delta_pct=5.0,
        out_json=tmp_path / "pass.json",
        out_md=tmp_path / "pass.md",
    )
    assert pass_res.passed is True
    assert pass_res.exit_code == ExitCode.PASS
    assert "PASS" in (tmp_path / "pass.md").read_text(encoding="utf-8")

    wns_res = run_gate_from_files(SAMPLES / "baseline.json", SAMPLES / "pr_fail_wns.json")
    assert wns_res.passed is False
    assert wns_res.exit_code == ExitCode.PPA_REGRESSION

    drc_res = run_gate_from_files(SAMPLES / "baseline.json", SAMPLES / "pr_fail_drc.json")
    assert drc_res.passed is False
    assert drc_res.exit_code == ExitCode.GUARDRAIL_BLOCK

    waived_res = run_gate_from_files(
        SAMPLES / "baseline.json",
        SAMPLES / "pr_fail_drc.json",
        waivers_path=SAMPLES / "waivers.json",
    )
    assert waived_res.passed is True
    assert waived_res.exit_code == ExitCode.PASS
    assert any(f.status == "waived" for f in waived_res.findings)


def test_ci_gate_expired_waiver_lvs_and_missing_metric() -> None:
    base = {"wns_ns": 2.0, "drc_count": 0, "lvs_error_count": 0}
    cand_lvs = {"wns_ns": 2.1, "drc_count": 0, "lvs_error_count": 1}
    expired = [
        {"check": "lvs_error_count", "reason": "old", "approved_by": "lead", "expires_on": "2020-01-01"}
    ]
    res_exp = evaluate_pr_gate(base, cand_lvs, waivers=expired, today=date(2026, 12, 25))
    assert res_exp.passed is False
    assert res_exp.exit_code == ExitCode.GUARDRAIL_BLOCK

    res_missing = evaluate_pr_gate(base, {"wns_ns": None, "drc_count": 0, "lvs_error_count": 0})
    assert res_missing.passed is False
    assert res_missing.exit_code == ExitCode.PARSE_ERROR


def test_secret_and_netlist_redaction_and_evidence_scrub(tmp_path: Path) -> None:
    sample = (
        "LLM_API_KEY=gsk_1234567890abcdefghijklmnop\n"
        "Authorization: Bearer abcdef1234567890abcdef\n"
        "DATABASE_URL=postgresql+psycopg://codesign:supersecret@postgres:5432/codesign\n"
        "csk_1234567890abcdefghijklmnop\n"
    )
    cleaned = redact_secrets(sample)
    assert "gsk_" not in cleaned
    assert "supersecret" not in cleaned
    assert "csk_" not in cleaned
    assert "abcdef1234567890abcdef" not in cleaned

    rtl_and_spice = (
        "module top;\n"
        "// @CONFIDENTIAL_BEGIN\n"
        "assign secret_key = 128'hdeadbeef;\n"
        "// @CONFIDENTIAL_END\n"
        ".subckt secret_macro A B\n"
        "X1 A B inv\n"
        ".ends secret_macro\n"
    )
    red_nl = redact_netlist(rtl_and_spice)
    assert "deadbeef" not in red_nl
    assert "X1 A B inv" not in red_nl
    assert "REDACTED_CONFIDENTIAL_BLOCK" in red_nl
    assert "REDACTED_NETLIST_INTERNALS" in red_nl

    # Evidence bundle must scrub leaked secrets from diff.patch and logs automatically
    bundle_path = tmp_path / "evidence_pack.tar.gz"
    build_evidence_bundle(
        run_id=99,
        status="accepted",
        stage="signoff",
        diff_text=sample,
        extra_logs={"run.log": sample.encode("utf-8")},
        output_path=bundle_path,
    )
    ver = verify_evidence_bundle(bundle_path)
    assert ver["valid"] is True
    with tarfile.open(bundle_path, "r:gz") as tar:
        diff_out = tar.extractfile("diff.patch").read().decode("utf-8")
        log_out = tar.extractfile("logs/run.log").read().decode("utf-8")
    assert "gsk_" not in diff_out and "gsk_" not in log_out
    assert "supersecret" not in diff_out and "supersecret" not in log_out


def test_seccomp_profile_and_airgapped_docker_flags(tmp_path: Path) -> None:
    seccomp_file = ROOT / "security" / "seccomp-eda.json"
    doc = json.loads(seccomp_file.read_text(encoding="utf-8"))
    assert doc["defaultAction"] == "SCMP_ACT_ALLOW"
    blocked = set(doc["syscalls"][0]["names"])
    assert {"ptrace", "mount", "bpf", "unshare", "setns"} <= blocked

    flags = build_airgapped_docker_flags(tmp_path, seccomp_profile=seccomp_file)
    joined = " ".join(flags)
    assert "--network none" in joined
    assert "--read-only" in joined
    assert "--cap-drop ALL" in joined
    assert "no-new-privileges:true" in joined
    assert "--user 10001:10001" in joined
    assert ":ro" in joined
