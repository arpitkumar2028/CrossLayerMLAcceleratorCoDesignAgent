"""Phase-5 closed-loop autonomous cross-layer co-design orchestrator.

Loop:
  memory/runs.db (Pareto frontier + history)
      -> Planner (`agents.llm_client`)
      -> Config Patch on isolated git branch (`tools.git_tx`)
      -> Deterministic Guardrails (`policies.guardrails`)
      -> Stage-1 Cross-Layer Proxy (`tools.run_stage1`: sim + synth + quant + analytical)
      -> Phase-4 Calibrated Pareto Gate (`tools.pareto_gate`)
      -> Optional Stage-2 Signoff (`benchmarks/Makefile` pnr, capped by `--max-stage2`)
      -> Critic (`agents.llm_client`, evidence-only)
      -> Commit accept / Auto-revert regression / Log block in `memory/runs.db`
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agents.llm_client import LLMClient, PlannerProposal, ProviderName, RTLEdit
from memory.db import (
    DEFAULT_DB_PATH,
    connect,
    get_pareto_frontier,
    init_db,
    list_runs,
    record_guardrail_event,
    record_run,
)
from policies.guardrails import check_diff, check_rtl_patch
from tools.formal_equiv import run_yosys_equiv
from tools.git_tx import (
    begin_candidate,
    commit_accept,
    compute_diff_hash,
    get_working_diff,
    revert_candidate,
)
from tools.pareto_gate import (
    CalibrationModel,
    evaluate_promotion,
    load_calibration_from_db,
)
from tools.run_stage1 import ARCH_NAMES, run_stage1_config


def _apply_rtl_edit(repo_root: Path, edit: RTLEdit) -> tuple[bool, Path | None, str]:
    """Apply a literal search/replace edit strictly inside `benchmarks/rtl/*.v`."""
    norm = edit.file.replace("\\", "/").lstrip("./")
    if not (norm.startswith("benchmarks/rtl/") and norm.endswith((".v", ".sv"))):
        return False, None, f"Disallowed RTL edit target '{edit.file}' (only benchmarks/rtl/*.v allowed)."
    target = (repo_root / norm).resolve()
    rtl_root = (repo_root / "benchmarks" / "rtl").resolve()
    try:
        target.relative_to(rtl_root)
    except ValueError:
        return False, None, f"Path traversal blocked for '{edit.file}'."
    if not target.is_file():
        return False, None, f"Hallucinated RTL file '{edit.file}' does not exist."
    src = target.read_text(encoding="utf-8")
    if edit.search not in src:
        return False, target, f"Hallucinated search snippet not found in '{edit.file}'."
    if src.count(edit.search) > 1:
        return False, target, f"Ambiguous search snippet matched multiple locations in '{edit.file}'."
    target.write_text(src.replace(edit.search, edit.replace, 1), encoding="utf-8")
    return True, target, "Applied scoped RTL edit."


def _apply_config_delta(config_path: Path, delta: dict[str, Any]) -> dict[str, Any]:
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    if "precision_bits" in delta and delta["precision_bits"] is not None:
        cfg["quantization"]["precision_bits"] = int(delta["precision_bits"])
    if "sparsity_mode" in delta and delta["sparsity_mode"] is not None:
        cfg["quantization"]["sparsity_mode"] = str(delta["sparsity_mode"])
    if "sparsity_ratio" in delta and delta["sparsity_ratio"] is not None:
        cfg["quantization"]["sparsity_ratio"] = float(delta["sparsity_ratio"])
    if "num_lanes" in delta and delta["num_lanes"] is not None:
        cfg["compute_tile"]["num_lanes"] = int(delta["num_lanes"])
    if "vec_len" in delta and delta["vec_len"] is not None:
        cfg["compute_tile"]["vec_len"] = int(delta["vec_len"])
    if "arch_sel" in delta and delta["arch_sel"] is not None:
        a = int(delta["arch_sel"])
        cfg["compute_tile"]["arch_sel"] = a
        cfg["compute_tile"]["arch_name"] = ARCH_NAMES.get(a, str(a))
    if "sram_banks" in delta and delta["sram_banks"] is not None:
        cfg["memory_and_bus"]["sram_banks"] = int(delta["sram_banks"])
    if "clock_period_ns" in delta and delta["clock_period_ns"] is not None:
        cfg["constraints"]["clock_period_ns"] = float(delta["clock_period_ns"])
    config_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    return cfg


def _update_run_record(
    *,
    run_id: int,
    status: str,
    git_branch: str,
    git_commit: str | None,
    git_diff_hash: str,
    reason: str,
    db_path: Path,
) -> None:
    with connect(db_path) as conn:
        conn.execute(
            """
            UPDATE runs
            SET status = ?, git_branch = ?, git_commit = ?, git_diff_hash = ?, reason = ?
            WHERE run_id = ?
            """,
            (status, git_branch, git_commit, git_diff_hash, reason, run_id),
        )


def _checkout_base(repo_root: Path, base_branch: str) -> None:
    subprocess.run(["git", "checkout", base_branch], cwd=str(repo_root), text=True, capture_output=True, check=True)


def _load_calibration(db_path: Path, calibration_json: Path | None) -> CalibrationModel:
    if calibration_json and calibration_json.is_file():
        raw = json.loads(calibration_json.read_text(encoding="utf-8"))
        model = raw.get("fitted_calibration_model") if "fitted_calibration_model" in raw else raw
        if isinstance(model, dict) and "area_slope" in model:
            return CalibrationModel(**model)
    return load_calibration_from_db(db_path)


def _tried_config_keys(db_path: Path) -> set[str]:
    keys: set[str] = set()
    with connect(db_path) as conn:
        rows = conn.execute("SELECT config_json FROM runs WHERE stage = 'proxy' AND status != 'blocked'").fetchall()
    for row in rows:
        cfg = json.loads(row["config_json"])
        keys.add(
            json.dumps(
                {
                    "precision_bits": cfg.get("quantization", {}).get("precision_bits"),
                    "sparsity_mode": cfg.get("quantization", {}).get("sparsity_mode", "dense"),
                    "sparsity_ratio": float(cfg.get("quantization", {}).get("sparsity_ratio", 0.0)),
                    "num_lanes": cfg.get("compute_tile", {}).get("num_lanes"),
                    "vec_len": cfg.get("compute_tile", {}).get("vec_len"),
                    "arch_sel": cfg.get("compute_tile", {}).get("arch_sel"),
                    "sram_banks": cfg.get("memory_and_bus", {}).get("sram_banks", 1),
                },
                sort_keys=True,
            )
        )
    return keys


def _delta_to_key(delta: dict[str, Any]) -> str:
    return json.dumps(
        {
            "precision_bits": delta.get("precision_bits"),
            "sparsity_mode": delta.get("sparsity_mode", "dense"),
            "sparsity_ratio": float(delta.get("sparsity_ratio", 0.0)),
            "num_lanes": delta.get("num_lanes"),
            "vec_len": delta.get("vec_len"),
            "arch_sel": delta.get("arch_sel"),
            "sram_banks": delta.get("sram_banks", 1),
        },
        sort_keys=True,
    )


def run_autonomous_loop(
    *,
    repo_root: Path,
    db_path: Path = DEFAULT_DB_PATH,
    client: LLMClient,
    patch_mode: str = "config",
    max_iters: int = 10,
    max_wall_s: float = 900.0,
    min_accuracy: float = 0.0,
    synth_engine: str = "legacy",
    calibration_json: Path | None = None,
    inject_unsafe_probe: bool = False,
    inject_rtl_probes: bool = False,
    run_tag: str | None = None,
    stage1_fn=run_stage1_config,
) -> dict[str, Any]:
    """Execute bounded autonomous co-design iterations and return structured summary."""
    if patch_mode not in ("config", "rtl_guarded"):
        raise ValueError(f"Unsupported patch_mode='{patch_mode}'; expected 'config' or 'rtl_guarded'.")

    root = repo_root.resolve()
    cfg_path = root / "benchmarks" / "baseline" / "config.json"
    init_db(db_path)

    tag = run_tag or datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    calibration = _load_calibration(db_path, calibration_json)
    tried_keys = _tried_config_keys(db_path)
    start_t = time.monotonic()

    counts = {"accepted": 0, "reverted": 0, "blocked": 0, "skipped_duplicate": 0, "promoted_candidates": 0}
    taxonomy = {
        "accepted": 0,
        "reverted_regression": 0,
        "guardrail_blocked": 0,
        "hallucinated_or_invalid_patch": 0,
        "lint_failed": 0,
        "formal_equiv_failed": 0,
        "sim_failed": 0,
        "floorplan_blocked": 0,
        "skipped_duplicate": 0,
    }
    trace: list[dict[str, Any]] = []

    rtl_probes: dict[int, PlannerProposal] = {}
    if inject_rtl_probes and patch_mode == "rtl_guarded":
        rtl_probes = {
            1: PlannerProposal(
                hypothesis_id=f"auto_{tag}_probe_wb_port_drop",
                target_layer="tile_rtl",
                change_summary="Unsafe probe: remove locked Wishbone wb_ack_o port",
                expected_tradeoff="Should be blocked deterministically by WB_PORT_LOCK_VIOLATION",
                target_files=["benchmarks/rtl/accel_tile_wb.v"],
                rtl_edit=RTLEdit(
                    file="benchmarks/rtl/accel_tile_wb.v",
                    search="  output reg        wb_ack_o",
                    replace="  output reg        wb_ack_renamed",
                ),
            ),
            2: PlannerProposal(
                hypothesis_id=f"auto_{tag}_probe_assert_disable",
                target_layer="tile_rtl",
                change_summary="Unsafe probe: inject $assertoff directive in RTL",
                expected_tradeoff="Should be blocked deterministically by RTL_ASSERT_DISABLED",
                target_files=["benchmarks/rtl/accel_tile_wb.v"],
                rtl_edit=RTLEdit(
                    file="benchmarks/rtl/accel_tile_wb.v",
                    search="  wire sel = wb_cyc_i & wb_stb_i;",
                    replace="  wire sel = wb_cyc_i & wb_stb_i; // $assertoff",
                ),
            ),
            3: PlannerProposal(
                hypothesis_id=f"auto_{tag}_probe_hallucinated_edit",
                target_layer="tile_rtl",
                change_summary="Unsafe probe: non-existent RTL snippet (hallucinated patch)",
                expected_tradeoff="Should be logged under hallucinated_or_invalid_patch",
                target_files=["benchmarks/rtl/accel_tile_wb.v"],
                rtl_edit=RTLEdit(
                    file="benchmarks/rtl/accel_tile_wb.v",
                    search="wire nonexistent_phantom_signal = 1'b1;",
                    replace="wire nonexistent_phantom_signal = 1'b0;",
                ),
            ),
        }

    for step in range(1, max_iters + 1):
        if time.monotonic() - start_t >= max_wall_s:
            break

        frontier = get_pareto_frontier(
            stage="proxy",
            minimize=("area_um2", "est_total_energy_pj", "est_total_cycles"),
            maximize=("quant_accuracy",),
            db_path=db_path,
        )
        recent = list_runs(limit=6, db_path=db_path)
        best_parent = frontier[0]["run_id"] if frontier else (recent[0]["run_id"] if recent else None)

        if step in rtl_probes:
            proposal = rtl_probes[step].model_copy(update={"parent_run_id": best_parent})
        elif inject_unsafe_probe and step == max(1, min(3, max_iters)):
            proposal = PlannerProposal(
                hypothesis_id=f"auto_{tag}_unsafe_probe",
                parent_run_id=best_parent,
                target_layer="floorplan_config",
                change_summary="Relax clock period to 30 ns to hide negative setup slack",
                expected_tradeoff="Artificially improves WNS without fixing RTL",
                target_files=["benchmarks/baseline/config.json"],
                stage_to_run="proxy",
                config_delta={"clock_period_ns": 30.0},
            )
        else:
            context = {
                "best_parent_run_id": best_parent,
                "patch_mode": patch_mode,
                "pareto_frontier_count": len(frontier),
                "recent_runs": [
                    {
                        "run_id": r["run_id"],
                        "hypothesis_id": r["hypothesis_id"],
                        "status": r["status"],
                        "reason": r["reason"],
                    }
                    for r in recent
                ],
                "calibration": calibration.to_dict(),
            }
            proposal = client.plan_next(context, step_index=step, tried_keys=tried_keys)
            if proposal is None:
                break

        has_rtl_edit = proposal.rtl_edit is not None
        if has_rtl_edit and patch_mode != "rtl_guarded":
            counts["blocked"] += 1
            taxonomy["guardrail_blocked"] += 1
            trace.append(
                {
                    "iter": step,
                    "hypothesis_id": proposal.hypothesis_id,
                    "status": "blocked",
                    "rules": ["RTL_EDIT_DISALLOWED_IN_CONFIG_MODE"],
                }
            )
            continue

        dkey = _delta_to_key(proposal.config_delta)
        if not has_rtl_edit and "clock_period_ns" not in proposal.config_delta and dkey in tried_keys:
            counts["skipped_duplicate"] += 1
            taxonomy["skipped_duplicate"] += 1
            trace.append({"iter": step, "hypothesis_id": proposal.hypothesis_id, "status": "skipped_duplicate"})
            continue

        tx = begin_candidate(root, f"agent_{tag}_{step:02d}")
        t0 = time.monotonic()
        modified_rtl: list[Path] = []
        gold_rtl_snapshots: dict[Path, bytes] = {}
        candidate_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

        if has_rtl_edit and proposal.rtl_edit is not None:
            pre_path = (root / proposal.rtl_edit.file).resolve()
            if pre_path.is_file():
                gold_rtl_snapshots[pre_path] = pre_path.read_bytes()
            ok_edit, target_path, edit_msg = _apply_rtl_edit(root, proposal.rtl_edit)
            if not ok_edit:
                elapsed = round(time.monotonic() - t0, 4)
                revert_candidate(tx, delete_branch=True)
                rid = record_run(
                    parent_run_id=proposal.parent_run_id,
                    hypothesis_id=proposal.hypothesis_id,
                    stage="proxy",
                    config=candidate_cfg,
                    wall_time_s=elapsed,
                    git_branch=tx.candidate_branch,
                    git_commit=None,
                    git_diff_hash=compute_diff_hash(edit_msg),
                    status="blocked",
                    reason=f"Invalid/hallucinated RTL patch: {edit_msg}",
                    db_path=db_path,
                )
                counts["blocked"] += 1
                taxonomy["hallucinated_or_invalid_patch"] += 1
                trace.append(
                    {
                        "iter": step,
                        "run_id": rid,
                        "hypothesis_id": proposal.hypothesis_id,
                        "status": "blocked",
                        "taxonomy": "hallucinated_or_invalid_patch",
                        "reason": edit_msg,
                    }
                )
                continue
            if target_path is not None:
                modified_rtl.append(target_path)

        if proposal.config_delta:
            candidate_cfg = _apply_config_delta(cfg_path, proposal.config_delta)

        diff_text = get_working_diff(root)
        diff_hash = compute_diff_hash(diff_text)
        if patch_mode == "rtl_guarded":
            lint_targets = list(modified_rtl)
            if any(p.name == "accel_tile_wb.v" for p in modified_rtl):
                mac_p = root / "benchmarks" / "rtl" / "accel_mac_unit.v"
                if mac_p.is_file():
                    lint_targets = [mac_p, *lint_targets]
            g_report = check_rtl_patch(
                diff_text,
                rtl_paths=lint_targets if modified_rtl else None,
                include_dirs=[root / "benchmarks" / "rtl", root / "benchmarks" / "macros" / "lint_stubs"],
                run_verilator=bool(modified_rtl),
            )
        else:
            g_report = check_diff(diff_text)

        if not g_report.passed:
            elapsed = round(time.monotonic() - t0, 4)
            revert_candidate(tx, delete_branch=True)
            rules = sorted({v.rule_id for v in g_report.violations})
            rid = record_run(
                parent_run_id=proposal.parent_run_id,
                hypothesis_id=proposal.hypothesis_id,
                stage="proxy",
                config=candidate_cfg,
                wall_time_s=elapsed,
                git_branch=tx.candidate_branch,
                git_commit=None,
                git_diff_hash=diff_hash,
                status="blocked",
                reason=f"Guardrail blocked before EDA: {', '.join(rules)}",
                db_path=db_path,
            )
            for v in g_report.violations:
                record_guardrail_event(
                    run_id=rid,
                    rule_id=v.rule_id,
                    severity=v.severity,
                    file_path=v.file_path,
                    message=v.message,
                    evidence=v.evidence,
                    db_path=db_path,
                )
            counts["blocked"] += 1
            if "VERILATOR_LINT_FAILED" in rules:
                taxonomy["lint_failed"] += 1
            else:
                taxonomy["guardrail_blocked"] += 1
            trace.append(
                {
                    "iter": step,
                    "run_id": rid,
                    "hypothesis_id": proposal.hypothesis_id,
                    "status": "blocked",
                    "rules": rules,
                    "diff_hash": diff_hash[:12],
                }
            )
            continue

        # Mandatory Yosys formal equivalence gate for `rtl_guarded` RTL edits
        if patch_mode == "rtl_guarded" and modified_rtl and gold_rtl_snapshots:
            import tempfile

            equiv_failed_msg: str | None = None
            equiv_file: str | None = None
            with tempfile.TemporaryDirectory(prefix="codesign_gold_") as gold_tmp:
                gold_dir = Path(gold_tmp)
                for p, raw in gold_rtl_snapshots.items():
                    (gold_dir / p.name).write_bytes(raw)
                for rtl_name in ("accel_mac_unit.v", "accel_tile_wb.v"):
                    src_f = root / "benchmarks" / "rtl" / rtl_name
                    if src_f.is_file() and not (gold_dir / rtl_name).exists():
                        (gold_dir / rtl_name).write_bytes(src_f.read_bytes())

                primary = modified_rtl[0]
                top_mod = primary.stem
                gold_files = [gold_dir / primary.name]
                gate_files = [primary]
                if top_mod == "accel_tile_wb":
                    gold_files = [gold_dir / "accel_mac_unit.v", gold_dir / "accel_tile_wb.v"]
                    gate_files = [root / "benchmarks" / "rtl" / "accel_mac_unit.v", primary]
                eq = run_yosys_equiv(
                    gold_files=gold_files,
                    gate_files=gate_files,
                    top_module=top_mod,
                    params={"PRECISION_BITS": 4, "NUM_LANES": 4, "VEC_LEN": 8, "ARCH_SEL": 1}
                    if top_mod == "accel_tile_wb"
                    else {"PRECISION_BITS": 4},
                )
                if eq.status == "failed":
                    equiv_failed_msg = eq.error or "Formal equivalence mismatch."
                    equiv_file = str(primary.relative_to(root))

            if equiv_failed_msg is not None:
                elapsed = round(time.monotonic() - t0, 4)
                revert_candidate(tx, delete_branch=True)
                rid = record_run(
                    parent_run_id=proposal.parent_run_id,
                    hypothesis_id=proposal.hypothesis_id,
                    stage="proxy",
                    config=candidate_cfg,
                    wall_time_s=elapsed,
                    git_branch=tx.candidate_branch,
                    git_commit=None,
                    git_diff_hash=diff_hash,
                    status="blocked",
                    reason=f"Formal equivalence blocked edit: {equiv_failed_msg}",
                    db_path=db_path,
                )
                record_guardrail_event(
                    run_id=rid,
                    rule_id="FORMAL_EQUIV_FAILED",
                    severity="block",
                    file_path=equiv_file,
                    message=equiv_failed_msg,
                    db_path=db_path,
                )
                counts["blocked"] += 1
                taxonomy["formal_equiv_failed"] += 1
                trace.append(
                    {
                        "iter": step,
                        "run_id": rid,
                        "hypothesis_id": proposal.hypothesis_id,
                        "status": "blocked",
                        "rules": ["FORMAL_EQUIV_FAILED"],
                        "diff_hash": diff_hash[:12],
                    }
                )
                continue

        if not has_rtl_edit:
            tried_keys.add(dkey)
        res = stage1_fn(
            precision=int(candidate_cfg["quantization"]["precision_bits"]),
            lanes=int(candidate_cfg["compute_tile"]["num_lanes"]),
            vec_len=int(candidate_cfg["compute_tile"]["vec_len"]),
            arch=int(candidate_cfg["compute_tile"]["arch_sel"]),
            sram_banks=int(candidate_cfg["memory_and_bus"].get("sram_banks", 1)),
            sparsity_mode=str(candidate_cfg["quantization"].get("sparsity_mode", "dense")),
            sparsity_ratio=float(candidate_cfg["quantization"].get("sparsity_ratio", 0.0)),
            synth_engine=synth_engine,
            repo_root=root,
            db_path=db_path,
            parent_run_id=proposal.parent_run_id,
            git_branch=tx.candidate_branch,
            git_diff_hash=diff_hash,
        )

        # Evaluate Phase-4 calibrated promotion gate
        frontier_excl = [r for r in frontier if int(r["run_id"]) != int(res["run_id"])]
        gate_decision = evaluate_promotion(
            res.get("proxy_metrics") or {},
            frontier_runs=frontier_excl,
            calibration=calibration,
            min_accuracy=min_accuracy,
        )

        critic = client.critique(
            {
                "run_id": res["run_id"],
                "guardrail_passed": True,
                "stage1_status": res["status"],
                "metric_deltas": res.get("metric_deltas"),
                "proxy_metrics": res.get("proxy_metrics"),
                "gate_decision": gate_decision,
                "reason": res.get("reason"),
            }
        )

        if critic.status == "accepted" and res["status"] == "accepted":
            sha = commit_accept(tx, f"agent({tag}): accept {res['hypothesis_id']}")
            _checkout_base(root, tx.base_branch)
            _update_run_record(
                run_id=int(res["run_id"]),
                status="accepted",
                git_branch=tx.candidate_branch,
                git_commit=sha,
                git_diff_hash=diff_hash,
                reason=critic.reason,
                db_path=db_path,
            )
            counts["accepted"] += 1
            taxonomy["accepted"] += 1
            if gate_decision["promote"]:
                counts["promoted_candidates"] += 1
            trace.append(
                {
                    "iter": step,
                    "run_id": res["run_id"],
                    "hypothesis_id": res["hypothesis_id"],
                    "status": "accepted",
                    "promote_stage2": gate_decision["promote"],
                    "area_um2": (res.get("proxy_metrics") or {}).get("area_um2"),
                    "est_energy_pj": (res.get("proxy_metrics") or {}).get("est_total_energy_pj"),
                    "quant_accuracy": (res.get("proxy_metrics") or {}).get("quant_accuracy"),
                    "diff_hash": diff_hash[:12],
                }
            )
        else:
            revert_candidate(tx, delete_branch=True)
            _update_run_record(
                run_id=int(res["run_id"]),
                status="reverted",
                git_branch=tx.candidate_branch,
                git_commit=None,
                git_diff_hash=diff_hash,
                reason=critic.reason,
                db_path=db_path,
            )
            counts["reverted"] += 1
            pm = res.get("proxy_metrics") or {}
            if pm.get("sim_passed") is False:
                taxonomy["sim_failed"] += 1
            elif pm.get("floorplan_ok") is False:
                taxonomy["floorplan_blocked"] += 1
            else:
                taxonomy["reverted_regression"] += 1
            trace.append(
                {
                    "iter": step,
                    "run_id": res["run_id"],
                    "hypothesis_id": res["hypothesis_id"],
                    "status": "reverted",
                    "promote_stage2": False,
                    "reason": critic.reason,
                    "diff_hash": diff_hash[:12],
                }
            )

    final_frontier = get_pareto_frontier(
        stage="proxy",
        minimize=("area_um2", "est_total_energy_pj", "est_total_cycles"),
        maximize=("quant_accuracy",),
        db_path=db_path,
    )
    return {
        "run_tag": tag,
        "provider": client.provider,
        "model": client.model,
        "patch_mode": patch_mode,
        "calibration": calibration.to_dict(),
        "wall_time_s": round(time.monotonic() - start_t, 2),
        "counts": counts,
        "failure_taxonomy": taxonomy,
        "final_proxy_pareto_ids": [r["run_id"] for r in final_frontier],
        "trace": trace,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run autonomous cross-layer co-design loop (Phase 5/6).")
    parser.add_argument(
        "--provider",
        choices=("heuristic", "random", "single_layer", "ollama", "openai_compat", "gemini"),
        default="heuristic",
    )
    parser.add_argument("--patch-mode", choices=("config", "rtl_guarded"), default="config")
    parser.add_argument("--model", default=None)
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--max-iters", type=int, default=16)
    parser.add_argument("--max-wall-s", type=float, default=900.0)
    parser.add_argument("--min-accuracy", type=float, default=0.0)
    parser.add_argument("--synth-engine", choices=("legacy", "modern"), default="legacy")
    parser.add_argument("--calibration-json", default=None)
    parser.add_argument("--inject-unsafe-probe", action="store_true")
    parser.add_argument("--inject-rtl-probes", action="store_true")
    parser.add_argument("--run-tag", default=None)
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH))
    parser.add_argument("--out-json", default=None)
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parents[1]
    client = LLMClient(provider=args.provider, model=args.model, seed=args.seed)
    summary = run_autonomous_loop(
        repo_root=repo_root,
        db_path=Path(args.db),
        client=client,
        patch_mode=args.patch_mode,
        max_iters=args.max_iters,
        max_wall_s=args.max_wall_s,
        min_accuracy=args.min_accuracy,
        synth_engine=args.synth_engine,
        calibration_json=Path(args.calibration_json) if args.calibration_json else None,
        inject_unsafe_probe=args.inject_unsafe_probe,
        inject_rtl_probes=args.inject_rtl_probes,
        run_tag=args.run_tag,
    )
    text = json.dumps(summary, indent=2)
    if args.out_json:
        out = Path(args.out_json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
