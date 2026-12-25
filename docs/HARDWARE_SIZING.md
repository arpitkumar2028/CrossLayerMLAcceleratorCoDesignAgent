# Hardware Sizing Table (`v1.0.0`)

Measured against SkyWater 130nm (`sky130_fd_sc_hd` + `sky130_sram_1kbyte_1rw1r_32x256_8`) on Ubuntu 22.04 WSL2 (4 vCPUs, 7.8 GiB RAM).

| Deployment Tier | Target Use Case | CPU | RAM | Disk | Concurrent OpenLane 2 PnR | Compose Stack Overhead |
|---|---|---:|---:|---:|---:|---:|
| **Demo / Reviewer (No PDK)** | Read-only UI, API, RBAC, webhooks, `codesign gate` | 2 vCPU | 2–4 GiB | 5 GiB | 0 (demo/smoke) | ~1.5 GiB (`postgres` + `redis` + `s3` + `api` + `worker`) |
| **Developer Laptop / WSL2** | Stage-1 funnel + sequential Stage-2 signoff (`accel_tile_wb`) | 4 vCPU | 8 GiB | 25–40 GiB | **1 (sequential only)** | ~2.3 GiB (`mem_limit` caps in `compose.yaml`) |
| **Team / Pilot Server** | Multi-engineer queue + macro-backed `accel_top_wb` signoff | 8–16 vCPU | 32 GiB | 100 GiB SSD | 2–3 concurrent | ~3 GiB control plane + ~6–10 GiB / PnR job |
| **Air-Gapped On-Prem Cluster** | Isolated `eda-sandbox` workers + internal S3/Postgres | 32+ vCPU | 64–128 GiB | 500 GiB NVMe | 4–8 concurrent | Dedicated control-plane node |

## Observed Wall-Clock Reference Timings (4 vCPU, 7.8 GiB WSL2)
- Stage-1 proxy sweep (`16` heuristic iterations): **`95.5 s`** (`~6.0 s/candidate` incl. sim + synth + quant + analytical).
- Stage-2 `accel_tile_wb` full OpenLane 2.3.10 signoff (DRC + LVS clean): **`2.5–5.3 min`** per design (`5,189` to `22,436` insts).
- Stage-2 `accel_sram_bank_wb` (2× OpenRAM 1 KB macros): **`~7 min`** through Post-PnR STA (`10,324` insts, `1.145 mm²` die).
- **Important:** Do **not** run multiple full OpenLane 2 PnR jobs simultaneously inside an 8 GiB WSL2 VM — run them sequentially to avoid OOM kills.
