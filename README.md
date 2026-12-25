# Cross-Layer ML-Accelerator Co-Design Agent (`v1.0.0`)

Standalone closed-loop agentic EDA platform jointly optimizing ML accelerators across:
**Quantization / Sparsity ↔ Parameterized RTL ↔ OpenRAM Macro Banking / Wishbone B4 ↔ SkyWater 130nm Physical Design**.

- **100% standalone & open source** (no external repo dependencies).
- **Read-only PDK guarantee** (`:ro` mount; never weakens DRC/LVS/assertions/SDC).
- **Auditable evidence bundles** (`evidence_pack.tar.gz` with SHA-256 digests and automatic secret redaction).
- **Deployable control plane & UI** (`codesign-api` + `compose.yaml` + zero-PDK demo mode).

## Quickstart (Zero PDK Required)
See [docs/DEMO_2MIN.md](docs/DEMO_2MIN.md) for the full 2-minute walkthrough:

```bash
export CODESIGN_BOOTSTRAP_ADMIN_KEY="csk_admin_$(openssl rand -hex 8)"
export CODESIGN_BOOTSTRAP_ENGINEER_KEY="csk_eng_$(openssl rand -hex 8)"
export CODESIGN_BOOTSTRAP_VIEWER_KEY="csk_view_$(openssl rand -hex 8)"

docker compose -f compose.yaml up -d --build --wait
# Open http://localhost:8000/
```

## Key CLI Commands
- `codesign gate --baseline <base.json> --candidate <pr.json> [--waivers <waivers.json>]` — CI/CD PR regression gate (`0` pass, `2` unwaived DRC/LVS, `3` WNS/area regression, `5` missing metric).
- `codesign-worker smoke` — bounded deterministic proxy + signoff + security smoke job.
- `codesign-worker check-diff --diff-file <patch>` — deterministic guardrail check (`CLOCK_RELAXED`, PDK edits, assertion deletion).
- `codesign-worker migrate --database-url <url>` — Alembic schema migrations (SQLite & PostgreSQL).
- `codesign-worker verify-evidence <evidence_pack.tar.gz>` — cryptographic tarball verification.

## Air-Gapped EDA Sandbox
```bash
docker compose -f compose.yaml --profile eda-isolated run --rm eda-sandbox smoke
```
Runs non-root (`uid=10001`), `network_mode: "none"`, `read_only: true`, `cap_drop: ["ALL"]`, `no-new-privileges:true`, and custom seccomp (`security/seccomp-eda.json`).

## Architecture & Packages
- `codesign_worker/` — hardened subprocess runner, guardrails, parsers, PR gate, redaction, S3/local storage, evidence bundler, Celery tasks.
- `codesign_api/` — FastAPI control plane (SHA-256 API keys, RBAC, org quotas, HMAC webhooks, KLayout preview links, self-contained Pareto & timeline Web UI).
- `memory/` — SQLAlchemy 2.0 ORM & Alembic migrations (`0001_initial_schema`, `0002_control_plane_auth`) for SQLite (WAL) & PostgreSQL 16.
- `agents/`, `policies/`, `tools/`, `benchmarks/` — autonomous RTL-guarded loop, analytical proxy, UCI Digits quantization proxy, standalone Sky130 RTL & OpenLane 2 flow, `suite_v1` baselines.
- `.github/workflows/codesign-gate.yml` & `.gitlab-ci.yml` — ready-to-use CI PR gate templates.

## Documentation
- [docs/DEMO_2MIN.md](docs/DEMO_2MIN.md) — 2-minute benchmark demo
- [docs/HARDWARE_SIZING.md](docs/HARDWARE_SIZING.md) — measured WSL2/server/cluster sizing table
- [docs/FAILURE_MODES.md](docs/FAILURE_MODES.md) — honest failure-mode & limitation disclosure
- [security/SECURITY_CHECKLIST.md](security/SECURITY_CHECKLIST.md) — verified hardening checklist
- [CHANGELOG.md](CHANGELOG.md) — release history through `v1.0.0`
