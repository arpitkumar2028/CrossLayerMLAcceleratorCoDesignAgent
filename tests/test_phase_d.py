"""Tests for Phase D: Alembic migrations, ORM, object storage, evidence bundles, and concurrency."""

from __future__ import annotations

import io
import json
import sqlite3
import tarfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from codesign_worker.evidence import build_evidence_bundle, verify_evidence_bundle
from codesign_worker.exit_codes import ExitCode
from codesign_worker.storage import LocalArtifactStore, sanitize_key, sha256_bytes
from codesign_worker.tasks import execute_worker_job_impl
from memory.engine import (
    add_guardrail_event,
    create_db_engine,
    create_run,
    create_sweep,
    get_run_with_events,
    record_pareto_point,
)
from memory.migrate import downgrade_db, upgrade_db


def test_alembic_fresh_sqlite_upgrade_and_downgrade(tmp_path: Path) -> None:
    db_file = tmp_path / "phase_d.db"
    url = f"sqlite:///{db_file.as_posix()}"

    upgrade_db(url, "head")
    engine = create_db_engine(url)
    try:
        sweep_id = create_sweep(engine, name="unit_sweep", strategy="heuristic", budget=4, seed=7)
        run_id = create_run(
            engine,
            stage="signoff",
            sweep_id=sweep_id,
            config={"precision_bits": 4},
            status="accepted",
            worker_id="worker-a",
            llm_prompt_digest="a" * 64,
            llm_response_digest="b" * 64,
        )
        add_guardrail_event(
            engine,
            run_id=run_id,
            rule_id="TEST_WARN",
            severity="warn",
            file_path="benchmarks/baseline/config.json",
            message="Sample warning",
        )
        pt_id = record_pareto_point(
            engine,
            sweep_id=sweep_id,
            run_id=run_id,
            stage="signoff",
            objectives={"area_um2": 40441.3, "total_power_mw": 2.456, "wns_ns": 4.539},
            dominated=False,
            adp_um2_cycles=647060.8,
            edp_pj_cycles=1414.6,
        )
        assert pt_id > 0

        run_dict, events = get_run_with_events(engine, run_id)
        assert run_dict["sweep_id"] == sweep_id
        assert run_dict["worker_id"] == "worker-a"
        assert run_dict["llm_prompt_digest"] == "a" * 64
        assert len(events) == 1
        assert events[0]["rule_id"] == "TEST_WARN"
    finally:
        engine.dispose()

    downgrade_db(url, "base")
    conn = sqlite3.connect(str(db_file))
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "sweeps" not in tables
        assert "pareto_points" not in tables
        assert "runs" not in tables
        assert "guardrail_events" not in tables
    finally:
        conn.close()


