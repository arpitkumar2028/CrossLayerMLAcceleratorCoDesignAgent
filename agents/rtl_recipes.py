"""Targeted timing & antenna-closure recipes for `rtl_guarded` optimization.

Instead of only flagging negative WNS or antenna violations, these recipes emit
deterministic, DRC/LVS-preserving remediation actions for the patcher and OpenLane 2
config generator (never suppressing checks or relaxing clock_period_ns).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ClosureRecipe:
    recipe_id: str
    trigger: str
    target_layer: str
    description: str
    config_delta: dict[str, Any]
    openlane_overrides: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "recipe_id": self.recipe_id,
            "trigger": self.trigger,
            "target_layer": self.target_layer,
            "description": self.description,
            "config_delta": self.config_delta,
            "openlane_overrides": self.openlane_overrides,
        }


RECIPES: tuple[ClosureRecipe, ...] = (
    ClosureRecipe(
        recipe_id="pipeline_mac_reduction",
        trigger="wns_ns < 0.0 and arch_sel == 1",
        target_layer="tile_rtl",
        description=(
            "Switch combinational parallel tree (arch_sel=1) to 2-stage pipelined MAC/reduction tree "
            "(arch_sel=2) to cut critical-path logic depth without relaxing clock_period_ns."
        ),
        config_delta={"arch_sel": 2},
        openlane_overrides={},
    ),
    ClosureRecipe(
        recipe_id="reduce_lane_fanout",
        trigger="wns_ns < -1.0 and num_lanes >= 8",
        target_layer="tile_rtl",
        description=(
            "Halve parallel output lanes (e.g., 8 -> 4) to shorten Wishbone output mux fanout and "
            "reduce routing congestion on setup-critical paths."
        ),
        config_delta={"num_lanes": 4},
        openlane_overrides={},
    ),
    ClosureRecipe(
        recipe_id="antenna_diode_closure",
        trigger="antenna_violations > 0",
        target_layer="floorplan_config",
        description=(
            "Enable iterative GRT antenna repair with heuristic diode insertion (sky130_fd_sc_hd__diode_2) "
            "while keeping RUN_ANTENNA_CHECK and ERROR_ON_* strictly enabled."
        ),
        config_delta={},
        openlane_overrides={
            "GRT_ANTENNA_ITERS": 10,
            "GRT_ANTENNA_MARGIN": 10,
            "RUN_HEURISTIC_DIODE_INSERTION": True,
            "DIODE_CELL": "sky130_fd_sc_hd__diode_2",
            "DIODE_PADDING": 2,
            "RUN_ANTENNA_CHECK": True,
        },
    ),
    ClosureRecipe(
        recipe_id="register_wb_readback_guidance",
        trigger="wns_ns < 0.0 and arch_sel == 0",
        target_layer="tile_rtl",
        description=(
            "Insert registered Wishbone readback stage on serial datapath (arch_sel=0) and lower "
            "vector accumulation fan-in while preserving wb_ack_o protocol and formal equivalence."
        ),
        config_delta={"arch_sel": 2, "vec_len": 8},
        openlane_overrides={},
    ),
)


def recommend_closure_recipes(
    *,
    wns_ns: float | None = None,
    arch_sel: int | None = None,
    num_lanes: int | None = None,
    antenna_violations: int = 0,
) -> list[ClosureRecipe]:
    """Return applicable timing/antenna closure recipes ordered by expected impact."""
    picked: list[ClosureRecipe] = []
    if wns_ns is not None and wns_ns < 0.0:
        if arch_sel == 1:
            picked.append(RECIPES[0])
        elif arch_sel == 0:
            picked.append(RECIPES[3])
        if wns_ns < -1.0 and num_lanes is not None and num_lanes >= 8:
            picked.append(RECIPES[1])
    if antenna_violations > 0:
        picked.append(RECIPES[2])
    return picked
