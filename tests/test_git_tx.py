"""Unit tests for tools/git_tx.py candidate branch and auto-revert."""

import subprocess

from tools.git_tx import (
    begin_candidate,
    commit_accept,
    compute_diff_hash,
    get_working_diff,
    revert_candidate,
)


def _init_temp_repo(path):
    subprocess.run(["git", "init", "-b", "main"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(path), check=True)
    (path / "rtl.v").write_text("module top; endmodule\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(path), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(path), check=True, capture_output=True)


def test_revert_cleans_working_tree(tmp_path):
    _init_temp_repo(tmp_path)
    tx = begin_candidate(tmp_path, "exp1")
    (tmp_path / "rtl.v").write_text("module top; wire bad; endmodule\n", encoding="utf-8")
    (tmp_path / "untracked.tmp").write_text("junk\n", encoding="utf-8")

    diff = get_working_diff(tmp_path)
    assert len(compute_diff_hash(diff)) == 64

    revert_candidate(tx)
    assert (tmp_path / "rtl.v").read_text(encoding="utf-8") == "module top; endmodule\n"
    assert not (tmp_path / "untracked.tmp").exists()
    branch = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=str(tmp_path),
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()
    assert branch == "main"


def test_commit_accept_returns_new_sha(tmp_path):
    _init_temp_repo(tmp_path)
    tx = begin_candidate(tmp_path, "exp2")
    (tmp_path / "rtl.v").write_text("module top; wire ok; endmodule\n", encoding="utf-8")
    new_sha = commit_accept(tx, "accepted exp2")
    assert new_sha != tx.base_commit
