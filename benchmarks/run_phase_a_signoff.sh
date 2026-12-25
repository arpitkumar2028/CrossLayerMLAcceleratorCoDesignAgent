#!/usr/bin/env bash
set -euo pipefail

# Phase-A Gate-0 Signoff Batch (requires Docker Desktop running).
# Expands accel_tile_wb signoff from n=3 -> n=8 plus unified macro-backed accel_top_wb.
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
  echo "[ERROR] Docker Desktop is not running. Start Docker Desktop, then re-run:"
  echo "  bash benchmarks/run_phase_a_signoff.sh"
  exit 3
fi

run_tile() {
  local p="$1" l="$2" v="$3" a="$4" tag="$5"
  local out_dir="$REPO_ROOT/runs/signoff/$tag"
  if [ -f "$out_dir/runs/$tag/final/metrics.json" ]; then
    echo "[SKIP] $tag already has completed final/metrics.json"
    return 0
  fi
  mkdir -p "$out_dir"
  "$PY" -m tools.gen_openlane_cfg \
    --repo-root "$REPO_ROOT" --design accel_tile_wb \
    --precision "$p" --lanes "$l" --vec-len "$v" --arch "$a" \
    --clock-period 15 --out "$out_dir/config.json"
  "$OL" --docker-no-tty -m "$REPO_ROOT:$REPO_ROOT" --dockerized \
    --manual-pdk --pdk-root "$PDK_ROOT" --pdk "$PDK" \
    --design-dir "$out_dir" --run-tag "$tag" \
    "$out_dir/config.json"
}

# Fast small/medium variants bringing total accel_tile_wb signoff n=3 -> n=8
run_tile 1 4 16 1 p1_l4_v16_a1_parallel_tree
run_tile 1 8 16 0 p1_l8_v16_a0_serial
run_tile 1 8 16 2 p1_l8_v16_a2_pipelined
run_tile 4 4 16 0 p4_l4_v16_a0_serial
run_tile 4 4 16 1 p4_l4_v16_a1_parallel_tree

# Unified macro-backed compute + 2x OpenRAM top-level
TOP_TAG="top_p1_l4_v8_a1_b2"
TOP_DIR="$REPO_ROOT/runs/signoff_macro/$TOP_TAG"
mkdir -p "$TOP_DIR"
"$PY" -m tools.gen_openlane_cfg \
  --repo-root "$REPO_ROOT" --design accel_top_wb \
  --precision 1 --lanes 4 --vec-len 8 --arch 1 \
  --macro sky130_sram_1kbyte_1rw1r_32x256_8 --macro-count 2 \
  --min-channel-um 80 --clock-period 15 \
  --out "$TOP_DIR/config.json"
"$OL" --docker-no-tty -m "$REPO_ROOT:$REPO_ROOT" --dockerized \
  --manual-pdk --pdk-root "$PDK_ROOT" --pdk "$PDK" \
  --design-dir "$TOP_DIR" --run-tag "$TOP_TAG" \
  "$TOP_DIR/config.json"

# Re-fit OLS regressions & bootstrap 95% CIs at n=8
"$PY" -m tools.calibrate_proxy \
  --runs-root "$REPO_ROOT/runs/signoff" \
  --compare-modern \
  --plot "$REPO_ROOT/runs/calibration_comparison_phaseA.png" \
  --out-json "$REPO_ROOT/runs/calibration_phaseA.json"
