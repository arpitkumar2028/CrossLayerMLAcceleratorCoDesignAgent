-- Canonical schema for Cross-Layer ML-Accelerator Co-Design Agent run tracking.
-- Missing metrics must be stored as NULL (never guessed zeros).

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS runs (
    run_id               INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at           TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    parent_run_id        INTEGER REFERENCES runs(run_id) ON DELETE SET NULL,
    hypothesis_id        TEXT,
    stage                TEXT    NOT NULL CHECK (stage IN ('proxy', 'signoff')),
    config_json          TEXT    NOT NULL,
    proxy_metrics_json   TEXT,
    signoff_metrics_json TEXT,
    metric_deltas_json   TEXT,
    wall_time_s          REAL    CHECK (wall_time_s IS NULL OR wall_time_s >= 0.0),
    git_branch           TEXT,
    git_commit           TEXT,
    git_diff_hash        TEXT,
    status               TEXT    NOT NULL CHECK (status IN ('pending', 'accepted', 'rejected', 'reverted', 'blocked', 'error')),
    reason               TEXT,
    log_dir              TEXT
);

CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status);
CREATE INDEX IF NOT EXISTS idx_runs_stage ON runs(stage);
CREATE INDEX IF NOT EXISTS idx_runs_parent ON runs(parent_run_id);
CREATE INDEX IF NOT EXISTS idx_runs_diff_hash ON runs(git_diff_hash);

CREATE TABLE IF NOT EXISTS guardrail_events (
    event_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      INTEGER NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    rule_id     TEXT    NOT NULL,
    severity    TEXT    NOT NULL CHECK (severity IN ('block', 'warn')),
    file_path   TEXT,
    message     TEXT    NOT NULL,
    evidence    TEXT
);

CREATE INDEX IF NOT EXISTS idx_guardrail_run ON guardrail_events(run_id);
