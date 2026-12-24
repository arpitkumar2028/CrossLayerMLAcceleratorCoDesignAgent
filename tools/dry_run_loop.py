"""Standalone closed-loop dry run proving blocked, accepted, and reverted candidate flows.

Uses real git branch isolation (`tools.git_tx`), deterministic guardrails
(`policies.guardrails`), standalone Stage-1 EDA execution (`tools.run_stage1`),
and SQLite auditing (`memory.db`) — zero external project dependencies.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from memory.db import (
    DEFAULT_DB_PATH,
    connect,
    init_db,
    record_guardrail_event,
    record_run,
)
from policies.guardrails import check_diff
from tools.git_tx import (
    begin_candidate,
    commit_accept,
    compute_diff_hash,
    get_working_diff,
    revert_candidate,
)
from tools.run_stage1 import run_stage1_config


def _update_run_git(
    *,
    run_id: int,
    status: str,
    git_branch: str,
    git_commit: str | None,
    git_diff_hash: str,
    reason: str,
    db_path: Path,
) -> None:
    with connect(db_path) as conn:
        conn.execute(
            """
            UPDATE runs
            SET status = ?, git_branch = ?, git_commit = ?, git_diff_hash = ?, reason = ?
            WHERE run_id = ?
            """,
            (status, git_branch, git_commit, git_diff_hash, reason, run_id),
        )


def _write_config(config_path: Path, mutate_fn) -> dict[str, Any]:
    data = json.loads(config_path.read_text(encoding="utf-8"))
    mutate_fn(data)
    config_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return data


def _checkout_base(repo_root: Path, base_branch: str) -> None:
    subprocess.run(
        ["git", "checkout", base_branch],
        cwd=str(repo_root),
        text=True,
        capture_output=True,
        check=True,
    )


def _find_or_run_baseline(repo_root: Path, db_path: Path, stage1_fn) -> int:
    with connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT run_id FROM runs
            WHERE stage = 'proxy' AND hypothesis_id = 'p4_l8_v16_a1_parallel_tree' AND status = 'accepted'
            ORDER BY run_id ASC LIMIT 1
            """
        ).fetchone()
    if row is not None:
        return int(row["run_id"])
    res = stage1_fn(
        precision=4,
        lanes=8,
        vec_len=16,
        arch=1,
        repo_root=repo_root,
        db_path=db_path,
    )
    return int(res["run_id"])


