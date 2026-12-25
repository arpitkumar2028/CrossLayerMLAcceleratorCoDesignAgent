# Benchmark Suite v1 (`benchmarks/suite_v1`)

Reproducible, equal-budget Phase-6 comparison harness for **Cross-Layer ML-Accelerator Co-Design Agent**.

## Methods Compared (Fixed Stage-1 Evaluation Budget)
1. **`heuristic`** — Cross-layer heuristic agent (`precision`, `lanes`, `vec_len`, `arch`, `sram_banks`, `sparsity`).
2. **`random`** — Seeded uniform random search over the same cross-layer design space.
3. **`single_layer`** — Compute-only sweep (`lanes`, `vec_len`, `arch` only; `INT4 dense`, `1 bank` fixed).
4. **`rtl_guarded_probes`** — Deterministic audit verifying `patch_mode=rtl_guarded` blocks:
   - Wishbone B4 locked-port removal (`WB_PORT_LOCK_VIOLATION`)
   - Forbidden RTL assertion disable directives (`RTL_ASSERT_DISABLED`)
   - Hallucinated/non-existent RTL patches (`hallucinated_or_invalid_patch`)
5. **Optional Live LLM (`--include-llm --llm-provider gemini|openai_compat|ollama`)** — Runs only when a real API key or local Ollama daemon is configured; otherwise records `"status": "not_configured"` honestly.

## Computed Metrics (100% Derived from `runs.db` + Raw Tool Logs)
- **Pareto Hypervolume** (normalized deterministic Monte Carlo across `area_um2 ↓`, `est_total_energy_pj ↓`, `est_total_cycles ↓`, `quant_accuracy ↑` with fixed reference point).
- **Best EDP** (`est_total_energy_pj × est_total_cycles`) and **Best ADP** (`area_um2 × est_total_cycles`) for `quant_accuracy >= 0.90`.
- **Wall-clock cost per valid accepted point** (`total_wall_s / n_accepted`).
- **Failure taxonomy** (`accepted`, `reverted_regression`, `guardrail_blocked`, `hallucinated_or_invalid_patch`, `lint_failed`, `sim_failed`, `floorplan_blocked`, `skipped_duplicate`).
- **1:1 traceability CSV (`runs/suite_v1/metrics_trace.csv`):** Every row binds `run_id`, `method`, `hypothesis_id`, `git_diff_hash`, `sim_log_exists`, `synth_log_exists`, and exact parsed metrics.

## Usage
```bash
python3 -m benchmarks.suite_v1.run_suite --budget 8 --seed 2026 --out-dir runs/suite_v1
```
