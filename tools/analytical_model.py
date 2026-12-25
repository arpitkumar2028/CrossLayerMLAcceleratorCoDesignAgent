"""Deterministic cross-layer analytical proxy model (Phase 2).

All outputs are prefixed with `est_` and tagged `model_version="analytical_v1"`
so they are never confused with parsed EDA signoff metrics.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from policies.guardrails import check_macro_floorplan

MODEL_VERSION = "analytical_v1"

# Sky130-scale first-order heuristic coefficients (calibrated in Phase 4)
_MAC_BASE_PJ_BY_BITS = {1: 0.08, 4: 0.35, 8: 1.25}
_FF_CLK_PJ_PER_FF = 0.025
_SRAM_PJ_PER_BIT_ACCESS = 0.045
_SRAM_BANK_OVERHEAD_PJ = 0.85
_BUS_PJ_PER_BEAT = 1.40
_DEFAULT_SINGLE_MACRO_AREA_UM2 = 180_000.0  # approx sky130_sram_1kbyte_1rw1r_32x256_8


@dataclass(frozen=True)
class AnalyticalEstimate:
    model_version: str
    metrics: dict[str, Any]
    floorplan_guardrail: dict[str, Any]


def load_fitted_regressions(calibration_json: Path | str | None) -> dict[str, Any] | None:
    """Load OLS physical regressions emitted by `tools.calibrate_proxy` if present."""
    if not calibration_json:
        return None
    path = Path(calibration_json)
    if not path.is_file():
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    regs = raw.get("physical_regressions")
    return regs if isinstance(regs, dict) else None


def estimate_cross_layer(
    *,
    precision_bits: int,
    num_lanes: int,
    vec_len: int,
    arch_sel: int,
    sram_banks: int = 1,
    data_width_bits: int = 32,
    sparsity_mode: str = "dense",
    sparsity_ratio: float = 0.0,
    cell_count: int | None = None,
    ff_count: int | None = None,
    area_um2: float | None = None,
    compute_cycles: int | None = None,
    single_macro_area_um2: float = _DEFAULT_SINGLE_MACRO_AREA_UM2,
    die_utilization_target: float = 0.45,
    min_channel_um: float = 25.0,
    max_macro_utilization: float = 0.65,
    required_min_channel_um: float = 20.0,
    calibration_json: Path | str | None = None,
) -> AnalyticalEstimate:
    """Estimate energy, SRAM banking, Wishbone B4 contention, and congestion."""
    if precision_bits not in _MAC_BASE_PJ_BY_BITS:
        raise ValueError(f"Unsupported precision_bits={precision_bits}; expected 1, 4, or 8.")
    if sram_banks < 1:
        raise ValueError("sram_banks must be >= 1.")
    if not (0.0 <= sparsity_ratio < 1.0):
        raise ValueError("sparsity_ratio must be in [0.0, 1.0).")
    if sparsity_mode not in ("dense", "zero_skip"):
        raise ValueError("sparsity_mode must be 'dense' or 'zero_skip'.")

    # --- Compute ops & sparsity ---
    total_macs = num_lanes * vec_len
    effective_sparsity = sparsity_ratio if sparsity_mode == "zero_skip" else 0.0
    active_macs = max(1, round(total_macs * (1.0 - effective_sparsity)))

    if compute_cycles is None:
        if arch_sel == 0:
            compute_cycles = vec_len
        elif arch_sel == 1:
            compute_cycles = 1
        else:
            compute_cycles = 2

    # --- SRAM banking & Wishbone B4 contention ---
    weight_bits = num_lanes * vec_len * precision_bits
    act_bits = vec_len * precision_bits
    total_mem_bits = weight_bits + act_bits
    bits_per_bank = total_mem_bits / sram_banks

    # Wishbone B4 single 32-bit port delivers data_width_bits per beat
    act_beats = max(1, (act_bits + data_width_bits - 1) // data_width_bits)
    out_beats = max(1, num_lanes)
    # Contention grows with parallel lanes per bank; multi-banking reduces stalls
    lanes_per_bank = num_lanes / sram_banks
    raw_req_per_cycle = (lanes_per_bank * precision_bits) / max(1, data_width_bits)
    bus_stall_cycles = int(round(max(0.0, raw_req_per_cycle - 1.0) * compute_cycles))
    if sram_banks == 1 and arch_sel != 0 and num_lanes >= 8:
        bus_stall_cycles = max(bus_stall_cycles, 1)

    total_bus_beats = act_beats + out_beats
    est_total_cycles = compute_cycles + bus_stall_cycles
    est_contention_ratio = round(bus_stall_cycles / max(1, est_total_cycles), 4)

    # --- Dynamic energy proxy (pJ per inference) ---
    mac_pj = active_macs * _MAC_BASE_PJ_BY_BITS[precision_bits]
    if arch_sel == 2:
        mac_pj *= 1.08  # pipeline register switching overhead
    ff_pj = (ff_count or 0) * _FF_CLK_PJ_PER_FF * est_total_cycles
    sram_pj = (total_mem_bits * _SRAM_PJ_PER_BIT_ACCESS) + (sram_banks * _SRAM_BANK_OVERHEAD_PJ)
    bus_pj = total_bus_beats * _BUS_PJ_PER_BEAT
    total_energy_pj = mac_pj + ff_pj + sram_pj + bus_pj
    # Dimensional analysis: 1 pJ / 1 ns = 1 mW (average dynamic power at 15 ns clock)
    est_avg_power_mw = total_energy_pj / max(1e-6, est_total_cycles * 15.0)
    est_wirelength_um: float | None = None
    regs = load_fitted_regressions(calibration_json)
    regression_fitted = False
    if regs:
        pwr_fit = regs.get("power_mw_from_area_um2")
        if area_um2 is not None and isinstance(pwr_fit, dict) and isinstance(pwr_fit.get("slope"), (int, float)):
            est_avg_power_mw = max(0.0, float(pwr_fit["slope"]) * float(area_um2) + float(pwr_fit.get("intercept", 0.0)))
            regression_fitted = True
        wl_fit = regs.get("wirelength_um_from_inst_count")
        if cell_count is not None and isinstance(wl_fit, dict) and isinstance(wl_fit.get("slope"), (int, float)):
            est_wirelength_um = max(0.0, float(wl_fit["slope"]) * float(cell_count) + float(wl_fit.get("intercept", 0.0)))
            regression_fitted = True

    # --- Area & routing congestion proxy ---
    logic_area = float(area_um2) if area_um2 is not None else float(total_macs * 40.0 * precision_bits)
    total_macro_area = float(sram_banks * single_macro_area_um2) if sram_banks > 1 else float(single_macro_area_um2)
    est_std_cell_die_area = logic_area / max(0.15, die_utilization_target)
    est_die_area_with_macros = est_std_cell_die_area + total_macro_area * 1.15
    est_macro_util = total_macro_area / est_die_area_with_macros

    # Congestion index in [0, 1] reflecting cell density, banking fanout, and macro crowding
    cell_term = min(1.0, (cell_count or total_macs * 20) / 80_000.0)
    macro_term = min(1.0, est_macro_util / max(0.1, max_macro_utilization))
    arch_term = 0.08 if arch_sel == 0 else (0.18 if arch_sel == 1 else 0.24)
    est_congestion_index = round(min(1.0, 0.45 * cell_term + 0.35 * macro_term + arch_term), 4)

    fp_report = check_macro_floorplan(
        die_area_um2=est_die_area_with_macros,
        total_macro_area_um2=total_macro_area,
        min_channel_um=min_channel_um,
        macro_count=sram_banks,
        max_macro_utilization=max_macro_utilization,
        required_min_channel_um=required_min_channel_um,
    )

    metrics = {
        "model_version": MODEL_VERSION,
        "est_total_macs": total_macs,
        "est_active_macs": active_macs,
        "est_weight_bits": weight_bits,
        "est_bits_per_bank": round(bits_per_bank, 2),
        "est_sram_banks": sram_banks,
        "est_bus_beats": total_bus_beats,
        "est_bus_stall_cycles": bus_stall_cycles,
        "est_total_cycles": est_total_cycles,
        "est_contention_ratio": est_contention_ratio,
        "est_mac_energy_pj": round(mac_pj, 4),
        "est_ff_energy_pj": round(ff_pj, 4),
        "est_sram_energy_pj": round(sram_pj, 4),
        "est_bus_energy_pj": round(bus_pj, 4),
        "est_total_energy_pj": round(total_energy_pj, 4),
        "est_avg_power_mw": round(est_avg_power_mw, 4),
        "est_wirelength_um": round(est_wirelength_um, 2) if est_wirelength_um is not None else None,
        "regression_fitted": regression_fitted,
        "est_macro_area_um2": round(total_macro_area, 2),
        "est_die_area_um2": round(est_die_area_with_macros, 2),
        "est_macro_util": round(est_macro_util, 4),
        "est_congestion_index": est_congestion_index,
        "floorplan_ok": fp_report.passed,
    }
    return AnalyticalEstimate(
        model_version=MODEL_VERSION,
        metrics=metrics,
        floorplan_guardrail=fp_report.to_dict(),
    )
