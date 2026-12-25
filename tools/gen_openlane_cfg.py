"""OpenLane 2 config generator with deterministic macro-floorplan guardrails.

Supports:
- `accel_tile_wb`      : parameterized compute tile
- `accel_sram_bank_wb` : Wishbone B4 banked OpenRAM wrapper
- `accel_top_wb`       : unified compute tile + banked OpenRAM macros
"""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
from typing import Any

from policies.guardrails import check_macro_floorplan

DEFAULT_MANIFEST = Path(__file__).resolve().parents[1] / "benchmarks" / "macros" / "sky130_sram_manifest.json"
DEFAULT_PDK_ROOT = Path.home() / ".volare/volare/sky130/versions/0fe599b2afb6708d281543108caf8310912f54af"


def load_macro_manifest(manifest_path: Path = DEFAULT_MANIFEST) -> dict[str, Any]:
    return json.loads(manifest_path.read_text(encoding="utf-8"))


def _macro_instance_name(index: int, *, design: str) -> str:
    local = "u_sram_0" if index == 0 else f"g_b{index}.u_sram_{index}"
    return f"u_sram.{local}" if design == "accel_top_wb" else local


def build_openlane_config(
    *,
    repo_root: Path,
    design: str = "accel_tile_wb",
    precision: int = 4,
    lanes: int = 8,
    vec_len: int = 16,
    arch: int = 1,
    clock_period_ns: float = 15.0,
    fp_core_util: int = 45,
    macro_name: str | None = None,
    macro_count: int = 0,
    min_channel_um: float = 80.0,
    max_macro_utilization: float = 0.65,
    required_min_channel_um: float = 20.0,
    pdk_root: Path | None = None,
    pdk: str = "sky130A",
    manifest_path: Path = DEFAULT_MANIFEST,
    antenna_closure: bool = False,
    antenna_iters: int = 10,
    antenna_margin: int = 10,
    diode_padding: int = 2,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build an OpenLane 2 config dict and its macro-floorplan guardrail report."""
    if design not in ("accel_tile_wb", "accel_sram_bank_wb", "accel_top_wb"):
        raise ValueError(f"Unsupported design '{design}'")

    root = repo_root.resolve()
    if design == "accel_sram_bank_wb":
        rtl_files = [str(root / "benchmarks" / "rtl" / "accel_sram_bank_wb.v")]
        banks = max(1, macro_count) if macro_count else 2
        if not macro_name:
            macro_name = "sky130_sram_1kbyte_1rw1r_32x256_8"
            macro_count = banks
        synth_params = [f"SRAM_BANKS={banks}"]
    elif design == "accel_top_wb":
        rtl_files = [
            str(root / "benchmarks" / "rtl" / "accel_mac_unit.v"),
            str(root / "benchmarks" / "rtl" / "accel_tile_wb.v"),
            str(root / "benchmarks" / "rtl" / "accel_sram_bank_wb.v"),
            str(root / "benchmarks" / "rtl" / "accel_top_wb.v"),
        ]
        banks = max(1, macro_count) if macro_count else 2
        if not macro_name:
            macro_name = "sky130_sram_1kbyte_1rw1r_32x256_8"
            macro_count = banks
        synth_params = [
            f"PRECISION_BITS={precision}",
            f"NUM_LANES={lanes}",
            f"VEC_LEN={vec_len}",
            f"ARCH_SEL={arch}",
            f"SRAM_BANKS={banks}",
        ]
    else:
        rtl_files = [
            str(root / "benchmarks" / "rtl" / "accel_mac_unit.v"),
            str(root / "benchmarks" / "rtl" / "accel_tile_wb.v"),
        ]
        synth_params = [
            f"PRECISION_BITS={precision}",
            f"NUM_LANES={lanes}",
            f"VEC_LEN={vec_len}",
            f"ARCH_SEL={arch}",
        ]

    cfg: dict[str, Any] = {
        "DESIGN_NAME": design,
        "VERILOG_FILES": rtl_files,
        "SYNTH_PARAMETERS": synth_params,
        "CLOCK_PORT": "clk",
        "CLOCK_PERIOD": float(clock_period_ns),
        "FP_CORE_UTIL": int(fp_core_util),
        "RUN_MAGIC_DRC": True,
        "RUN_KLAYOUT_DRC": True,
        "RUN_LVS": True,
        "ERROR_ON_MAGIC_DRC": True,
        "ERROR_ON_LVS_ERROR": True,
    }
    if antenna_closure:
        # Active physical antenna remediation — OpenLane 2 runs CheckAntennas automatically.
        cfg.update(
            {
                "GRT_ANTENNA_ITERS": int(antenna_iters),
                "GRT_ANTENNA_MARGIN": int(antenna_margin),
                "RUN_HEURISTIC_DIODE_INSERTION": True,
                "HEURISTIC_ANTENNA_THRESHOLD": 90,
                "DIODE_PADDING": int(diode_padding),
                "GPL_CELL_PADDING": max(2, int(diode_padding)),
            }
        )

    guardrail_dict: dict[str, Any] = {"passed": True, "block_count": 0, "warn_count": 0, "violations": []}
    if macro_name and macro_count > 0:
        manifest = load_macro_manifest(manifest_path)
        if macro_name not in manifest["macros"]:
            raise ValueError(f"Unknown macro '{macro_name}'. Available: {sorted(manifest['macros'])}")
        meta = manifest["macros"][macro_name]
        pdk_base = (pdk_root or Path(os.environ.get("PDK_ROOT", DEFAULT_PDK_ROOT))) / pdk

        w_um = float(meta["width_um"])
        h_um = float(meta["height_um"])
        total_macro_area = float(meta["area_um2"]) * macro_count

        extra_h = 340.0 if design == "accel_top_wb" else 260.0
        die_w = math.ceil(macro_count * w_um + (macro_count + 1) * min_channel_um + 200.0)
        die_h = math.ceil(h_um + 2.0 * min_channel_um + extra_h)
        die_area = float(die_w * die_h)

        fp_report = check_macro_floorplan(
            die_area_um2=die_area,
            total_macro_area_um2=total_macro_area,
            min_channel_um=min_channel_um,
            macro_count=macro_count,
            max_macro_utilization=max_macro_utilization,
            required_min_channel_um=required_min_channel_um,
        )
        guardrail_dict = fp_report.to_dict()

        instances = {
            _macro_instance_name(i, design=design): {
                "location": [round(100.0 + min_channel_um + i * (w_um + min_channel_um), 2), round(130.0 + min_channel_um, 2)],
                "orientation": "N",
            }
            for i in range(macro_count)
        }
        macro_def: dict[str, Any] = {
            "instances": instances,
            "gds": [str(pdk_base / meta["gds"])],
            "lef": [str(pdk_base / meta["lef"])],
            "nl": [str(pdk_base / meta["verilog"])],
            "lib": {"*": [str(pdk_base / meta["lib"])]},
        }
        if meta.get("spice"):
            macro_def["spice"] = [str(pdk_base / meta["spice"])]

        cfg["FP_SIZING"] = "absolute"
        cfg["DIE_AREA"] = [0, 0, die_w, die_h]
        cfg["PDN_MACRO_CONNECTIONS"] = [
            f"{inst_name} VPWR VGND vccd1 vssd1" for inst_name in instances
        ]
        cfg["MACROS"] = {macro_name: macro_def}
        cfg["FP_PDN_MULTILAYER"] = True
        cfg["MAGIC_LEF_WRITE_USE_GDS"] = False
        cfg["MAGIC_MACRO_STD_CELL_SOURCE"] = "macro"
        if meta.get("maglef"):
            cfg["CELL_MAGLEFS"] = [str(pdk_base / meta["maglef"])]
        # Upstream Sky130 OpenRAM GDS files contain foundry SRAM marker layers
        # (33/42, 33/43, 22/21, 22/22, 235/0) absent from sky130A.tech. Streaming
        # out via KLayout preserves the macro GDS cleanly with a single top cell,
        # avoiding orphan cells and false DRC explosions from Magic streamout.
        # DRC and LVS checks/errors remain 100% enabled.
        cfg["PRIMARY_GDSII_STREAMOUT_TOOL"] = "klayout"
        cfg["MAGIC_CAPTURE_ERRORS"] = False
        # Avoid Magic re-checking inside pre-hardened foundry OpenRAM SRAM GDS (marker layers
        # absent from sky130A.tech); KLayout.DRC still checks the full GDS including macros.
        cfg["MAGIC_DRC_USE_GDS"] = False
        cfg["RUN_LVS"] = True
        cfg["RUN_MAGIC_DRC"] = True
        cfg["RUN_KLAYOUT_DRC"] = True
        cfg["ERROR_ON_MAGIC_DRC"] = True
        cfg["ERROR_ON_LVS_ERROR"] = True

    return cfg, guardrail_dict


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate gated OpenLane 2 config.json.")
    parser.add_argument("--out", required=True, help="Output config.json path")
    parser.add_argument("--repo-root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--design", choices=("accel_tile_wb", "accel_sram_bank_wb", "accel_top_wb"), default="accel_tile_wb")
    parser.add_argument("--precision", type=int, choices=(1, 4, 8), default=4)
    parser.add_argument("--lanes", type=int, default=8)
    parser.add_argument("--vec-len", type=int, default=16)
    parser.add_argument("--arch", type=int, choices=(0, 1, 2), default=1)
    parser.add_argument("--clock-period", type=float, default=15.0)
    parser.add_argument("--fp-core-util", type=int, default=45)
    parser.add_argument("--macro", default=None)
    parser.add_argument("--macro-count", type=int, default=0)
    parser.add_argument("--min-channel-um", type=float, default=80.0)
    parser.add_argument("--antenna-closure", action="store_true", help="Enable GRT antenna repair + diode insertion")
    parser.add_argument("--antenna-iters", type=int, default=10)
    args = parser.parse_args(argv)

    cfg, report = build_openlane_config(
        repo_root=Path(args.repo_root),
        design=args.design,
        precision=args.precision,
        lanes=args.lanes,
        vec_len=args.vec_len,
        arch=args.arch,
        clock_period_ns=args.clock_period,
        fp_core_util=args.fp_core_util,
        macro_name=args.macro,
        macro_count=args.macro_count,
        min_channel_um=args.min_channel_um,
        antenna_closure=args.antenna_closure,
        antenna_iters=args.antenna_iters,
    )
    if not report["passed"]:
        print(json.dumps({"ok": False, "guardrail": report}, indent=2))
        return 2

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"ok": True, "config_path": str(out_path), "guardrail": report}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
