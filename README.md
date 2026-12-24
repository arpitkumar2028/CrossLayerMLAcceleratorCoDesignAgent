# Cross-Layer ML-Accelerator Co-Design Agent

Standalone closed-loop agentic EDA framework optimizing ML accelerators jointly across:
- **Numerical precision / sparsity** (`1-bit BNN`, `INT4`, `INT8`)
- **Compute tile geometry & dataflow** (`NUM_LANES`, `VEC_LEN`, `serial` / `parallel_tree` / `pipelined`)
- **On-chip SRAM / OpenRAM macro banking & Wishbone B4 / AXI-Lite interconnect contention**
- **Physical design on SkyWater 130nm (`sky130_fd_sc_hd`)** via OpenLane 2 / OpenROAD

Instead of one-shot RTL generation, every candidate edit passes deterministic guardrails and a **two-stage verification funnel**:
1. **Stage 1 — Fast Proxy Funnel:** Python golden-model vector generation + simulator bit-exactness check (with cycle latency) + Yosys synthesis stats.
2. **Stage 2 — Signoff Funnel (Pareto-improving candidates only):** OpenLane 2 / OpenROAD PnR + STA + power/DRC reports.

## Hard Safety Guarantees
- **PDK is read-only:** `policies/guardrails.py` blocks any edit touching PDK/macro reference paths.
- **No weakened verification or constraints:** Blocks deleted/commented assertions, relaxed testbench tolerances, skipped DRC/LVS flags, and modified SDC/clock constraints.
- **Atomic rollback:** `tools/git_tx.py` runs candidates on isolated git branches, records SHA-256 diff hashes and wall-clock runtimes, and reverts regressions automatically.
- **Zero hallucinated metrics:** `tools/parsers.py` parses real EDA tool logs strictly. Missing/malformed fields raise `ParseError` and store `NULL` in SQLite — never guessed zeros.

## Repository Layout
```text
├── agents/prompts/          # Role-scoped JSON contracts (planner, patcher, critic)
├── benchmarks/
│   ├── Makefile             # Self-contained sim, synth, sta, pnr targets
│   ├── gen_vectors.py       # Deterministic Python golden model (1-bit, INT4, INT8)
│   ├── rtl/                 # Standalone parameterized accel_tile_wb + accel_mac_unit
│   ├── tb/                  # Standalone Wishbone B4 testbench (tb_accel_tile.v)
│   └── baseline/            # Reference configuration & notes
├── memory/
│   ├── schema.sql           # Canonical SQLite DDL for runs.db
│   └── db.py                # Init, insert, query, and Pareto helpers
├── policies/
│   └── guardrails.py        # Deterministic diff, PDK, assertion, SDC, and macro checks
├── tools/
│   ├── eda_runner.py        # Typed CLI wrappers (sim, synth, sta, pnr) -> compact JSON
│   ├── parsers.py           # Strict EDA log parsers (Yosys, Cocotb, Icarus, OpenLane 2)
│   ├── git_tx.py            # Branch isolation, diff hashing, and auto-revert
│   ├── run_stage1.py        # Stage-1 sim+synth runner & DB logger
│   ├── dry_run_loop.py      # 3-case closed-loop proof (blocked / accepted / reverted)
│   └── calibrate_proxy.py   # OpenLane 2 signoff ingestion & proxy Spearman correlation
└── tests/                   # Unit tests & sanitized log fixtures
```

## Quick Start (Ubuntu 22.04 WSL2)
```bash
source ~/CrossLayerMLAcceleratorCoDesignAgent/.venv/bin/activate
cp .env.example .env

# Initialize SQLite run database
python3 -m memory.db init

# Run unit tests
pytest

# Run Stage-1 standalone baseline (INT4, 8 lanes, vec=16, parallel_tree)
python3 -m tools.run_stage1 --precision 4 --lanes 8 --vec-len 16 --arch 1

# Run 3-case closed-loop safety dry run (blocked / accepted / reverted)
python3 -m tools.dry_run_loop
```
