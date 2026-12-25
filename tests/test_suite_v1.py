"""Unit tests for Phase-6 hypervolume and baseline planner providers."""

from agents.llm_client import LLMClient
from benchmarks.suite_v1.run_suite import compute_hypervolume_4d


def test_hypervolume_monotonic_with_pareto_improvements():
    hv_empty = compute_hypervolume_4d([])
    hv_base = compute_hypervolume_4d([(160_000.0, 400.0, 4.0, 0.90)])
    hv_better = compute_hypervolume_4d(
        [
            (160_000.0, 400.0, 4.0, 0.90),
            (50_000.0, 70.0, 1.0, 0.96),
        ]
    )
    assert hv_empty == 0.0
    assert 0.0 < hv_base < hv_better <= 1.0


def test_random_and_single_layer_planners_emit_distinct_valid_deltas():
    rand_client = LLMClient(provider="random", seed=99)
    p1 = rand_client.plan_next({"best_parent_run_id": 1}, step_index=1, tried_keys=set())
    assert p1 is not None
    assert p1.config_delta["precision_bits"] in (1, 4, 8)

    single_client = LLMClient(provider="single_layer")
    s1 = single_client.plan_next({"best_parent_run_id": 1}, step_index=1, tried_keys=set())
    assert s1 is not None
    assert s1.config_delta["precision_bits"] == 4
    assert s1.config_delta["sram_banks"] == 1
