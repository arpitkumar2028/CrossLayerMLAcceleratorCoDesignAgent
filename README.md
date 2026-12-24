# Cross-Layer ML-Accelerator Co-Design Agent

Closed-loop agentic EDA framework optimizing ML accelerators jointly across:
- **Numerical precision / sparsity** (`1-bit BNN`, `INT4`, `INT8`)
- **Compute tile geometry & dataflow** (e.g., `16`-neuron / `16x16` arrays)
- **On-chip SRAM / OpenRAM macro banking & Wishbone B4 / AXI-Lite interconnect contention**
- **Physical design on SkyWater 130nm (`sky130_fd_sc_hd`)** via OpenLane 2 / OpenROAD

Instead of one-shot RTL generation, every candidate edit passes deterministic guardrails and a **two-stage verification funnel**:
1. **Stage 1 — Fast Proxy Funnel:** Cocotb bit-exactness check + Yosys synthesis stats + analytical SRAM/interconnect estimate.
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
│   ├── Makefile             # Hooks: sim, synth, sta, pnr, sweep
│   └── baseline/            # Reference config & baseline provenance notes
├── memory/
│   ├── schema.sql           # Canonical SQLite DDL for runs.db
│   └── db.py                # Init, insert, query, and Pareto helpers
├── policies/
│   └── guardrails.py        # Deterministic diff, PDK, assertion, SDC, and macro checks
├── tools/
│   ├── eda_runner.py        # Typed CLI wrappers (sim, synth, sta, pnr) -> compact JSON
│   ├── parsers.py           # Strict EDA log parsers (Yosys, Cocotb, STA, power, DRC)
│   └── git_tx.py            # Branch isolation, diff hashing, and auto-revert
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

# Check EDA runner CLI
python3 -m tools.eda_runner --help
```

## Prior Baseline Integration
Designed to wrap parameterized accelerator tiles behind a fixed **Wishbone B4** slave interface with decoupled **OpenRAM (`sky130_sram_macros`)** macro ports, reusing the PicoRV32 + 16-neuron BNN tile style flow (e.g., `~/synapse-v` as a read-only reference).

## Phase-1 Status
- [x] Repository contract scaffolded
- [x] SQLite schema & query helpers (`memory/schema.sql`, `memory/db.py`)
- [x] Deterministic guardrails incl. SDC/clock immutability (`policies/guardrails.py`)
- [x] Git transaction / rollback helper (`tools/git_tx.py`)
- [x] Strict log parsers & typed CLI wrapper (`tools/parsers.py`, `tools/eda_runner.py`)
- [x] Planner / Patcher / Critic role prompts (`agents/prompts/`)
- [x] Unit tests for guardrails, parsers, DB, and git rollback
- [ ] Baseline RTL/testbench hookup & first real Stage-1 run (Day 6)
- [ ] Calibrated Stage-2 OpenLane 2 signoff loop (Phase 2)
