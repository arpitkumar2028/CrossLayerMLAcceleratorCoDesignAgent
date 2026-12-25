"""Unit tests for Phase-2 deterministic quantization accuracy proxy."""

from benchmarks.quant_proxy import evaluate_quantization


def test_quant_proxy_deterministic_and_precision_ordered():
    r_bnn = evaluate_quantization(precision_bits=1)
    r_int4 = evaluate_quantization(precision_bits=4)
    r_int8 = evaluate_quantization(precision_bits=8)
    r_int8_repeat = evaluate_quantization(precision_bits=8)

    assert r_int8 == r_int8_repeat
    assert r_int8["quant_benchmark"] == "uci_digits_10class_v1"
    assert r_int8["test_samples"] == 450
    assert 0.0 <= r_bnn["quant_accuracy"] <= 1.0
    assert r_int8["quant_accuracy"] >= r_bnn["quant_accuracy"]
    assert r_int4["measured_sparsity"] >= 0.0


def test_quant_proxy_zero_skip_increases_sparsity():
    dense = evaluate_quantization(precision_bits=4, sparsity_mode="dense", sparsity_ratio=0.5)
    sparse = evaluate_quantization(precision_bits=4, sparsity_mode="zero_skip", sparsity_ratio=0.5)
    assert dense["measured_sparsity"] < sparse["measured_sparsity"]
    assert sparse["measured_sparsity"] >= 0.45
