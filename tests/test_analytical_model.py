"""Unit tests for Phase-2 cross-layer analytical estimator."""

from tools.analytical_model import MODEL_VERSION, estimate_cross_layer


def test_analytical_energy_scales_with_precision_and_sparsity():
    bnn = estimate_cross_layer(precision_bits=1, num_lanes=8, vec_len=16, arch_sel=1)
    int4 = estimate_cross_layer(precision_bits=4, num_lanes=8, vec_len=16, arch_sel=1)
    int8 = estimate_cross_layer(precision_bits=8, num_lanes=8, vec_len=16, arch_sel=1)
    int8_sparse = estimate_cross_layer(
        precision_bits=8,
        num_lanes=8,
        vec_len=16,
        arch_sel=1,
        sparsity_mode="zero_skip",
        sparsity_ratio=0.5,
    )

    assert bnn.model_version == MODEL_VERSION
    assert bnn.metrics["est_mac_energy_pj"] < int4.metrics["est_mac_energy_pj"] < int8.metrics["est_mac_energy_pj"]
    assert int8_sparse.metrics["est_active_macs"] < int8.metrics["est_active_macs"]
    assert int8_sparse.metrics["est_mac_energy_pj"] < int8.metrics["est_mac_energy_pj"]


def test_banking_reduces_contention_and_flags_macro_hotspot():
    b1 = estimate_cross_layer(precision_bits=8, num_lanes=16, vec_len=16, arch_sel=1, sram_banks=1)
    b4 = estimate_cross_layer(precision_bits=8, num_lanes=16, vec_len=16, arch_sel=1, sram_banks=4)
    assert b4.metrics["est_bus_stall_cycles"] < b1.metrics["est_bus_stall_cycles"]

    bad_fp = estimate_cross_layer(
        precision_bits=4,
        num_lanes=8,
        vec_len=16,
        arch_sel=1,
        sram_banks=4,
        area_um2=20_000.0,
        min_channel_um=8.0,
    )
    assert bad_fp.metrics["floorplan_ok"] is False
    assert bad_fp.floorplan_guardrail["passed"] is False
