# Failure-Mode & Limitation Disclosure (`v1.0.0`)

Honest disclosure of known engineering boundaries and observed failure modes so reviewers and external teams know exactly what `v1.0.0` proves and what remains open.

| Area | Observed Behavior / Limit | Mitigation / Status |
|---|---|---|
| **OpenRAM `Magic.WriteLEF` / `Magic.StreamOut` marker layers** | `sky130_sram_1kbyte_1rw1r_32x256_8.gds` contains foundry marker layers (`33/42`, `33/43`, `22/21`, `22/22`, `235/0`) missing from `sky130A.tech`, producing 13 orphan top cells in Magic streamout vs **1 clean top cell** in KLayout streamout. | `tools/gen_openlane_cfg.py` sets `PRIMARY_GDSII_STREAMOUT_TOOL="klayout"`, `MAGIC_LEF_WRITE_USE_GDS=false`, `CELL_MAGLEFS`, and `spice` view while keeping DRC/LVS checks `true`. **Pending:** full 78-stage re-run of `accel_top_wb` (`benchmarks/run_phase_a_signoff.sh`). |
| **Legacy Yosys 0.9 rank inversion** | Ubuntu 22.04 apt `yosys 0.9` inverted area rankings vs signoff (`ρ = 0.50`, `MAPE = 44.06%`). | Use `synth_modern` (OpenLane 2 `yosys 0.46`): eliminates inversion (`ρ = 1.00`, raw `MAPE = 8.29%`, OLS `7.28%`, gate band `±9.1%`). |
| **Small Stage-2 calibration sample (`n = 3`)** | `ρ = 1.00` on `n = 3` (`run_id=7, 8, 9`) has wide bootstrap CIs (`[-1, 1]` on legacy). | `benchmarks/run_phase_a_signoff.sh` stages 5 more signoff runs to raise `signoff_n` from `3` → `8`. |
| **Timing violations on `p4` tile at `15.0 ns`** | `p4_l8_v16_a0_serial` (`WNS = -1.503 ns`) and `p4_l8_v16_a1_parallel_tree` (`WNS = -2.153 ns`) passed DRC/LVS = 0 but failed setup timing. | Correctly rejected (never relaxed clock). Candidate RTL pipelining / narrower lane counts address timing. |
| **Antenna warnings** | `p1_parallel_tree` had `4` pin/net antenna violations; `p4_parallel_tree` had `18` pin / `17` net violations. | Kept strictly visible in logs & demo UI (`ANTENNA_WARNING`); never suppressed. |
| **Smoke mode vs full PnR** | `codesign-worker smoke`, `verify_phase_d.py`, and UI `Enqueue Job` smoke mode validate queue/DB/S3/guardrails/evidence integrity deterministically without running 78-stage OpenLane PnR. | Clearly tagged (`mode="smoke"`). Full PnR uses `mode="command"` with `openlane` and a read-only PDK mount. |
| **Live LLM credentials** | Groq API key connectivity was verified (`openai/gpt-oss-120b`, `HTTP 200`), and `suite_v1` ran offline baselines (`heuristic`, `random`, `single_layer`). | Live-LLM `suite_v1` comparison requires user-supplied `LLM_API_KEY` (gitignored `.env`) or local Ollama. |
| **Docker Hub `minio/minio` removal** | `minio/minio:latest` returned pull access denied on Docker Hub. | `compose.yaml` uses Apache-2.0 `rustfs/rustfs:latest` (drop-in S3v4 compatible); `S3ArtifactStore` also supports AWS S3, Cloudflare R2, and Backblaze B2. |
| **API key hygiene** | `codesign-worker` / `codesign-api` redact common secret formats from evidence bundles and never commit `.env`. | Rotate any credential shared in chat/logs before production use. |
