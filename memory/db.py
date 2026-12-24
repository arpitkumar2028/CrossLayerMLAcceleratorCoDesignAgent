"""Minimal SQLite persistence layer for memory/runs.db."""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "runs.db"
SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"


def connect(db_path: Path | str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db(db_path: Path | str = DEFAULT_DB_PATH) -> Path:
    """Create tables and indexes idempotently from schema.sql."""
    path = Path(db_path)
    schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    with connect(path) as conn:
        conn.executescript(schema_sql)
    return path


def _dumps_or_none(value: dict[str, Any] | None) -> str | None:
    if value is None:
        return None
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def record_run(
    *,
    stage: str,
    config: dict[str, Any],
    status: str = "pending",
    parent_run_id: int | None = None,
    hypothesis_id: str | None = None,
    proxy_metrics: dict[str, Any] | None = None,
    signoff_metrics: dict[str, Any] | None = None,
    metric_deltas: dict[str, Any] | None = None,
    wall_time_s: float | None = None,
    git_branch: str | None = None,
    git_commit: str | None = None,
    git_diff_hash: str | None = None,
    reason: str | None = None,
    log_dir: str | None = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> int:
    """Insert a run row and return its run_id."""
    init_db(db_path)
    with connect(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO runs (
                parent_run_id, hypothesis_id, stage, config_json,
                proxy_metrics_json, signoff_metrics_json, metric_deltas_json,
                wall_time_s, git_branch, git_commit, git_diff_hash,
                status, reason, log_dir
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                parent_run_id,
                hypothesis_id,
                stage,
                json.dumps(config, sort_keys=True, separators=(",", ":")),
                _dumps_or_none(proxy_metrics),
                _dumps_or_none(signoff_metrics),
                _dumps_or_none(metric_deltas),
                wall_time_s,
                git_branch,
                git_commit,
                git_diff_hash,
                status,
                reason,
                log_dir,
            ),
        )
        return int(cur.lastrowid)


def record_guardrail_event(
    *,
    run_id: int,
    rule_id: str,
    severity: str,
    message: str,
    file_path: str | None = None,
    evidence: str | None = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> int:
    with connect(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO guardrail_events (run_id, rule_id, severity, file_path, message, evidence)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (run_id, rule_id, severity, file_path, message, evidence),
        )
        return int(cur.lastrowid)


def _decode_row(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    for key in ("config_json", "proxy_metrics_json", "signoff_metrics_json", "metric_deltas_json"):
        raw = data.get(key)
        data[key.removesuffix("_json")] = json.loads(raw) if raw is not None else None
    return data


def get_run(run_id: int, db_path: Path | str = DEFAULT_DB_PATH) -> dict[str, Any] | None:
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    return _decode_row(row) if row is not None else None


def list_runs(
    *,
    status: str | None = None,
    stage: str | None = None,
    limit: int = 50,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if stage is not None:
        clauses.append("stage = ?")
        params.append(stage)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)
    with connect(db_path) as conn:
        rows = conn.execute(
            f"SELECT * FROM runs {where} ORDER BY run_id DESC LIMIT ?",
            params,
        ).fetchall()
    return [_decode_row(r) for r in rows]


def _dominates(
    a: dict[str, float],
    b: dict[str, float],
    minimize: Iterable[str],
    maximize: Iterable[str],
) -> bool:
    """Return True if point `a` Pareto-dominates point `b`."""
    strictly_better = False
    for key in minimize:
        if a[key] > b[key]:
            return False
        if a[key] < b[key]:
            strictly_better = True
    for key in maximize:
        if a[key] < b[key]:
            return False
        if a[key] > b[key]:
            strictly_better = True
    return strictly_better


def get_pareto_frontier(
    *,
    stage: str = "signoff",
    minimize: tuple[str, ...] = ("area_um2", "total_power_mw"),
    maximize: tuple[str, ...] = ("wns_ns",),
    db_path: Path | str = DEFAULT_DB_PATH,
) -> list[dict[str, Any]]:
    """Compute non-dominated accepted runs for the requested stage.

    Runs missing any objective metric (None/NULL) are excluded rather than imputed.
    """
    metric_field = "signoff_metrics" if stage == "signoff" else "proxy_metrics"
    candidates: list[tuple[dict[str, Any], dict[str, float]]] = []
    required_keys = (*minimize, *maximize)
    for run in list_runs(status="accepted", stage=stage, limit=10_000, db_path=db_path):
        metrics = run.get(metric_field) or {}
        if all(isinstance(metrics.get(k), (int, float)) for k in required_keys):
            vec = {k: float(metrics[k]) for k in required_keys}
            candidates.append((run, vec))

    frontier: list[dict[str, Any]] = []
    for i, (run_i, vec_i) in enumerate(candidates):
        dominated = any(
            j != i and _dominates(vec_j, vec_i, minimize, maximize)
            for j, (_, vec_j) in enumerate(candidates)
        )
        if not dominated:
            frontier.append(run_i)
    return frontier


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage memory/runs.db")
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH), help="Path to SQLite database")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="Initialize database schema")
    p_list = sub.add_parser("list", help="List recent runs as JSON")
    p_list.add_argument("--status", default=None)
    p_list.add_argument("--stage", default=None)
    p_list.add_argument("--limit", type=int, default=20)

    p_show = sub.add_parser("show", help="Show one run as JSON")
    p_show.add_argument("run_id", type=int)

    p_pareto = sub.add_parser("pareto", help="Show Pareto-optimal accepted runs")
    p_pareto.add_argument("--stage", choices=("proxy", "signoff"), default="signoff")

    args = parser.parse_args(argv)
    if args.cmd == "init":
        path = init_db(args.db)
        print(json.dumps({"ok": True, "db_path": str(path)}))
        return 0
    if args.cmd == "list":
        print(json.dumps(list_runs(status=args.status, stage=args.stage, limit=args.limit, db_path=args.db), indent=2))
        return 0
    if args.cmd == "show":
        row = get_run(args.run_id, db_path=args.db)
        if row is None:
            print(json.dumps({"error": f"run_id {args.run_id} not found"}))
            return 1
        print(json.dumps(row, indent=2))
        return 0
    if args.cmd == "pareto":
        if args.stage == "proxy":
            frontier = get_pareto_frontier(
                stage="proxy",
                minimize=("area_um2", "est_total_energy_pj", "est_total_cycles"),
                maximize=("quant_accuracy",),
                db_path=args.db,
            )
        else:
            frontier = get_pareto_frontier(stage="signoff", db_path=args.db)
        print(json.dumps(frontier, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
