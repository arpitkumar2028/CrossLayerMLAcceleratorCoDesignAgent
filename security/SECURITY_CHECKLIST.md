# Security Hardening Checklist (`v1.0.0`)

Every item maps directly to repository code, configuration, or automated tests.

| Control | Implementation | Status |
|---|---|---|
| Read-only PDK mount | `build_ro_pdk_mount()` enforces `:ro`; `/pdk` set `chmod 555` in `Dockerfile.worker.openlane` | Verified |
| No arbitrary `shell=True` | `codesign_worker/security.py` (`validate_command` + `run_hardened` block shell strings & wrappers `sh -c`/`bash -c`/`cmd /c`/`powershell -c`) | Verified |
| Non-root containers | `Dockerfile.api` and `Dockerfile.worker.openlane` run as `uid=10001:gid=10001` (`codesign`) | Verified |
| Dropped Linux capabilities | `cap_drop: ["ALL"]` and `no-new-privileges:true` on `api`, `worker`, and `eda-sandbox` in `compose.yaml` | Verified |
| Custom seccomp profile | `security/seccomp-eda.json` blocks `ptrace`, `mount`, `umount2`, `bpf`, `kexec_load`, `reboot`, `init_module`, `setns`, `unshare`, etc. | Verified |
| Disabled egress during untrusted EDA runs | `eda-sandbox` profile (`network_mode: "none"`, `read_only: true`, tmpfs `/tmp`) + `build_airgapped_docker_flags()` | Verified |
| Secret & netlist redaction | `codesign_worker/redaction.py` scrubs API keys (`gsk_*`, `sk-*`, `AIza*`, `gh*_*`, `csk_*`, `whsec_*`), Bearer tokens, DB URLs, PEM keys, and optional confidential RTL/SPICE `.subckt` blocks; integrated into `evidence.py` | Verified |
| No DB credentials on message broker | `codesign_api/app.py` never serializes `DATABASE_URL` inside Celery/Redis payloads | Verified |
| Hashed API keys & RBAC | `codesign_api/security.py` stores SHA-256 hashes only (`api_keys.key_hash`); enforces `viewer < engineer < admin` | Verified |
| Per-org quotas | `enforce_org_quota()` enforces `max_runs_per_day` & `max_concurrent_jobs` (`HTTP 429`) | Verified |
| Signed webhooks | HMAC-SHA256 `X-Codesign-Signature` in `codesign_api/webhooks.py` + `webhook_deliveries` audit table | Verified |
| Immutable verification policy | `policies/guardrails.py` blocks PDK edits, assertion deletions, clock/SDC relaxation, and DRC/LVS bypasses | Verified |
| JSON-only queue serialization | `codesign_worker/queue_app.py` forbids pickle (`accept_content=["json"]`) | Verified |
| Object-storage path safety | `sanitize_key()` blocks `..`, leading `/`, backslashes, and NUL bytes | Verified |
| Evidence bundle integrity | `verify_evidence_bundle()` checks tar safety, manifest completeness, and per-file SHA-256 | Verified |
| Secret scanning in CI | `.github/workflows/codesign-gate.yml` fails if `gsk_*`, `AIza*`, or private keys appear in tracked files | Verified |

## Deployment Caveats (Honest Disclosure)
- Default passwords in `compose.yaml` (`codesign_dev`, `codesignadmin123`) are **dev-only** placeholders; override via `.env` or secret manager for any shared/production deployment.
- Terminate TLS at a reverse proxy (Caddy/Nginx/Traefik) in front of `codesign-api` for non-localhost deployments.
- `webhooks.signing_secret` is stored server-side to compute HMAC signatures and is omitted from `GET /api/v1/webhooks`. Encrypt DB-at-rest in production.
- Never paste real API keys into chat/issues/PRs; rotate any key if exposed.
