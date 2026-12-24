#!/usr/bin/env bash
set -euo pipefail

# Standalone Phase-3 batch signoff runner for OpenLane 2 (requires Docker Desktop).
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

if [ -f .env ]; then
  set -a
  source .env
  set +a
fi

VENV_PY="$REPO_ROOT/.venv/bin/python"
OPENLANE_BIN="${OPENLANE_BIN:-$REPO_ROOT/.venv/bin/openlane}"

if ! docker info >/dev/null 2>&1; then
  echo "[ERROR] Docker Desktop is not running. Start Docker Desktop, then re-run:"
  echo "  bash benchmarks/run_signoff_batch.sh"
  exit 3
fi

run_one_tile() {
  local p="$1" l="$2" v="$3" a="$4" tag="$5"
  local out_dir="$REPO_ROOT/runs/signoff/$tag"
  mkdir -p "$out_dir"
  "$VENV_PY" -m tools.gen_openlane_cfg \
    --repo-root "$REPO_ROOT" \
    --design accel_tile_wb \
    --precision "$p" --lanes "$l" --vec-len "$v" --arch "$a" \
    --clock-period 15 \
    --out "$out_dir/config.json"
  "$OPENLANE_BIN" --docker-no-tty -m "$REPO_ROOT:$REPO_ROOT" --dockerized \
    --manual-pdk --pdk-root "$PDK_ROOT" --pdk "$PDK" \
    --design-dir "$out_dir" --run-tag "$tag" \
    "$out_dir/config.json"
}

run_one_tile 4 8 16 0 p4_l8_v16_a0_serial
run_one_tile 1 8 16 1 p1_l8_v16_a1_parallel_tree
run_one_tile 4 8 16 1 p4_l8_v16_a1_parallel_tree

# 2-bank OpenRAM macro wrapper signoff
SRAM_DIR="$REPO_ROOT/runs/signoff/sram_b2_32x256"
mkdir -p "$SRAM_DIR"
"$VENV_PY" -m tools.gen_openlane_cfg \
  --repo-root "$REPO_ROOT" \
  --design accel_sram_bank_wb \
  --macro sky130_sram_1kbyte_1rw1r_32x256_8 \
  --macro-count 2 \
  --min-channel-um 80 \
  --clock-period 15 \
  --out "$SRAM_DIR/config.json"
"$OPENLANE_BIN" --docker-no-tty -m "$REPO_ROOT:$REPO_ROOT" --dockerized \
  --manual-pdk --pdk-root "$PDK_ROOT" --pdk "$PDK" \
  --design-dir "$SRAM_DIR" --run-tag sram_b2_32x256 \
  "$SRAM_DIR/config.json"

# Phase-4 automatic ingestion & proxy calibration
"$VENV_PY" -m tools.calibrate_proxy \
  --runs-root "$REPO_ROOT/runs/signoff" \
  --plot "$REPO_ROOT/runs/calibration_pareto.png"