def test_alembic_upgrades_legacy_sqlite_preserving_rows(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy.db"
    schema_sql = (Path(__file__).resolve().parents[1] / "memory" / "schema.sql").read_text(encoding="utf-8")
    conn = sqlite3.connect(str(db_file))
    try:
        conn.executescript(schema_sql)
        conn.execute(
            "INSERT INTO runs (stage, config_json, status, reason) VALUES ('signoff', '{\"p\":1}', 'accepted', 'legacy')"
        )
        conn.commit()
    finally:
        conn.close()

    url = f"sqlite:///{db_file.as_posix()}"
    upgrade_db(url, "head")

    engine = create_db_engine(url)
    try:
        run_dict, _ = get_run_with_events(engine, 1)
        assert run_dict["reason"] == "legacy"
        assert run_dict["sweep_id"] is None
        assert run_dict["evidence_bundle_uri"] is None
    finally:
        engine.dispose()


def test_local_artifact_store_and_key_sanitization(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path / "store")
    for bad in ("", "../escape.rpt", "/etc/passwd", "a\\b.gds", "a\x00b"):
        with pytest.raises(ValueError):
            sanitize_key(bad)

    obj = store.put_bytes("sweeps/1/runs/2/design.gds", b"GDS_BYTES")
    assert obj.sha256 == sha256_bytes(b"GDS_BYTES")
    assert store.exists("sweeps/1/runs/2/design.gds")
    assert store.get_bytes("sweeps/1/runs/2/design.gds") == b"GDS_BYTES"
    assert store.list_keys("sweeps/1") == ["sweeps/1/runs/2/design.gds"]


def test_evidence_bundle_roundtrip_and_tamper_detection(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "design.gds").write_bytes(b"FAKE_GDS")
    (log_dir / "design.def").write_text("DESIGN foo ;\n", encoding="utf-8")
    (log_dir / "design.spef").write_text("*SPEF\n", encoding="utf-8")
    (log_dir / "sta.rpt").write_text("wns max 1.25\n", encoding="utf-8")

    store = LocalArtifactStore(tmp_path / "artifacts")
    bundle_path = tmp_path / "evidence_pack.tar.gz"
    res = build_evidence_bundle(
        run_id=42,
        sweep_id=7,
        worker_id="w-1",
        status="accepted",
        stage="signoff",
        config={"precision_bits": 4},
        signoff_metrics={"area_um2": 40000.0, "wns_ns": 1.25},
        diff_text="--- a/x\n+++ b/x\n",
        guardrail_events=[{"rule_id": "R1", "severity": "warn", "message": "ok"}],
        llm_provider="offline_heuristic",
        llm_model="none",
        llm_prompt_text="prompt secret api_key_redacted",
        llm_response_text='{"delta": {}}',
        log_dir=log_dir,
        output_path=bundle_path,
        store=store,
    )
    assert res.stored_object is not None
    assert store.exists(res.stored_object.key)

    report = verify_evidence_bundle(bundle_path)
    assert report["valid"] is True
    assert report["errors"] == []
    assert report["run_id"] == 42
    assert report["guardrail_summary"]["warn_count"] == 1

    # Tamper with one byte inside logs/sta.rpt and verify rejection
    tampered_buf = io.BytesIO()
    with tarfile.open(bundle_path, "r:gz") as src, tarfile.open(fileobj=tampered_buf, mode="w:gz") as dst:
        for member in src.getmembers():
            data = src.extractfile(member).read()
            if member.name == "logs/sta.rpt":
                data = b"wns max 999.0\n"
            info = tarfile.TarInfo(name=member.name)
            info.size = len(data)
            dst.addfile(info, io.BytesIO(data))
    bad_report = verify_evidence_bundle(tampered_buf.getvalue())
    assert bad_report["valid"] is False
    assert any("SHA-256 mismatch" in e for e in bad_report["errors"])

    # Ensure raw prompt text was NOT persisted (digest only)
    with tarfile.open(bundle_path, "r:gz") as tar:
        llm_doc = json.loads(tar.extractfile("llm_digests.json").read().decode("utf-8"))
    assert "api_key_redacted" not in json.dumps(llm_doc)
    assert len(llm_doc["prompt_sha256"]) == 64


def test_two_concurrent_worker_jobs_sqlite_and_local_store(tmp_path: Path) -> None:
    db_file = tmp_path / "concurrent.db"
    url = f"sqlite:///{db_file.as_posix()}"
    upgrade_db(url, "head")
    store = LocalArtifactStore(tmp_path / "artifacts")

    engine = create_db_engine(url)
    try:
        sweep_id = create_sweep(engine, name="concurrency_test", budget=2)
    finally:
        engine.dispose()

    payloads = [
        {
            "sweep_id": sweep_id,
            "stage": "signoff",
            "mode": "smoke",
            "config": {"precision_bits": 1, "fixture_area_um2": 40441.3, "fixture_wns_ns": 4.5},
            "diff_text": "--- a/cfg\n+++ b/cfg\n",
            "llm_prompt_text": "job 1 prompt",
            "llm_response_text": "job 1 response",
        },
        {
            "sweep_id": sweep_id,
            "stage": "signoff",
            "mode": "smoke",
            "config": {"precision_bits": 4, "fixture_area_um2": 64335.5, "fixture_wns_ns": 0.5},
            "diff_text": "--- a/cfg\n+++ b/cfg\n",
            "llm_prompt_text": "job 2 prompt",
            "llm_response_text": "job 2 response",
        },
    ]

    with ThreadPoolExecutor(max_workers=2) as ex:
        futs = [
            ex.submit(execute_worker_job_impl, p, database_url=url, store=store, worker_id=f"thread-{i}")
            for i, p in enumerate(payloads)
        ]
        results = [f.result() for f in futs]

    assert len(results) == 2
    assert {r["run_id"] for r in results} != set()
    assert len({r["run_id"] for r in results}) == 2
    assert len({r["artifact_prefix"] for r in results}) == 2

    for r in results:
        assert r["ok"] is True
        assert r["exit_code"] == int(ExitCode.PASS)
        bundle_bytes = store.get_bytes(r["evidence_bundle_key"])
        v = verify_evidence_bundle(bundle_bytes)
        assert v["valid"] is True, v["errors"]
        assert v["run_id"] == r["run_id"]
        assert v["sweep_id"] == sweep_id
