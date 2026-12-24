# Cross-Layer ML-Accelerator Co-Design Agent — Standalone Benchmark Makefile
# Self-contained RTL, golden model, and testbench (zero external project dependencies).

SHELL := /usr/bin/env bash
.DEFAULT_GOAL := help

PDK_ROOT      ?= $(HOME)/.volare/volare/sky130/versions/0fe599b2afb6708d281543108caf8310912f54af
PDK           ?= sky130A
STD_CELL_LIB  ?= sky130_fd_sc_hd
LIBERTY       ?= $(PDK_ROOT)/$(PDK)/libs.ref/$(STD_CELL_LIB)/lib/$(STD_CELL_LIB)__tt_025C_1v80.lib

# Cross-layer design knobs
# ARCH: 0 = serial (1 MAC/lane), 1 = parallel_tree (1-cycle), 2 = pipelined (2-cycle)
PRECISION     ?= 4
LANES         ?= 8
VEC_LEN       ?= 16
ARCH          ?= 1
NUM_TESTS     ?= 8
CLOCK_PERIOD  ?= 15

RUN_DIR       ?= runs/p$(PRECISION)_l$(LANES)_v$(VEC_LEN)_a$(ARCH)
PYTHON        ?= python3
SIMULATOR     ?= iverilog
YOSYS         ?= yosys
OPENLANE      ?= openlane

TILE_RTL := \
	rtl/accel_mac_unit.v \
	rtl/accel_tile_wb.v

TB_FILE := tb/tb_accel_tile.v

.PHONY: help init-db test vectors sim synth sta pnr sweep

help:
	@echo "Standalone Targets (PRECISION=1|4|8, LANES=4|8|16, VEC_LEN=8|16|32, ARCH=0|1|2):"
	@echo "  init-db   Initialize memory/runs.db from memory/schema.sql"
	@echo "  test      Run pytest unit tests"
	@echo "  vectors   Generate golden hex vectors with gen_vectors.py"
	@echo "  sim       Stage-1 bit-exactness check + latency cycles on accel_tile_wb"
	@echo "  synth     Stage-1 Yosys synthesis stats against sky130_fd_sc_hd"
	@echo "  pnr       Stage-2 OpenLane 2 signoff run (requires Docker + openlane)"
	@echo "  sta       [Phase-2 Hook] Standalone OpenSTA timing & power report"
	@echo "  sweep     [Phase-2 Hook] Multi-config Pareto frontier sweep"

init-db:
	$(PYTHON) -m memory.db init

test:
	pytest

vectors:
	@mkdir -p $(RUN_DIR)
	$(PYTHON) gen_vectors.py --out-dir $(RUN_DIR) --precision $(PRECISION) --lanes $(LANES) --vec-len $(VEC_LEN) --num-tests $(NUM_TESTS)

sim: vectors
	$(SIMULATOR) -g2012 \
		-DPRECISION_BITS=$(PRECISION) \
		-DNUM_LANES=$(LANES) \
		-DVEC_LEN=$(VEC_LEN) \
		-DARCH_SEL=$(ARCH) \
		-DNUM_TESTS=$(NUM_TESTS) \
		-o $(RUN_DIR)/accel_tile.vvp \
		$(TB_FILE) $(TILE_RTL)
	cd $(RUN_DIR) && vvp accel_tile.vvp | tee sim_tb.log

synth:
	@mkdir -p $(RUN_DIR)
	$(YOSYS) -p "\
		read_verilog $(TILE_RTL); \
		chparam -set PRECISION_BITS $(PRECISION) -set NUM_LANES $(LANES) -set VEC_LEN $(VEC_LEN) -set ARCH_SEL $(ARCH) accel_tile_wb; \
		synth -top accel_tile_wb; \
		dfflibmap -liberty $(LIBERTY); \
		abc -liberty $(LIBERTY); \
		clean; \
		tee -o $(RUN_DIR)/yosys_stat.log stat -liberty $(LIBERTY)" > $(RUN_DIR)/yosys_stdout.log 2>&1
	@cat $(RUN_DIR)/yosys_stat.log

pnr:
	@mkdir -p $(RUN_DIR)
	@if ! docker info >/dev/null 2>&1; then \
		echo "[ERROR] Docker Desktop is not running. Start Docker Desktop before running Stage-2 OpenLane 2 PnR."; \
		exit 3; \
	fi
	$(PYTHON) -c "import json, pathlib; out = pathlib.Path('$(RUN_DIR)').resolve(); cfg = {'DESIGN_NAME': 'accel_tile_wb', 'VERILOG_FILES': [str(pathlib.Path('rtl/accel_mac_unit.v').resolve()), str(pathlib.Path('rtl/accel_tile_wb.v').resolve())], 'SYNTH_PARAMETERS': ['PRECISION_BITS=$(PRECISION)', 'NUM_LANES=$(LANES)', 'VEC_LEN=$(VEC_LEN)', 'ARCH_SEL=$(ARCH)'], 'CLOCK_PORT': 'clk', 'CLOCK_PERIOD': float('$(CLOCK_PERIOD)'), 'FP_CORE_UTIL': 45}; (out / 'config.json').write_text(json.dumps(cfg, indent=2) + '\n')"
	$(OPENLANE) --dockerized --pdk-root $(PDK_ROOT) --pdk $(PDK) \
		--run-tag p$(PRECISION)_l$(LANES)_v$(VEC_LEN)_a$(ARCH) \
		$(RUN_DIR)/config.json

sta:
	@mkdir -p $(RUN_DIR)
	@echo "[HOOK] Standalone OpenSTA target — wire after first Stage-2 OpenLane 2 netlist is generated."
	@exit 2

sweep:
	@echo "[HOOK] Phase-2 sweep across (PRECISION, LANES, VEC_LEN, ARCH, sram_banks)."
	@exit 2
