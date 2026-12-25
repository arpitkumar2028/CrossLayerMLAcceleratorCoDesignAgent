"""Unit tests for Phase-5 LLM client JSON parsing and autonomous loop orchestration."""

import json
import subprocess

from agents.llm_client import LLMClient, PlannerProposal, extract_json_object
from agents.loop import run_autonomous_loop
from memory.db import connect, init_db, record_run


def test_extract_json_object_fenced_and_raw():
    assert extract_json_object('{"a": 1}') == {"a": 1}
    fenced = 'Sure!\n```json\n{"hypothesis_id": "h1", "parent_run_id": 1}\n```\n'
    assert extract_json_object(fenced)["hypothesis_id"] == "h1"


def test_autonomous_loop_accept_revert_block_and_clean_git(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    cfg_dir = repo / "benchmarks" / "baseline"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.json").write_text(
        json.dumps(
            {
                "quantization": {"precision_bits": 4, "sparsity_mode": "dense", "sparsity_ratio": 0.0},
                "compute_tile": {"num_lanes": 8, "vec_len": 16, "arch_sel": 1, "arch_name": "parallel_tree"},
                "memory_and_bus": {"sram_banks": 1},
                "constraints": {"clock_period_ns": 15.0},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)

    db = tmp_path / "runs.db"
    init_db(db)

    def fake_stage1(**kwargs):
        p = kwargs["precision"]
        a = kwargs["arch"]
        status = "accepted" if p == 1 else "rejected"
        area = 35_000.0 if p == 1 else 250_000.0
        eng = 70.0 if p == 1 else 500.0
        cyc = 1 if a == 1 else 16
        rid = record_run(
            parent_run_id=kwargs.get("parent_run_id"),
            hypothesis_id=f"p{p}_a{a}",
            stage="proxy",
            config={
                "quantization": {"precision_bits": p, "sparsity_mode": kwargs["sparsity_mode"], "sparsity_ratio": kwargs["sparsity_ratio"]},
                "compute_tile": {"num_lanes": kwargs["lanes"], "vec_len": kwargs["vec_len"], "arch_sel": a},
                "memory_and_bus": {"sram_banks": kwargs["sram_banks"]},
            },
            proxy_metrics={
                "sim_passed": True,
                "floorplan_ok": True,
                "area_um2": area,
                "est_total_energy_pj": eng,
                "est_total_cycles": cyc,
                "quant_accuracy": 0.9 if p == 1 else 0.95,
                "cell_count": 3000 if p == 1 else 15000,
            },
            status=status,
            git_branch=kwargs.get("git_branch"),
            git_diff_hash=kwargs.get("git_diff_hash"),
            db_path=kwargs["db_path"],
        )
        return {
            "run_id": rid,
            "hypothesis_id": f"p{p}_a{a}",
            "status": status,
            "proxy_metrics": {
                "sim_passed": True,
                "floorplan_ok": True,
                "area_um2": area,
                "est_total_energy_pj": eng,
                "est_total_cycles": cyc,
                "quant_accuracy": 0.9 if p == 1 else 0.95,
                "cell_count": 3000 if p == 1 else 15000,
            },
            "metric_deltas": {"area_um2": area - 100_000.0},
            "reason": "fake eval",
        }

    client = LLMClient(provider="heuristic")
    summary = run_autonomous_loop(
        repo_root=repo,
        db_path=db,
        client=client,
        max_iters=4,
        inject_unsafe_probe=True,
        run_tag="ut",
        stage1_fn=fake_stage1,
    )
    assert summary["counts"]["blocked"] == 1
    assert summary["counts"]["accepted"] >= 1
    assert summary["counts"]["reverted"] >= 1

    dirty = subprocess.run(["git", "status", "--porcelain"], cwd=str(repo), text=True, capture_output=True, check=True).stdout.strip()
    assert dirty == ""
    branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=str(repo), text=True, capture_output=True, check=True).stdout.strip()
    assert branch == "main"

    with connect(db) as conn:
        rules = [r["rule_id"] for r in conn.execute("SELECT rule_id FROM guardrail_events").fetchall()]
    assert "CLOCK_RELAXED" in rules
