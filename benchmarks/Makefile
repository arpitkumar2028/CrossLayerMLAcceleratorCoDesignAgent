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

.PHONY: help init-db test vectors sim sim_sram sim_top synth synth_modern sta pnr pnr_sram pnr_top sweep

help:
	@echo "Standalone Targets (PRECISION=1|4|8, LANES=4|8|16, VEC_LEN=8|16|32, ARCH=0|1|2):"
	@echo "  init-db   Initialize memory/runs.db from memory/schema.sql"
	@echo "  test      Run pytest unit tests"
	@echo "  vectors   Generate golden hex vectors with gen_vectors.py"
	@echo "  sim       Stage-1 bit-exactness check + latency cycles on accel_tile_wb"
	@echo "  sim_sram     Stage-1 Wishbone B4 + OpenRAM 2-bank macro simulation"
	@echo "  sim_top      Stage-1 unified accel_top_wb (compute + 2x OpenRAM) simulation"
	@echo "  synth        Stage-1 native Yosys synthesis stats against sky130_fd_sc_hd"
	@echo "  synth_modern Stage-1 modern Yosys synthesis via OpenLane 2 (--to Checker.YosysSynthChecks)"
	@echo "  pnr       Stage-2 OpenLane 2 signoff run on accel_tile_wb (requires Docker)"
	@echo "  pnr_sram  Stage-2 OpenLane 2 signoff run on accel_sram_bank_wb (requires Docker)"
	@echo "  sta       Stage-2 OpenLane 2 OpenSTA post-PnR check (requires Docker)"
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

SRAM_MODEL ?= $(PDK_ROOT)/$(PDK)/libs.ref/sky130_sram_macros/verilog/sky130_sram_1kbyte_1rw1r_32x256_8.v
sim_sram:
	@mkdir -p $(RUN_DIR)
	$(SIMULATOR) -g2012 -o $(RUN_DIR)/sram_bank.vvp \
		tb/tb_sram_bank.v rtl/accel_sram_bank_wb.v $(SRAM_MODEL)
	cd $(RUN_DIR) && vvp sram_bank.vvp | tee sim_sram.log

sim_top:
	@mkdir -p $(RUN_DIR)
	$(SIMULATOR) -g2012 -o $(RUN_DIR)/accel_top.vvp \
		tb/tb_accel_top.v $(TILE_RTL) rtl/accel_sram_bank_wb.v rtl/accel_top_wb.v $(SRAM_MODEL)
	cd $(RUN_DIR) && vvp accel_top.vvp | tee sim_top.log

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

synth_modern:
	@mkdir -p $(RUN_DIR)
	PYTHONPATH=.. $(PYTHON) -m tools.gen_openlane_cfg \
		--repo-root .. \
		--design accel_tile_wb \
		--out $(RUN_DIR)/config_synth.json \
		--precision $(PRECISION) \
		--lanes $(LANES) \
		--vec-len $(VEC_LEN) \
		--arch $(ARCH) \
		--clock-period $(CLOCK_PERIOD)
	@if ! docker info >/dev/null 2>&1; then \
		echo "[ERROR] Docker Desktop is not running. Start Docker Desktop for modern Yosys synthesis."; \
		exit 3; \
	fi
	$(OPENLANE) --docker-no-tty -m $(CURDIR)/..:$(CURDIR)/.. --dockerized --manual-pdk --pdk-root $(PDK_ROOT) --pdk $(PDK) \
		--to Checker.YosysSynthChecks \
		--design-dir $(RUN_DIR) --run-tag synth_p$(PRECISION)_l$(LANES)_v$(VEC_LEN)_a$(ARCH) \
		$(RUN_DIR)/config_synth.json
	@cp -f $(RUN_DIR)/runs/synth_p$(PRECISION)_l$(LANES)_v$(VEC_LEN)_a$(ARCH)/06-yosys-synthesis/reports/stat.rpt $(RUN_DIR)/yosys_stat.log
	@cat $(RUN_DIR)/yosys_stat.log

MACRO         ?=
MACRO_COUNT   ?= 0
MIN_CHANNEL   ?= 30

