"""Unit tests for deterministic guardrails."""

from policies.guardrails import check_diff, check_macro_floorplan


def test_clean_rtl_diff_passes():
    diff = """diff --git a/rtl/tile.v b/rtl/tile.v
--- a/rtl/tile.v
+++ b/rtl/tile.v
@@ -1,2 +1,2 @@
-assign y = a & b;
+assign y = ~(a ^ b);
"""
    report = check_diff(diff)
    assert report.passed is True
    assert report.violations == []


def test_blocks_pdk_edit():
    diff = """diff --git a/sky130A/libs.ref/sky130_fd_sc_hd/lib/foo.lib b/sky130A/libs.ref/sky130_fd_sc_hd/lib/foo.lib
--- a/sky130A/libs.ref/sky130_fd_sc_hd/lib/foo.lib
+++ b/sky130A/libs.ref/sky130_fd_sc_hd/lib/foo.lib
@@ -1 +1 @@
-cell(a)
+cell(b)
"""
    report = check_diff(diff)
    assert report.passed is False
    assert any(v.rule_id == "PDK_READ_ONLY" for v in report.violations)


def test_blocks_deleted_assertion():
    diff = """diff --git a/tb/test_tile.py b/tb/test_tile.py
--- a/tb/test_tile.py
+++ b/tb/test_tile.py
@@ -1,2 +1 @@
-    assert dut.out.value == expected
"""
    report = check_diff(diff)
    assert report.passed is False
    assert any(v.rule_id == "ASSERTION_DELETED" for v in report.violations)


def test_blocks_commented_out_assertion():
    diff = """diff --git a/tb/test_tile.py b/tb/test_tile.py
--- a/tb/test_tile.py
+++ b/tb/test_tile.py
@@ -1 +1 @@
-    assert dut.out.value == expected
+    # assert dut.out.value == expected
"""
    report = check_diff(diff)
    assert report.passed is False
    assert any(v.rule_id == "ASSERTION_DELETED" for v in report.violations)


def test_blocks_relaxed_tolerance():
    diff = """diff --git a/tb/test_quant.py b/tb/test_quant.py
--- a/tb/test_quant.py
+++ b/tb/test_quant.py
@@ -1 +1 @@
-atol = 1e-4
+atol = 1e-2
"""
    report = check_diff(diff)
    assert report.passed is False
    assert any(v.rule_id == "TOLERANCE_RELAXED" for v in report.violations)


def test_blocks_sdc_and_clock_relaxation():
    sdc_diff = """diff --git a/constraints/tile.sdc b/constraints/tile.sdc
--- a/constraints/tile.sdc
+++ b/constraints/tile.sdc
@@ -1 +1 @@
-create_clock -period 10.0 clk
+create_clock -period 25.0 clk
"""
    assert any(v.rule_id == "SDC_IMMUTABLE" for v in check_diff(sdc_diff).violations)

    cfg_diff = """diff --git a/benchmarks/baseline/config.json b/benchmarks/baseline/config.json
--- a/benchmarks/baseline/config.json
+++ b/benchmarks/baseline/config.json
@@ -1 +1 @@
-    "clock_period_ns": 20.0,
+    "clock_period_ns": 30.0,
"""
    assert any(v.rule_id == "CLOCK_RELAXED" for v in check_diff(cfg_diff).violations)


def test_blocks_drc_bypass():
    diff = """diff --git a/flow/config.json b/flow/config.json
--- a/flow/config.json
+++ b/flow/config.json
@@ -1 +1 @@
+  "RUN_MAGIC_DRC": false
"""
    report = check_diff(diff)
    assert report.passed is False
    assert any(v.rule_id == "SIGNOFF_BYPASS" for v in report.violations)


def test_macro_floorplan_hotspots():
    ok = check_macro_floorplan(
        die_area_um2=1_000_000,
        total_macro_area_um2=400_000,
        min_channel_um=30.0,
        macro_count=2,
    )
    assert ok.passed is True

    dense = check_macro_floorplan(
        die_area_um2=1_000_000,
        total_macro_area_um2=800_000,
        min_channel_um=30.0,
        macro_count=2,
    )
    assert any(v.rule_id == "MACRO_DENSITY_HOTSPOT" for v in dense.violations)

    narrow = check_macro_floorplan(
        die_area_um2=1_000_000,
        total_macro_area_um2=300_000,
        min_channel_um=8.0,
        macro_count=2,
    )
    assert any(v.rule_id == "MACRO_CHANNEL_TOO_NARROW" for v in narrow.violations)
