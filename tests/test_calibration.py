"""Unit tests for OpenLane 2 metrics.json parsing and proxy calibration."""

import json

import pytest

from tools.calibrate_proxy import compute_correlation
from tools.parsers import ParseError, parse_openlane_metrics_json


def test_parse_openlane_metrics_json_valid():
    sample = {
        "design__instance__count": 16046,
        "design__instance__area": 100429,
        "design__die__area": 180099,
        "design__core__area": 166284,
        "timing__setup__ws": 2.6165,
        "timing__setup__tns": 0,
        "power__total": 0.007412,
        "magic__drc_error__count": 0,
        "klayout__drc_error__count": 0,
        "design__lvs_error__count": 0,
        "route__wirelength": 244031,
    }
    parsed = parse_openlane_metrics_json(json.dumps(sample))
    assert parsed["cell_count"] == 16046
    assert parsed["area_um2"] == 100429.0
    assert parsed["wns_ns"] == pytest.approx(2.6165)
    assert parsed["total_power_mw"] == pytest.approx(7.412)
    assert parsed["drc_count"] == 0
    assert parsed["lvs_error_count"] == 0


def test_parse_openlane_metrics_json_missing_key_raises():
    with pytest.raises(ParseError):
        parse_openlane_metrics_json(json.dumps({"design__instance__count": 100}))


def test_compute_correlation_detects_rank_inversion():
    pairs = [
        {"proxy_area_um2": 93293.23, "signoff_area_um2": 100429.0, "proxy_cell_count": 8658, "signoff_cell_count": 16046},
        {"proxy_area_um2": 94115.26, "signoff_area_um2": 100266.0, "proxy_cell_count": 8840, "signoff_cell_count": 15943},
        {"proxy_area_um2": 98324.30, "signoff_area_um2": 107755.0, "proxy_cell_count": 9606, "signoff_cell_count": 17284},
    ]
    stats = compute_correlation(pairs)
    assert stats["sample_count"] == 3
    assert stats["area_spearman_rho"] == pytest.approx(0.5)
    assert stats["area_mape_pct"] is not None
    assert stats["low_n_warning"] is True
    assert isinstance(stats["area_mape_ci95"], list) and len(stats["area_mape_ci95"]) == 2
