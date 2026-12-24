"""Transactional git branch/diff/rollback helpers for candidate evaluations."""

from __future__ import annotations

import hashlib
import subprocess
from dataclasses import dataclass
from pathlib import Path


class GitTxError(RuntimeError):
    """Raised when a git transaction command fails."""


@dataclass(frozen=True)
class CandidateTx:
    repo_root: Path
    base_branch: str
    base_commit: str
    candidate_branch: str


def _git(repo_root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        text=True,
        capture_output=True,
        check=False,
    )
    if check and proc.returncode != 0:
        raise GitTxError(f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()}")
    return proc


def compute_diff_hash(diff_text: str) -> str:
    """Return a deterministic SHA-256 hex digest of a normalized unified diff."""
    normalized = diff_text.replace("\r\n", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def get_working_diff(repo_root: Path | str, base_ref: str = "HEAD") -> str:
    return _git(Path(repo_root), "diff", base_ref).stdout


def begin_candidate(repo_root: Path | str, candidate_name: str) -> CandidateTx:
    """Create and switch to an isolated branch from the current clean HEAD."""
    root = Path(repo_root).resolve()
    status = _git(root, "status", "--porcelain").stdout.strip()
    if status:
        raise GitTxError(f"Repository is dirty; commit or stash before starting candidate:\n{status}")
    base_branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    base_commit = _git(root, "rev-parse", "HEAD").stdout.strip()
    branch = f"candidate/{candidate_name}"
    _git(root, "checkout", "-b", branch)
    return CandidateTx(
        repo_root=root,
        base_branch=base_branch,
        base_commit=base_commit,
        candidate_branch=branch,
    )


def commit_accept(tx: CandidateTx, message: str) -> str:
    """Stage and commit accepted edits on the candidate branch and return commit SHA."""
    _git(tx.repo_root, "add", "-A")
    diff_cached = _git(tx.repo_root, "diff", "--cached", "--quiet", check=False)
    if diff_cached.returncode == 0:
        return _git(tx.repo_root, "rev-parse", "HEAD").stdout.strip()
    _git(tx.repo_root, "commit", "-m", message)
    return _git(tx.repo_root, "rev-parse", "HEAD").stdout.strip()


def revert_candidate(tx: CandidateTx, *, delete_branch: bool = True) -> None:
    """Hard-revert all working-tree changes, return to base branch, and optionally drop branch."""
    _git(tx.repo_root, "reset", "--hard", tx.base_commit)
    _git(tx.repo_root, "clean", "-fd")
    _git(tx.repo_root, "checkout", tx.base_branch)
    if delete_branch:
        _git(tx.repo_root, "branch", "-D", tx.candidate_branch)
