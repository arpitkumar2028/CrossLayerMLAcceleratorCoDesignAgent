# Changelog

All notable changes to the standalone **Cross-Layer ML-Accelerator Co-Design Agent** are documented here.

## [1.0.0] - 2026-12-25
### Added (Phase F — CI/CD PR Gate, Security Hardening & Release)
- `codesign gate` CLI & `codesign_worker/gate.py` blocking PRs on WNS regressions (`exit 3`), unwaived DRC/LVS deltas (`exit 2`), optional area regressions, and missing metrics (`exit 5`), with expiring waiver support and JSON/Markdown report output.
- `.github/workflows/codesign-gate.yml` and `.gitlab-ci.yml` templates + reproducible fixtures in `benchmarks/ci_samples/`.
- Non-root container execution (`uid=10001:10001`) in `Dockerfile.api` and `Dockerfile.worker.openlane`.
- `security/seccomp-eda.json`, `cap_drop: ["ALL"]`, `no-new-privileges:true`, air-gapped `eda-sandbox` profile (`network_mode: "none"`, `read_only: true`), and `build_airgapped_docker_flags()`.
- `codesign_worker/redaction.py` secret & netlist redaction integrated into `evidence_pack.tar.gz` creation.
- Release docs: `security/SECURITY_CHECKLIST.md`, `docs/HARDWARE_SIZING.md`, `docs/FAILURE_MODES.md`, `docs/DEMO_2MIN.md`.

### Added (Phase E — Control Plane API, Auth & Deployable UI)
- FastAPI `codesign-api` (`codesign_api/`) with SHA-256-hashed API keys, RBAC (`viewer < engineer < admin`), per-org quotas (`HTTP 429`), HMAC-SHA256 webhooks with delivery audit logs, artifact/evidence/KLayout-preview endpoints.
- Self-contained Web UI (`codesign_api/static/index.html`) with SVG Pareto Frontier Explorer, Guardrail & Rollback Timeline, KLayout preview drawer, live enqueue panel, and PDK-free demo mode pre-seeded from verified Sky130 snapshots.
- Alembic migration `0002_control_plane_auth.py` and one-command `compose.yaml`.

### Added (Phase D — Persistent Storage, Queue & Evidence Bundles)
- SQLAlchemy 2.0 ORM (`memory/models.py`, `memory/engine.py`) and Alembic migration `0001_initial_schema.py` supporting both SQLite (WAL) and PostgreSQL 16.
- `LocalArtifactStore` and `S3ArtifactStore` (`codesign_worker/storage.py`) verified against live RustFS S3.
- Redis + Celery queue (`codesign_worker/queue_app.py`, `codesign_worker/tasks.py`) with JSON-only serialization.
- Deterministic `evidence_pack.tar.gz` exporter and cryptographic verifier (`codesign_worker/evidence.py`).

### Added (Phases 1–5, A, B, C)
- Standalone parameterized RTL (`accel_mac_unit.v`, `accel_tile_wb.v`, `accel_sram_bank_wb.v`, `accel_top_wb.v`), Wishbone B4 testbenches, Verilator `-Wall` clean lint.
- Hardened `codesign-worker` package with typed `ExitCode` (`0..5`) and `Dockerfile.worker.openlane` pinned to OpenLane `2.3.10` / Yosys `0.46` / OpenROAD / Magic `8.3.489` / KLayout `0.29.4` / Verilator `5.018` / Cocotb `2.1.0`.
- UCI Handwritten Digits 10-class quantization proxy (`benchmarks/quant_proxy.py`), calibrated proxy funnel (`ρ: 0.50 → 1.00`, `MAPE: 44.06% → 8.29%`), autonomous RTL-guarded loop, and `benchmarks/suite_v1/` baselines.
- Groq `openai_compat` live verification (`openai/gpt-oss-120b`, custom `User-Agent` header fix).
