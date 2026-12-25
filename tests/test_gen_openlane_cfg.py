"""Unit tests for Phase-3 OpenLane 2 config generator and macro guardrails."""

from pathlib import Path

from tools.gen_openlane_cfg import build_openlane_config


def test_openlane_config_keeps_signoff_checks_enabled():
    cfg, report = build_openlane_config(repo_root=Path("."), precision=1, lanes=8, vec_len=16, arch=1)
    assert report["passed"] is True
    assert cfg["DESIGN_NAME"] == "accel_tile_wb"
    assert cfg["RUN_MAGIC_DRC"] is True
    assert cfg["RUN_KLAYOUT_DRC"] is True
    assert cfg["RUN_LVS"] is True


def test_openlane_config_macro_channel_guardrail():
    cfg_ok, rep_ok = build_openlane_config(
        repo_root=Path("."),
        design="accel_sram_bank_wb",
        macro_name="sky130_sram_1kbyte_1rw1r_32x256_8",
        macro_count=2,
        min_channel_um=30.0,
    )
    assert rep_ok["passed"] is True
    assert cfg_ok["DESIGN_NAME"] == "accel_sram_bank_wb"
    assert "MACROS" in cfg_ok
    assert "PDN_MACRO_CONNECTIONS" in cfg_ok
    assert len(cfg_ok["MACROS"]["sky130_sram_1kbyte_1rw1r_32x256_8"]["instances"]) == 2
    assert len(cfg_ok["PDN_MACRO_CONNECTIONS"]) == 2
    assert "spice" in cfg_ok["MACROS"]["sky130_sram_1kbyte_1rw1r_32x256_8"]
    assert cfg_ok["PRIMARY_GDSII_STREAMOUT_TOOL"] == "klayout"
    assert cfg_ok["MAGIC_LEF_WRITE_USE_GDS"] is False
    assert "CELL_MAGLEFS" in cfg_ok

    cfg_top, rep_top = build_openlane_config(
        repo_root=Path("."),
        design="accel_top_wb",
        precision=1,
        lanes=4,
        vec_len=8,
        arch=1,
        macro_name="sky130_sram_1kbyte_1rw1r_32x256_8",
        macro_count=2,
        min_channel_um=80.0,
    )
    assert rep_top["passed"] is True
    assert cfg_top["DESIGN_NAME"] == "accel_top_wb"
    assert "u_sram.u_sram_0" in cfg_top["MACROS"]["sky130_sram_1kbyte_1rw1r_32x256_8"]["instances"]

    _, rep_bad = build_openlane_config(
        repo_root=Path("."),
        design="accel_sram_bank_wb",
        macro_name="sky130_sram_1kbyte_1rw1r_32x256_8",
        macro_count=2,
        min_channel_um=5.0,
    )
    assert rep_bad["passed"] is False
    assert any(v["rule_id"] == "MACRO_CHANNEL_TOO_NARROW" for v in rep_bad["violations"])
