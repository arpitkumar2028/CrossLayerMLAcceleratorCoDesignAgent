# Cross-Layer ML-Accelerator Co-Design Agent — Benchmark Makefile Hooks
# Phase-1 placeholders wired to environment variables from .env.
# Do NOT mutate PDK files or relax testbench/SDC constraints.

SHELL := /usr/bin/env bash
.DEFAULT_GOAL := help

CONFIG       ?= benchmarks/baseline/config.json
RUN_DIR      ?= runs/baseline
SIMULATOR    ?= iverilog
PDK_ROOT     ?= $(HOME)/.volare/volare/sky130/versions/0fe599b2afb6708d281543108caf8310912f54af
PDK          ?= sky130A
STD_CELL_LIB ?= sky130_fd_sc_hd

.PHONY: help init-db test sim synth sta pnr sweep

help:
	@echo "Targets:"
	@echo "  init-db   Initialize memory/runs.db from memory/schema.sql"
	@echo "  test      Run pytest unit tests for guardrails, parsers, DB, git_tx"
	@echo "  sim       [Hook] Stage-1 Cocotb/simulator bit-exactness check"
	@echo "  synth     [Hook] Stage-1 Yosys synthesis stats"
	@echo "  sta       [Hook] Stage-2 OpenSTA / OpenROAD timing & power report"
	@echo "  pnr       [Hook] Stage-2 OpenLane 2 PnR + DRC signoff"
	@echo "  sweep     [Hook] Multi-config proxy sweep (Phase 2)"

init-db:
	python3 -m memory.db init

test:
	pytest

sim:
	@mkdir -p $(RUN_DIR)
	@echo "[HOOK] sim not wired to baseline RTL yet. CONFIG=$(CONFIG) SIMULATOR=$(SIMULATOR) RUN_DIR=$(RUN_DIR)"
	@echo "Wire your Cocotb Makefile or iverilog/verilator command here in Day 6."
	@exit 2

synth:
	@mkdir -p $(RUN_DIR)
	@echo "[HOOK] synth not wired to baseline RTL yet. CONFIG=$(CONFIG) PDK=$(PDK) LIB=$(STD_CELL_LIB) RUN_DIR=$(RUN_DIR)"
	@echo "Wire Yosys synthesis script here (OSS CAD Suite or OpenLane 2 container) in Day 6."
	@exit 2

sta:
	@mkdir -p $(RUN_DIR)
	@echo "[HOOK] sta not wired to signoff netlist/SDC yet. CONFIG=$(CONFIG) RUN_DIR=$(RUN_DIR)"
	@exit 2

pnr:
	@mkdir -p $(RUN_DIR)
	@echo "[HOOK] pnr intentionally disabled in Phase 1. Wire OpenLane 2 config.json here in Phase 2."
	@exit 2

sweep:
	@echo "[HOOK] sweep placeholder — Phase 2 Pareto frontier sweep over precision/tile/banking."
	@exit 2
