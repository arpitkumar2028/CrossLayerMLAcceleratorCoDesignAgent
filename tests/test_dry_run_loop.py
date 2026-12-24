"""Unit test for tools/dry_run_loop.py using a temp git repo and fake Stage-1 runner."""

import json
import subprocess

from memory.db import connect, init_db, record_run
from tools.dry_run_loop import execute_dry_run


def _make_temp_repo(path):
    subprocess.run(["git", "init", "-b", "main"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(path), check=True)
    cfg_dir = path / "benchmarks" / "baseline"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.json").write_text(
        json.dumps(
            {
                "quantization": {"precision_bits": 4},
                "compute_tile": {"num_lanes": 8, "vec_len": 16, "arch_sel": 1},
                "constraints": {"clock_period_ns": 15.0},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=str(path), check=True)
    subprocess.run(["git", "commit", "-m", "baseline"], cwd=str(path), check=True, capture_output=True)


def test_dry_run_executes_blocked_accepted_reverted(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _make_temp_repo(repo)
    db = tmp_path / "runs.db"
    init_db(db)

    base_id = record_run(
        stage="proxy",
        hypothesis_id="p4_l8_v16_a1_parallel_tree",
        status="accepted",
        config={"quantization": {"precision_bits": 4}},
        proxy_metrics={"cell_count": 5000, "ff_count": 1000, "area_um2": 50000.0, "latency_cycles": 1, "sim_passed": True},
        db_path=db,
    )

    def fake_stage1(*, precision, lanes, vec_len, arch, repo_root, db_path, parent_run_id=None, git_branch=None, git_diff_hash=None):
        table = {
            1: ("accepted", 2500, 25000.0, -25000.0, -2500),
            8: ("rejected", 9000, 90000.0, 65000.0, 6500),
        }
        status, cells, area, d_area, d_cells = table[precision]
        rid = record_run(
            parent_run_id=parent_run_id,
            hypothesis_id=f"fake_p{precision}",
            stage="proxy",
            config={"precision_bits": precision},
            proxy_metrics={"cell_count": cells, "ff_count": 1000, "area_um2": area, "latency_cycles": 1, "sim_passed": True},
            metric_deltas={"cell_count": d_cells, "area_um2": d_area},
            git_branch=git_branch,
            git_diff_hash=git_diff_hash,
            status=status,
            db_path=db_path,
        )
        return {
            "run_id": rid,
            "status": status,
            "metric_deltas": {"cell_count": d_cells, "area_um2": d_area},
        }

    summary = execute_dry_run(repo_root=repo, db_path=db, run_tag="t1", stage1_fn=fake_stage1)
    assert summary["baseline_run_id"] == base_id
    statuses = [c["status"] for c in summary["cases"]]
    assert statuses == ["blocked", "accepted", "reverted"]

    dirty = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo),
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()
    assert dirty == ""
    branch = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=str(repo),
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()
    assert branch == "main"

    with connect(db) as conn:
        ev = conn.execute("SELECT rule_id, severity FROM guardrail_events").fetchall()
    assert [(r["rule_id"], r["severity"]) for r in ev] == [("CLOCK_RELAXED", "block")]
