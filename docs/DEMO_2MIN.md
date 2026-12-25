# 2-Minute Benchmark Demo (`v1.0.0`)

Zero PDK mount required. Runs end-to-end on any machine with Docker Compose.

## 0:00 – 0:30 | Boot the Control Plane & Worker Stack
```bash
export CODESIGN_BOOTSTRAP_ADMIN_KEY="csk_demo_admin_$(openssl rand -hex 6)"
export CODESIGN_BOOTSTRAP_ENGINEER_KEY="csk_demo_eng_$(openssl rand -hex 6)"
export CODESIGN_BOOTSTRAP_VIEWER_KEY="csk_demo_view_$(openssl rand -hex 6)"

docker compose -f compose.yaml up -d --build --wait
curl -s http://localhost:8000/healthz
```
Expected: `{"ok": true, "db_ok": true, "artifact_backend": "s3", "demo_mode": true, "pdk_required": false}`.

## 0:30 – 1:00 | Explore Pre-Seeded Demo Mode UI
Open **http://localhost:8000/**:
- Inspect the **Pareto Frontier Explorer** (`Area` vs `Total Power`, `WNS`, `Energy`, `Accuracy`).
- Review the **Guardrail & Rollback Timeline** (`CLOCK_RELAXED`, `MACRO_DENSITY_HOTSPOT`, `ANTENNA_WARNING`).
- Click any run row to view KLayout launch command and downloadable `evidence_pack.tar.gz`.

## 1:00 – 1:30 | Queue Two Live Jobs (Accepted + Guardrail Blocked)
1. Paste your `CODESIGN_BOOTSTRAP_ENGINEER_KEY` into the top-right **X-API-Key** box and click **Connect Key**.
2. Click **Enqueue Job** with `Clean config` → worker runs over Redis → Postgres → RustFS S3 → status flips to **`accepted`** with downloadable `.gds`, `.def`, `.spef`, `.rpt`, and verified `evidence_pack.tar.gz`.
3. Switch **Guardrail Probe** to `Clock-relax probe (expect block)` and click **Enqueue Job** → blocked pre-EDA by `CLOCK_RELAXED`, logged immediately on the timeline.

## 1:30 – 2:00 | Verify CI PR Gate (`codesign gate`)
```bash
# Passing PR (exit 0)
codesign gate --baseline benchmarks/ci_samples/baseline.json --candidate benchmarks/ci_samples/pr_pass.json

# WNS regression PR (exit 3: PPA_REGRESSION)
codesign gate --baseline benchmarks/ci_samples/baseline.json --candidate benchmarks/ci_samples/pr_fail_wns.json

# Unwaived DRC delta PR (exit 2: GUARDRAIL_BLOCK)
codesign gate --baseline benchmarks/ci_samples/baseline.json --candidate benchmarks/ci_samples/pr_fail_drc.json

# Validly waived DRC delta PR (exit 0)
codesign gate --baseline benchmarks/ci_samples/baseline.json --candidate benchmarks/ci_samples/pr_fail_drc.json --waivers benchmarks/ci_samples/waivers.json
```

## Cleanup
```bash
docker compose -f compose.yaml down -v
```
