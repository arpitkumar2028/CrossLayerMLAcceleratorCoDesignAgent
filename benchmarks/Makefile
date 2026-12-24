# Cross-Layer ML-Accelerator Co-Design Agent — Benchmark Makefile
# References BASELINE_REPO (~/synapse-v) strictly READ-ONLY; all outputs go under RUN_DIR.

SHELL := /usr/bin/env bash
.DEFAULT_GOAL := help

BASELINE_REPO ?= $(HOME)/synapse-v
PDK_ROOT      ?= $(HOME)/.volare/volare/sky130/versions/0fe599b2afb6708d281543108caf8310912f54af
PDK           ?= sky130A
STD_CELL_LIB  ?= sky130_fd_sc_hd
LIBERTY       ?= $(PDK_ROOT)/$(PDK)/libs.ref/$(STD_CELL_LIB)/lib/$(STD_CELL_LIB)__tt_025C_1v80.lib

# IMPL: 0 = neuron_naive, 1 = neuron_addertree, 2 = neuron_tlg
IMPL          ?= 2
RUN_DIR       ?= runs/impl_$(IMPL)
SIMULATOR     ?= iverilog
YOSYS         ?= yosys

TILE_RTL := \
	$(BASELINE_REPO)/rtl/tile/bnn_tile_wb.v \
	$(BASELINE_REPO)/rtl/tile/bnn_tile_core.v \
	$(BASELINE_REPO)/rtl/tile/bnn_const.v \
	$(BASELINE_REPO)/rtl/neuron/neuron_naive.v \
	$(BASELINE_REPO)/rtl/neuron/neuron_addertree.v \
	$(BASELINE_REPO)/rtl/neuron/neuron_tlg.v

SIM_RTL := $(TILE_RTL) $(BASELINE_REPO)/rtl/tile/bnn_tile_hc.v

.PHONY: help init-db test sim synth sta pnr sweep

help:
	@echo "Targets:"
	@echo "  init-db   Initialize memory/runs.db from memory/schema.sql"
	@echo "  test      Run pytest unit tests"
	@echo "  sim       Stage-1 bit-exactness check on bnn_tile_wb + bnn_tile_hc (IMPL=0|1|2)"
	@echo "  synth     Stage-1 Yosys synthesis stats against sky130_fd_sc_hd (IMPL=0|1|2)"
	@echo "  sta       [Phase-2 Hook] OpenSTA timing & power report"
	@echo "  pnr       [Phase-2 Hook] OpenLane 2 PnR + DRC signoff"
	@echo "  sweep     [Phase-2 Hook] Multi-config Pareto sweep"

init-db:
	python3 -m memory.db init

test:
	pytest

sim:
	@mkdir -p $(RUN_DIR)
	@ln -sfn $(BASELINE_REPO)/data $(RUN_DIR)/data
	$(SIMULATOR) -g2012 -DIMPL_SEL=$(IMPL) -o $(RUN_DIR)/tile.vvp $(BASELINE_REPO)/tb/tb_tile.v $(SIM_RTL)
	cd $(RUN_DIR) && vvp tile.vvp | tee sim_tb.log

synth:
	@mkdir -p $(RUN_DIR)
	$(YOSYS) -p "\
		read_verilog $(TILE_RTL); \
		chparam -set IMPL $(IMPL) bnn_tile_wb; \
		synth -top bnn_tile_wb; \
		dfflibmap -liberty $(LIBERTY); \
		abc -liberty $(LIBERTY); \
		clean; \
		tee -o $(RUN_DIR)/yosys_stat.log stat -liberty $(LIBERTY)" > $(RUN_DIR)/yosys_stdout.log 2>&1
	@cat $(RUN_DIR)/yosys_stat.log

OPENLANE_VENV ?= $(HOME)/synapse-v/venv
OPENLANE      ?= $(OPENLANE_VENV)/bin/openlane
IMPL_NAME      = $(if $(filter 0,$(IMPL)),naive,$(if $(filter 1,$(IMPL)),addertree,tlg))

sta:
	@mkdir -p $(RUN_DIR)
	@echo "[INFO] Use tools/calibrate_proxy.py to ingest existing OpenLane 2 STA/power metrics, or run 'make pnr' with Docker Desktop running."
	@exit 2

pnr:
	@mkdir -p $(RUN_DIR)
	@if ! docker info >/dev/null 2>&1; then \
		echo "[ERROR] Docker Desktop is not running. Start Docker Desktop before running Stage-2 OpenLane 2 PnR."; \
		exit 3; \
	fi
	@python3 -c "import json, pathlib; src = pathlib.Path('$(BASELINE_REPO)/flow/tile_wb_$(IMPL_NAME)/config.json'); cfg = json.loads(src.read_text()); cfg['VERILOG_FILES'] = [str((src.parent / v.removeprefix('dir::')).resolve()) if v.startswith('dir::') else v for v in cfg['VERILOG_FILES']]; pathlib.Path('$(RUN_DIR)/config.json').write_text(json.dumps(cfg, indent=2) + '\n')"
	$(OPENLANE) --dockerized --pdk-root $(PDK_ROOT) --pdk $(PDK) \
		--run-tag stage2_$(IMPL_NAME) \
		$(RUN_DIR)/config.json

sweep:
	@echo "[HOOK] sweep placeholder — Phase 2 Pareto frontier sweep over precision/tile/banking."
	@exit 2
