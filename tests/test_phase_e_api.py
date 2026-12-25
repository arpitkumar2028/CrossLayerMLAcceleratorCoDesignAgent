"""Tests for Phase E: FastAPI control plane, RBAC, org quotas, webhooks, demo UI & artifacts."""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from fastapi.testclient import TestClient

from codesign_api.app import create_app
from codesign_worker.evidence import verify_evidence_bundle
from codesign_worker.storage import LocalArtifactStore


def _make_client(tmp_path: Path, monkeypatch, *, admin_key: str, eng_key: str, viewer_key: str) -> TestClient:
    db_file = tmp_path / "api_test.db"
    url = f"sqlite:///{db_file.as_posix()}"
    monkeypatch.setenv("CODESIGN_QUEUE_MODE", "eager")
    monkeypatch.setenv("CODESIGN_BOOTSTRAP_ADMIN_KEY", admin_key)
    monkeypatch.setenv("CODESIGN_BOOTSTRAP_ENGINEER_KEY", eng_key)
    monkeypatch.setenv("CODESIGN_BOOTSTRAP_VIEWER_KEY", viewer_key)
    monkeypatch.setenv("DEMO_MAX_RUNS_PER_DAY", "50")
    store = LocalArtifactStore(tmp_path / "artifacts")
    app = create_app(database_url=url, artifact_store=store, seed_demo=True, run_migrations=True)
    return TestClient(app)


def test_demo_mode_ui_and_snapshot_without_pdk(tmp_path: Path, monkeypatch) -> None:
    with _make_client(tmp_path, monkeypatch, admin_key="adm_1", eng_key="eng_1", viewer_key="vw_1") as client:
        h = client.get("/healthz")
        assert h.status_code == 200
        assert h.json()["ok"] is True
        assert h.json()["pdk_required"] is False

        ui = client.get("/")
        assert ui.status_code == 200
        assert "Pareto Frontier Explorer" in ui.text
        assert "Guardrail &amp; Rollback Timeline" in ui.text

        demo = client.get("/api/v1/demo/summary")
        assert demo.status_code == 200
        data = demo.json()
        assert data["mode"] == "demo_read_only_snapshot"
        assert data["counts"]["runs"] >= 9
        assert data["counts"]["guardrail_events"] >= 4


def test_rbac_quotas_and_api_key_lifecycle(tmp_path: Path, monkeypatch) -> None:
    with _make_client(tmp_path, monkeypatch, admin_key="adm_2", eng_key="eng_2", viewer_key="vw_2") as client:
        # Unauthenticated write blocked
        assert client.post("/api/v1/runs", json={}).status_code == 401
        # Viewer cannot enqueue
        assert client.post("/api/v1/runs", json={}, headers={"X-API-Key": "vw_2"}).status_code == 403
        # Engineer cannot create org/api-keys
        assert (
            client.post("/api/v1/orgs", json={"slug": "team2", "name": "Team 2"}, headers={"X-API-Key": "eng_2"}).status_code
            == 403
        )
        # Admin creates org + engineer key
        org_r = client.post(
            "/api/v1/orgs",
            json={"slug": "team2", "name": "Team 2", "max_runs_per_day": 1, "max_concurrent_jobs": 1},
            headers={"X-API-Key": "adm_2"},
        )
        assert org_r.status_code == 201
        org_id = org_r.json()["org_id"]
        key_r = client.post(
            "/api/v1/api-keys",
            json={"org_id": org_id, "name": "ci-eng", "role": "engineer"},
            headers={"X-API-Key": "adm_2"},
        )
        assert key_r.status_code == 201
        eng_key = key_r.json()["api_key"]
        assert eng_key.startswith("csk_")

        # First run succeeds, second hits 429 quota
        r1 = client.post("/api/v1/runs", json={"stage": "signoff", "precision_bits": 4}, headers={"X-API-Key": eng_key})
        assert r1.status_code == 202
        assert r1.json()["status"] == "accepted"

        r2 = client.post("/api/v1/runs", json={"stage": "signoff", "precision_bits": 1}, headers={"X-API-Key": eng_key})
        assert r2.status_code == 429


def test_webhook_hmac_delivery_guardrail_block_and_evidence(tmp_path: Path, monkeypatch) -> None:
    received: list[tuple[str, bytes]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(n)
            received.append((self.headers.get("X-Codesign-Signature", ""), raw))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, _fmt: str, *_args) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    try:
        with _make_client(tmp_path, monkeypatch, admin_key="adm_3", eng_key="eng_3", viewer_key="vw_3") as client:
            hook_r = client.post(
                "/api/v1/webhooks",
                json={
                    "url": f"http://127.0.0.1:{port}/hook",
                    "events": ["run.accepted", "run.blocked"],
                },
                headers={"X-API-Key": "eng_3"},
            )
            assert hook_r.status_code == 201
            secret = hook_r.json()["signing_secret"]

            # Guardrail clock-relax probe must be blocked and fire HMAC-signed webhook
            blk = client.post(
                "/api/v1/runs",
                json={"stage": "signoff", "probe_clock_relax": True},
                headers={"X-API-Key": "eng_3"},
            )
            assert blk.status_code == 202
            run_id = blk.json()["run_id"]
            assert blk.json()["status"] == "blocked"

            # Verify HMAC signature on received webhook
            assert len(received) == 1
            sig_header, body = received[0]
            expected = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
            assert sig_header == expected
            assert json.loads(body.decode("utf-8"))["event"] == "run.blocked"

            # Evidence bundle endpoint returns valid verifiable tar.gz
            ev = client.get(f"/api/v1/runs/{run_id}/evidence")
            assert ev.status_code == 200
            ver = verify_evidence_bundle(ev.content)
            assert ver["valid"] is True
            assert ver["guardrail_summary"]["block_count"] >= 1

            # KLayout preview endpoint returns copyable command
            prev = client.get(f"/api/v1/runs/{run_id}/klayout-preview")
            assert prev.status_code == 200
            assert "klayout -e" in prev.json()["klayout_command"]

            # Deliveries audit table recorded delivery
            dels = client.get("/api/v1/webhooks/deliveries", headers={"X-API-Key": "vw_3"})
            assert dels.status_code == 200
            assert dels.json()[0]["ok"] is True
    finally:
        server.shutdown()
        server.server_close()