pnr:
	@mkdir -p $(RUN_DIR)
	PYTHONPATH=.. $(PYTHON) -m tools.gen_openlane_cfg \
		--repo-root .. \
		--out $(RUN_DIR)/config.json \
		--precision $(PRECISION) \
		--lanes $(LANES) \
		--vec-len $(VEC_LEN) \
		--arch $(ARCH) \
		--clock-period $(CLOCK_PERIOD) \
		$(if $(MACRO),--macro $(MACRO) --macro-count $(MACRO_COUNT) --min-channel-um $(MIN_CHANNEL),)
	@if ! docker info >/dev/null 2>&1; then \
		echo "[ERROR] Docker Desktop is not running. Config staged at $(RUN_DIR)/config.json; start Docker Desktop to launch PnR."; \
		exit 3; \
	fi
	$(OPENLANE) --docker-no-tty -m $(CURDIR)/..:$(CURDIR)/.. --dockerized --manual-pdk --pdk-root $(PDK_ROOT) --pdk $(PDK) \
		--design-dir $(RUN_DIR) --run-tag p$(PRECISION)_l$(LANES)_v$(VEC_LEN)_a$(ARCH) \
		$(RUN_DIR)/config.json

pnr_sram:
	@mkdir -p $(RUN_DIR)
	PYTHONPATH=.. $(PYTHON) -m tools.gen_openlane_cfg \
		--repo-root .. \
		--design accel_sram_bank_wb \
		--out $(RUN_DIR)/config_sram.json \
		--clock-period $(CLOCK_PERIOD) \
		--macro $(if $(MACRO),$(MACRO),sky130_sram_1kbyte_1rw1r_32x256_8) \
		--macro-count $(if $(filter-out 0,$(MACRO_COUNT)),$(MACRO_COUNT),2) \
		--min-channel-um $(MIN_CHANNEL)
	@if ! docker info >/dev/null 2>&1; then \
		echo "[ERROR] Docker Desktop is not running. Config staged at $(RUN_DIR)/config_sram.json; start Docker Desktop to launch PnR."; \
		exit 3; \
	fi
	$(OPENLANE) --docker-no-tty -m $(CURDIR)/..:$(CURDIR)/.. --dockerized --manual-pdk --pdk-root $(PDK_ROOT) --pdk $(PDK) \
		--design-dir $(RUN_DIR) --run-tag sram_b$(if $(filter-out 0,$(MACRO_COUNT)),$(MACRO_COUNT),2) \
		$(RUN_DIR)/config_sram.json

pnr_top:
	@mkdir -p $(RUN_DIR)
	PYTHONPATH=.. $(PYTHON) -m tools.gen_openlane_cfg \
		--repo-root .. \
		--design accel_top_wb \
		--precision $(PRECISION) --lanes $(LANES) --vec-len $(VEC_LEN) --arch $(ARCH) \
		--out $(RUN_DIR)/config_top.json \
		--clock-period $(CLOCK_PERIOD) \
		--macro $(if $(MACRO),$(MACRO),sky130_sram_1kbyte_1rw1r_32x256_8) \
		--macro-count $(if $(filter-out 0,$(MACRO_COUNT)),$(MACRO_COUNT),2) \
		--min-channel-um $(MIN_CHANNEL)
	@if ! docker info >/dev/null 2>&1; then \
		echo "[ERROR] Docker Desktop is not running. Config staged at $(RUN_DIR)/config_top.json."; \
		exit 3; \
	fi
	$(OPENLANE) --docker-no-tty -m $(CURDIR)/..:$(CURDIR)/.. --dockerized --manual-pdk --pdk-root $(PDK_ROOT) --pdk $(PDK) \
		--design-dir $(RUN_DIR) --run-tag top_p$(PRECISION)_l$(LANES)_v$(VEC_LEN)_a$(ARCH) \
		$(RUN_DIR)/config_top.json

sta:
	@mkdir -p $(RUN_DIR)
	@if ! docker info >/dev/null 2>&1; then \
		echo "[ERROR] Docker Desktop is not running. Start Docker Desktop before running Stage-2 OpenSTA."; \
		exit 3; \
	fi
	$(OPENLANE) --dockerized --pdk-root $(PDK_ROOT) --pdk $(PDK) \
		--to OpenROAD.STAPostPNR --run-tag p$(PRECISION)_l$(LANES)_v$(VEC_LEN)_a$(ARCH) \
		$(RUN_DIR)/config.json

sweep:
	@echo "[HOOK] Phase-2 sweep across (PRECISION, LANES, VEC_LEN, ARCH, sram_banks)."
	@exit 2
