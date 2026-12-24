# Standalone Baseline Reference Configuration

`config.json` defines the self-contained starting point for cross-layer sweeps on `benchmarks/rtl/accel_tile_wb.v`:
1. Precision / sparsity (`precision_bits`: `1` BNN, `4` INT4, `8` INT8)
2. Compute geometry & architecture (`num_lanes`, `vec_len`, `arch_sel`: `0=serial`, `1=parallel_tree`, `2=pipelined`)
3. SRAM / OpenRAM macro banking & Wishbone B4 interconnect (`sram_banks`, `data_width_bits`, `sram_macro_name`)
4. Immutable timing & macro-placement guardrails (`clock_period_ns`, `max_macro_utilization`, `min_macro_channel_um`)

## Ground-Truth Policy
All entries in `baseline_metrics` start as `null`. Populate them strictly from parsed EDA logs via `tools/eda_runner.py` and `memory/db.py`.
