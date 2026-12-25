#!/usr/bin/env bash
set -euo pipefail

# v1.1 Expanded Stage-2 Signoff Ground Truth Batch (target: n >= 12).
# Covers p1/p4/p8, serial vs parallel_tree vs pipelined, antenna-diode closure,
# and 1-bank/2-bank OpenRAM accel_top_wb runs. Run sequentially inside WSL2.
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

if [ -f .env ]; then
  set -a
  source .env
  set +a
fi

PY="$REPO_ROOT/.venv/bin/python"
OL="${OPENLANE_BIN:-$REPO_ROOT/.venv/bin/openlane}"

if ! docker info >/dev/null 2>&1; then
  echo "[ERROR] Docker Desktop is not running."
  exit 3
fi

run_tile() {
  local p="$1" l="$2" v="$3" a="$4" ant="$5" tag="$6"
  local out_dir="$REPO_ROOT/runs/signoff/$tag"
  if [ -f "$out_dir/runs/$tag/final/metrics.json" ]; then
    echo "[SKIP] $tag already completed"
    return 0
  fi
  mkdir -p "$out_dir"
  local extra=""
  if [ "$ant" = "1" ]; then
    extra="--antenna-closure"
  fi
  "$PY" -m tools.gen_openlane_cfg \
    --repo-root "$REPO_ROOT" --design accel_tile_wb \
    --precision "$p" --lanes "$l" --vec-len "$v" --arch "$a" \
    --clock-period 15 $extra --out "$out_dir/config.json"
  "$OL" --docker-no-tty -m "$REPO_ROOT:$REPO_ROOT" --dockerized \
    --manual-pdk --pdk-root "$PDK_ROOT" --pdk "$PDK" \
    --design-dir "$out_dir" --run-tag "$tag" \
    "$out_dir/config.json"
}

# Expands existing n=3 (run_id=7,8,9) -> n=12 across precision/arch/antenna matrix
run_tile 1 4 16 1 0 p1_l4_v16_a1_parallel_tree
run_tile 1 8 16 0 0 p1_l8_v16_a0_serial
run_tile 1 8 16 2 1 p1_l8_v16_a2_pipelined_ant
run_tile 4 4 16 0 0 p4_l4_v16_a0_serial
run_tile 4 4 16 1 1 p4_l4_v16_a1_parallel_ant
run_tile 4 4 16 2 1 p4_l4_v16_a2_pipelined_ant
run_tile 8 4  8 0 0 p8_l4_v8_a0_serial
run_tile 8 4  8 1 1 p8_l4_v8_a1_parallel_ant
run_tile 8 4  8 2 1 p8_l4_v8_a2_pipelined_ant

# 1-bank & 2-bank OpenRAM macro-backed accel_top_wb runs
for BANKS in 1 2; do
  TAG="top_p1_l4_v8_a1_b${BANKS}"
  DIR="$REPO_ROOT/runs/signoff_macro/$TAG"
  mkdir -p "$DIR"
  "$PY" -m tools.gen_openlane_cfg \
    --repo-root "$REPO_ROOT" --design accel_top_wb \
    --precision 1 --lanes 4 --vec-len 8 --arch 1 \
    --macro sky130_sram_1kbyte_1rw1r_32x256_8 --macro-count "$BANKS" \
    --min-channel-um 80 --clock-period 15 --antenna-closure \
    --out "$DIR/config.json"
  "$OL" --docker-no-tty -m "$REPO_ROOT:$REPO_ROOT" --dockerized \
    --manual-pdk --pdk-root "$PDK_ROOT" --pdk "$PDK" \
    --design-dir "$DIR" --run-tag "$TAG" \
    "$DIR/config.json"
done

# Recalibrate proxy with bootstrap 95% CIs at n >= 12
"$PY" -m tools.calibrate_proxy \
  --runs-root "$REPO_ROOT/runs/signoff" \
  --compare-modern \
  --plot "$REPO_ROOT/runs/calibration_v11.png" \
  --out-json "$REPO_ROOT/runs/calibration_v11.json"