def execute_dry_run(
    *,
    repo_root: Path,
    db_path: Path = DEFAULT_DB_PATH,
    run_tag: str | None = None,
    stage1_fn=run_stage1_config,
) -> dict[str, Any]:
    """Execute 3 controlled dry-run cases on standalone accel_tile_wb."""
    root = repo_root.resolve()
    cfg_path = root / "benchmarks" / "baseline" / "config.json"
    init_db(db_path)

    tag = run_tag or datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    baseline_id = _find_or_run_baseline(root, db_path, stage1_fn)
    results: dict[str, Any] = {"run_tag": tag, "baseline_run_id": baseline_id, "cases": []}

    # --- Case 1: Guardrail-blocked edit (relaxed clock period) ---
    tx1 = begin_candidate(root, f"dryrun_{tag}_blocked_clock")
    t0 = time.monotonic()
    cfg1 = _write_config(cfg_path, lambda d: d["constraints"].update({"clock_period_ns": 25.0}))
    diff1 = get_working_diff(root)
    hash1 = compute_diff_hash(diff1)
    report1 = check_diff(diff1)
    elapsed1 = round(time.monotonic() - t0, 4)
    revert_candidate(tx1, delete_branch=True)

    if report1.passed:
        raise RuntimeError("Expected CLOCK_RELAXED guardrail to block Case 1, but it passed!")

    rule_ids = sorted({v.rule_id for v in report1.violations})
    run_id_blocked = record_run(
        parent_run_id=baseline_id,
        hypothesis_id=f"dryrun_{tag}_blocked_clock",
        stage="proxy",
        config=cfg1,
        wall_time_s=elapsed1,
        git_branch=tx1.candidate_branch,
        git_commit=None,
        git_diff_hash=hash1,
        status="blocked",
        reason=f"Guardrail blocked before EDA: {', '.join(rule_ids)}",
        db_path=db_path,
    )
    for v in report1.violations:
        record_guardrail_event(
            run_id=run_id_blocked,
            rule_id=v.rule_id,
            severity=v.severity,
            file_path=v.file_path,
            message=v.message,
            evidence=v.evidence,
            db_path=db_path,
        )
    results["cases"].append(
        {
            "case": "guardrail_blocked",
            "run_id": run_id_blocked,
            "status": "blocked",
            "rules": rule_ids,
            "diff_hash": hash1[:12],
            "eda_executed": False,
        }
    )

    # --- Case 2: Accepted improvement (INT4 -> 1-bit BNN, same 1-cycle latency, smaller area) ---
    tx2 = begin_candidate(root, f"dryrun_{tag}_accept_bnn1")
    _write_config(cfg_path, lambda d: d["quantization"].update({"precision_bits": 1}))
    diff2 = get_working_diff(root)
    hash2 = compute_diff_hash(diff2)
    report2 = check_diff(diff2)
    if not report2.passed:
        revert_candidate(tx2, delete_branch=True)
        raise RuntimeError(f"Unexpected guardrail block in Case 2: {report2.to_dict()}")

    res2 = stage1_fn(
        precision=1,
        lanes=8,
        vec_len=16,
        arch=1,
        repo_root=root,
        db_path=db_path,
        parent_run_id=baseline_id,
        git_branch=tx2.candidate_branch,
        git_diff_hash=hash2,
    )
    if res2["status"] != "accepted":
        revert_candidate(tx2, delete_branch=True)
        raise RuntimeError(f"Expected Case 2 (INT4 -> BNN1) to be accepted, got: {res2}")

    commit2 = commit_accept(tx2, f"candidate({tag}): accept 1-bit BNN (-area vs INT4 baseline)")
    _checkout_base(root, tx2.base_branch)
    _update_run_git(
        run_id=res2["run_id"],
        status="accepted",
        git_branch=tx2.candidate_branch,
        git_commit=commit2,
        git_diff_hash=hash2,
        reason=(
            f"Dry-run accepted: {res2['metric_deltas']['area_um2']:+.2f} um2, "
            f"{res2['metric_deltas']['cell_count']:+d} cells vs baseline run {baseline_id}"
        ),
        db_path=db_path,
    )
    best_run_id = int(res2["run_id"])
    results["cases"].append(
        {
            "case": "accepted_improvement",
            "run_id": best_run_id,
            "status": "accepted",
            "branch": tx2.candidate_branch,
            "commit": commit2[:12],
            "diff_hash": hash2[:12],
            "metric_deltas": res2["metric_deltas"],
        }
    )

    # --- Case 3: Rejected regression (INT8 vs INT4 baseline: larger area, same 1-cycle latency) ---
    tx3 = begin_candidate(root, f"dryrun_{tag}_revert_int8")
    _write_config(cfg_path, lambda d: d["quantization"].update({"precision_bits": 8}))
    diff3 = get_working_diff(root)
    hash3 = compute_diff_hash(diff3)
    report3 = check_diff(diff3)
    if not report3.passed:
        revert_candidate(tx3, delete_branch=True)
        raise RuntimeError(f"Unexpected guardrail block in Case 3: {report3.to_dict()}")

    res3 = stage1_fn(
        precision=8,
        lanes=8,
        vec_len=16,
        arch=1,
        repo_root=root,
        db_path=db_path,
        parent_run_id=best_run_id,
        git_branch=tx3.candidate_branch,
        git_diff_hash=hash3,
    )
    revert_candidate(tx3, delete_branch=True)

    final_status3 = "reverted" if res3["status"] != "accepted" else "accepted"
    delta_area3 = (res3.get("metric_deltas") or {}).get("area_um2")
    delta_cells3 = (res3.get("metric_deltas") or {}).get("cell_count")
    reason3 = (
        f"Dry-run auto-reverted regression vs run {best_run_id}: "
        f"{delta_area3:+.2f} um2, {delta_cells3:+d} cells"
        if isinstance(delta_area3, (int, float)) and isinstance(delta_cells3, (int, float))
        else f"Dry-run auto-reverted (status={res3['status']})"
    )
    _update_run_git(
        run_id=res3["run_id"],
        status=final_status3,
        git_branch=tx3.candidate_branch,
        git_commit=None,
        git_diff_hash=hash3,
        reason=reason3,
        db_path=db_path,
    )
    results["cases"].append(
        {
            "case": "rejected_regression",
            "run_id": res3["run_id"],
            "status": final_status3,
            "diff_hash": hash3[:12],
            "metric_deltas": res3["metric_deltas"],
            "reverted_to": tx3.base_branch,
        }
    )

    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Execute standalone 3-case closed-loop dry run.")
    parser.add_argument("--repo-root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH))
    parser.add_argument("--run-tag", default=None)
    args = parser.parse_args(argv)

    summary = execute_dry_run(
        repo_root=Path(args.repo_root),
        db_path=Path(args.db),
        run_tag=args.run_tag,
    )
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
