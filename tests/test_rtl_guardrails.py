"""Unit tests for Phase-B RTL-guarded patch checks (SVA, port lock, TB protection)."""

from policies.guardrails import check_rtl_patch


def test_blocks_sva_property_deletion():
    diff = """diff --git a/benchmarks/rtl/accel_tile_wb.v b/benchmarks/rtl/accel_tile_wb.v
--- a/benchmarks/rtl/accel_tile_wb.v
+++ b/benchmarks/rtl/accel_tile_wb.v
@@ -10,1 +10,0 @@
-  assert property (@(posedge clk) wb_ack_o |-> !rst);
"""
    rep = check_rtl_patch(diff, run_verilator=False)
    assert rep.passed is False
    assert any(v.rule_id == "SVA_PROPERTY_DELETED" for v in rep.violations)


def test_blocks_wishbone_port_rename():
    diff = """diff --git a/benchmarks/rtl/accel_tile_wb.v b/benchmarks/rtl/accel_tile_wb.v
--- a/benchmarks/rtl/accel_tile_wb.v
+++ b/benchmarks/rtl/accel_tile_wb.v
@@ -38,1 +38,1 @@
-  output reg        wb_ack_o
+  output reg        wb_ack_renamed
"""
    rep = check_rtl_patch(diff, run_verilator=False)
    assert rep.passed is False
    assert any(v.rule_id == "WB_PORT_LOCK_VIOLATION" for v in rep.violations)


def test_blocks_assert_disable_and_tb_edit():
    diff = """diff --git a/benchmarks/rtl/accel_tile_wb.v b/benchmarks/rtl/accel_tile_wb.v
--- a/benchmarks/rtl/accel_tile_wb.v
+++ b/benchmarks/rtl/accel_tile_wb.v
@@ -1,1 +1,1 @@
+  // $assertoff
diff --git a/benchmarks/tb/tb_accel_tile.v b/benchmarks/tb/tb_accel_tile.v
--- a/benchmarks/tb/tb_accel_tile.v
+++ b/benchmarks/tb/tb_accel_tile.v
@@ -1,1 +1,1 @@
+  // edit tb
"""
    rep = check_rtl_patch(diff, run_verilator=False)
    rules = {v.rule_id for v in rep.violations}
    assert "RTL_ASSERT_DISABLED" in rules
    assert "TB_READ_ONLY" in rules
