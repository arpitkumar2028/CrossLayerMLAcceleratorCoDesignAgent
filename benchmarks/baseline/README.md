# Baseline Reference Configuration

`config.json` defines the starting point for cross-layer sweeps across:
1. Quantization / sparsity (`weight_bits`, `activation_bits`, `accumulator_bits`, `sparsity_mode`)
2. Compute tile geometry & dataflow (`num_neurons`, `array_rows`, `array_cols`, `dataflow`, `neuron_impl`)
3. SRAM / OpenRAM macro banking & Wishbone B4 interconnect (`sram_banks`, `data_width_bits`, `sram_macro_name`)
4. Immutable timing & macro-placement guardrails (`clock_period_ns`, `max_macro_utilization`, `min_macro_channel_um`)

## Ground-Truth Policy
All entries in `baseline_metrics` start as `null`. Populate them strictly from parsed EDA logs via `tools/eda_runner.py` and `memory/db.py`.

## Prior Reference Flow
Compatible with a PicoRV32 + 16-neuron BNN tile + Wishbone B4 + `sky130_sram_macros` flow (e.g., `~/synapse-v` kept as a read-only external reference).
