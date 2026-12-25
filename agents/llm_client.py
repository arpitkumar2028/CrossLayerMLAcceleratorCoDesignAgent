"""Pluggable zero-cost LLM client and strict Pydantic schemas for Phase 5.

Supported providers (all free, zero extra Python dependencies via stdlib urllib):
- `heuristic`     : deterministic cross-layer planner (100% offline, zero API key)
- `ollama`        : local Ollama REST API (`http://localhost:11434/api/chat`)
- `openai_compat` : Groq / OpenRouter / any OpenAI-compatible `/chat/completions`
- `gemini`        : Google AI Studio / Gemini REST API
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
ProviderName = Literal["heuristic", "random", "single_layer", "ollama", "openai_compat", "gemini"]

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


class ConfigDelta(BaseModel):
    """Typed cross-layer knob delta emitted by the Planner."""

    model_config = ConfigDict(extra="allow")

    precision_bits: Literal[1, 4, 8] | None = None
    num_lanes: Literal[4, 8, 16] | None = None
    vec_len: Literal[8, 16, 32] | None = None
    arch_sel: Literal[0, 1, 2] | None = None
    sram_banks: Literal[1, 2, 4] | None = None
    sparsity_mode: Literal["dense", "zero_skip"] | None = None
    sparsity_ratio: float | None = Field(default=None, ge=0.0, lt=1.0)
    clock_period_ns: float | None = None


class RTLEdit(BaseModel):
    """Scoped literal search/replace edit restricted to `benchmarks/rtl/*.v`."""

    model_config = ConfigDict(extra="forbid")

    file: str
    search: str
    replace: str


class PlannerProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hypothesis_id: str
    parent_run_id: int | None = None
    target_layer: Literal["quantization", "tile_rtl", "memory_bus", "floorplan_config"]
    change_summary: str
    expected_tradeoff: str
    target_files: list[str]
    stage_to_run: Literal["proxy", "signoff"] = "proxy"
    config_delta: dict[str, Any] = Field(default_factory=dict)
    rtl_edit: RTLEdit | None = None


class CriticDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: int | None = None
    decision: Literal["accept", "promote_to_signoff", "reject", "revert"]
    status: Literal["accepted", "rejected", "reverted", "blocked", "error"]
    pareto_improving: bool
    metric_deltas: dict[str, Any] = Field(default_factory=dict)
    reason: str


def extract_json_object(text: str) -> dict[str, Any]:
    """Extract a single JSON object from raw LLM output (bare or fenced)."""
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    match = _JSON_FENCE_RE.search(stripped)
    if match:
        obj = json.loads(match.group(1))
        if isinstance(obj, dict):
            return obj
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        obj = json.loads(stripped[start : end + 1])
        if isinstance(obj, dict):
            return obj
    raise ValueError(f"Could not extract JSON object from model output: {stripped[:200]!r}")


def load_role_prompt(role: Literal["planner", "patcher", "critic"]) -> str:
    return (PROMPTS_DIR / f"{role}.md").read_text(encoding="utf-8")


# Curated deterministic cross-layer search space covering precision, geometry,
# architecture, SRAM banking, and sparsity.
_HEURISTIC_CANDIDATES: tuple[dict[str, Any], ...] = (
    {"target_layer": "quantization", "change_summary": "Drop precision to 1-bit BNN with 8x16 parallel tree", "expected_tradeoff": "Lower area/energy, possible accuracy drop", "config_delta": {"precision_bits": 1, "num_lanes": 8, "vec_len": 16, "arch_sel": 1, "sram_banks": 1, "sparsity_mode": "dense", "sparsity_ratio": 0.0}},
    {"target_layer": "tile_rtl", "change_summary": "Switch 1-bit BNN to serial 1-MAC/lane architecture", "expected_tradeoff": "Minimal area vs higher latency cycles", "config_delta": {"precision_bits": 1, "num_lanes": 8, "vec_len": 16, "arch_sel": 0, "sram_banks": 1, "sparsity_mode": "dense", "sparsity_ratio": 0.0}},
    {"target_layer": "tile_rtl", "change_summary": "Shrink INT4 tile to 4 lanes x vec 8 serial", "expected_tradeoff": "Very low area/power vs fewer parallel outputs", "config_delta": {"precision_bits": 4, "num_lanes": 4, "vec_len": 8, "arch_sel": 0, "sram_banks": 1, "sparsity_mode": "dense", "sparsity_ratio": 0.0}},
    {"target_layer": "tile_rtl", "change_summary": "INT4 4 lanes x vec 16 parallel tree", "expected_tradeoff": "1-cycle latency with half the lanes of baseline", "config_delta": {"precision_bits": 4, "num_lanes": 4, "vec_len": 16, "arch_sel": 1, "sram_banks": 2, "sparsity_mode": "dense", "sparsity_ratio": 0.0}},
    {"target_layer": "quantization", "change_summary": "Enable 50% zero-skipping sparsity on INT4 4x16 parallel tree", "expected_tradeoff": "Lower active MAC energy at slight accuracy risk", "config_delta": {"precision_bits": 4, "num_lanes": 4, "vec_len": 16, "arch_sel": 1, "sram_banks": 2, "sparsity_mode": "zero_skip", "sparsity_ratio": 0.5}},
    {"target_layer": "memory_bus", "change_summary": "Dual-bank SRAM on INT4 8x16 parallel tree", "expected_tradeoff": "Eliminates Wishbone single-bank stall cycles", "config_delta": {"precision_bits": 4, "num_lanes": 8, "vec_len": 16, "arch_sel": 1, "sram_banks": 2, "sparsity_mode": "dense", "sparsity_ratio": 0.0}},
    {"target_layer": "quantization", "change_summary": "Enable 40% zero-skipping on INT4 8x16 dual-bank parallel tree", "expected_tradeoff": "Reduced MAC energy without losing 1-cycle speed", "config_delta": {"precision_bits": 4, "num_lanes": 8, "vec_len": 16, "arch_sel": 1, "sram_banks": 2, "sparsity_mode": "zero_skip", "sparsity_ratio": 0.4}},
    {"target_layer": "tile_rtl", "change_summary": "Pipeline 1-bit BNN 8x16 with 2 SRAM banks", "expected_tradeoff": "Adds FF area for shorter combinational critical path", "config_delta": {"precision_bits": 1, "num_lanes": 8, "vec_len": 16, "arch_sel": 2, "sram_banks": 2, "sparsity_mode": "dense", "sparsity_ratio": 0.0}},
    {"target_layer": "tile_rtl", "change_summary": "INT4 4 lanes x vec 8 parallel tree (compact fast tile)", "expected_tradeoff": "Low area and 1-cycle compute", "config_delta": {"precision_bits": 4, "num_lanes": 4, "vec_len": 8, "arch_sel": 1, "sram_banks": 2, "sparsity_mode": "dense", "sparsity_ratio": 0.0}},
    {"target_layer": "quantization", "change_summary": "INT8 4 lanes x vec 8 serial with 2 banks", "expected_tradeoff": "High accuracy at moderate area", "config_delta": {"precision_bits": 8, "num_lanes": 4, "vec_len": 8, "arch_sel": 0, "sram_banks": 2, "sparsity_mode": "dense", "sparsity_ratio": 0.0}},
    {"target_layer": "quantization", "change_summary": "INT8 4 lanes x vec 8 parallel tree with 50% sparsity", "expected_tradeoff": "High accuracy + fast 1-cycle compute + reduced MAC energy", "config_delta": {"precision_bits": 8, "num_lanes": 4, "vec_len": 8, "arch_sel": 1, "sram_banks": 2, "sparsity_mode": "zero_skip", "sparsity_ratio": 0.5}},
    {"target_layer": "tile_rtl", "change_summary": "1-bit BNN 4 lanes x vec 8 parallel tree", "expected_tradeoff": "Ultra-tiny energy and area floor", "config_delta": {"precision_bits": 1, "num_lanes": 4, "vec_len": 8, "arch_sel": 1, "sram_banks": 1, "sparsity_mode": "dense", "sparsity_ratio": 0.0}},
    {"target_layer": "tile_rtl", "change_summary": "1-bit BNN 4 lanes x vec 16 parallel tree", "expected_tradeoff": "Balances BNN compactness with 16-wide dot product", "config_delta": {"precision_bits": 1, "num_lanes": 4, "vec_len": 16, "arch_sel": 1, "sram_banks": 1, "sparsity_mode": "dense", "sparsity_ratio": 0.0}},
    {"target_layer": "memory_bus", "change_summary": "INT4 4 lanes x vec 16 serial with 2 SRAM banks", "expected_tradeoff": "Zero stalls, compact INT4 accuracy", "config_delta": {"precision_bits": 4, "num_lanes": 4, "vec_len": 16, "arch_sel": 0, "sram_banks": 2, "sparsity_mode": "dense", "sparsity_ratio": 0.0}},
    {"target_layer": "quantization", "change_summary": "INT8 4 lanes x vec 16 serial with 40% sparsity", "expected_tradeoff": "High accuracy with zero-skip savings", "config_delta": {"precision_bits": 8, "num_lanes": 4, "vec_len": 16, "arch_sel": 0, "sram_banks": 2, "sparsity_mode": "zero_skip", "sparsity_ratio": 0.4}},
    {"target_layer": "tile_rtl", "change_summary": "INT4 4 lanes x vec 8 pipelined", "expected_tradeoff": "Tests pipelined timing vs area on compact tile", "config_delta": {"precision_bits": 4, "num_lanes": 4, "vec_len": 8, "arch_sel": 2, "sram_banks": 2, "sparsity_mode": "dense", "sparsity_ratio": 0.0}},
)


def _post_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout_s: float = 60.0) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    req_headers = {"Content-Type": "application/json", "User-Agent": "codesign-worker/0.1", **headers}
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"LLM HTTP {exc.code} from {url}: {body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"LLM connection failed for {url}: {exc}") from exc


class LLMClient:
    """Unified free-tier / local / heuristic client returning validated JSON contracts."""

    def __init__(
        self,
        *,
        provider: ProviderName = "heuristic",
        model: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout_s: float = 60.0,
        max_retries: int = 2,
        seed: int = 2026,
    ) -> None:
        self.provider = provider
        self.seed = seed
        self.model = model or os.environ.get("LLM_MODEL") or self._default_model(provider)
        self.base_url = (base_url or os.environ.get("LLM_BASE_URL") or self._default_base_url(provider)).rstrip("/")
        self.api_key = api_key if api_key is not None else os.environ.get("LLM_API_KEY", "")
        self.timeout_s = timeout_s
        self.max_retries = max_retries

    @staticmethod
    def _default_model(provider: ProviderName) -> str:
        return {
            "heuristic": "deterministic-pareto-v1",
            "random": "uniform-random-v1",
            "single_layer": "tile-only-sweep-v1",
            "ollama": "qwen2.5-coder:3b",
            "openai_compat": "openai/gpt-oss-120b",
            "gemini": "gemini-2.5-flash",
        }[provider]

    @staticmethod
    def _default_base_url(provider: ProviderName) -> str:
        return {
            "heuristic": "",
            "random": "",
            "single_layer": "",
            "ollama": "http://localhost:11434",
            "openai_compat": "https://api.groq.com/openai/v1",
            "gemini": "https://generativelanguage.googleapis.com/v1beta",
        }[provider]

    def is_live_configured(self) -> bool:
        if self.provider in ("heuristic", "random", "single_layer"):
            return True
        if self.provider in ("openai_compat", "gemini"):
            return bool(self.api_key)
        if self.provider == "ollama":
            try:
                with urllib.request.urlopen(f"{self.base_url}/api/tags", timeout=2.0):
                    return True
            except Exception:
                return False
        return False

    def _call_remote(self, system_prompt: str, user_payload: dict[str, Any]) -> str:
        user_msg = json.dumps(user_payload, indent=2)
        if self.provider == "ollama":
            resp = _post_json(
                f"{self.base_url}/api/chat",
                {
                    "model": self.model,
                    "format": "json",
                    "stream": False,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_msg},
                    ],
                },
                headers={},
                timeout_s=self.timeout_s,
            )
            return str(resp["message"]["content"])

        if self.provider == "openai_compat":
            if not self.api_key:
                raise RuntimeError("LLM_API_KEY is required for provider='openai_compat'.")
            resp = _post_json(
                f"{self.base_url}/chat/completions",
                {
                    "model": self.model,
                    "temperature": 0.2,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_msg},
                    ],
                },
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout_s=self.timeout_s,
            )
            return str(resp["choices"][0]["message"]["content"])

        if self.provider == "gemini":
            if not self.api_key:
                raise RuntimeError("LLM_API_KEY is required for provider='gemini'.")
            url = f"{self.base_url}/models/{self.model}:generateContent?key={self.api_key}"
            resp = _post_json(
                url,
                {
                    "system_instruction": {"parts": [{"text": system_prompt}]},
                    "contents": [{"role": "user", "parts": [{"text": user_msg}]}],
                    "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
                },
                headers={},
                timeout_s=self.timeout_s,
            )
            return str(resp["candidates"][0]["content"]["parts"][0]["text"])

        raise ValueError(f"Unsupported remote provider: {self.provider}")

    def plan_next(self, context: dict[str, Any], *, step_index: int, tried_keys: set[str]) -> PlannerProposal | None:
        if self.provider == "random":
            import random as _rand

            rng = _rand.Random(self.seed + step_index * 17)
            for _ in range(40):
                p = rng.choice([1, 4, 8])
                ln = rng.choice([4, 8])
                vec = rng.choice([8, 16])
                arch = rng.choice([0, 1, 2])
                banks = rng.choice([1, 2, 4])
                sp_mode = rng.choice(["dense", "zero_skip"])
                sp_ratio = rng.choice([0.3, 0.4, 0.5]) if sp_mode == "zero_skip" else 0.0
                delta = {
                    "precision_bits": p,
                    "num_lanes": ln,
                    "vec_len": vec,
                    "arch_sel": arch,
                    "sram_banks": banks,
                    "sparsity_mode": sp_mode,
                    "sparsity_ratio": sp_ratio,
                }
                if json.dumps(delta, sort_keys=True) not in tried_keys:
                    return PlannerProposal(
                        hypothesis_id=f"rand_iter_{step_index:02d}",
                        parent_run_id=context.get("best_parent_run_id"),
                        target_layer="quantization",
                        change_summary=f"Random sample p={p} l={ln} v={vec} a={arch} b={banks} sp={sp_mode}",
                        expected_tradeoff="Uniform random exploration baseline",
                        target_files=["benchmarks/baseline/config.json"],
                        stage_to_run="proxy",
                        config_delta=delta,
                    )
            return None

        if self.provider == "single_layer":
            single_space = [
                {"precision_bits": 4, "num_lanes": ln, "vec_len": vec, "arch_sel": arch, "sram_banks": 1, "sparsity_mode": "dense", "sparsity_ratio": 0.0}
                for arch in (0, 1, 2)
                for ln in (4, 8)
                for vec in (8, 16)
            ]
            for delta in single_space:
                if json.dumps(delta, sort_keys=True) not in tried_keys:
                    return PlannerProposal(
                        hypothesis_id=f"single_iter_{step_index:02d}",
                        parent_run_id=context.get("best_parent_run_id"),
                        target_layer="tile_rtl",
                        change_summary=f"Single-layer tile sweep l={delta['num_lanes']} v={delta['vec_len']} a={delta['arch_sel']}",
                        expected_tradeoff="Compute-only sweep baseline (no quantization/banking)",
                        target_files=["benchmarks/baseline/config.json"],
                        stage_to_run="proxy",
                        config_delta=delta,
                    )
            return None

        if self.provider == "heuristic":
            parent_id = context.get("best_parent_run_id")
            for cand in _HEURISTIC_CANDIDATES:
                key = json.dumps(cand["config_delta"], sort_keys=True)
                if key not in tried_keys:
                    return PlannerProposal(
                        hypothesis_id=f"auto_iter_{step_index:02d}",
                        parent_run_id=parent_id,
                        target_layer=cand["target_layer"],
                        change_summary=cand["change_summary"],
                        expected_tradeoff=cand["expected_tradeoff"],
                        target_files=["benchmarks/baseline/config.json"],
                        stage_to_run="proxy",
                        config_delta=cand["config_delta"],
                    )
            return None

        sys_prompt = load_role_prompt("planner")
        last_err: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                raw_text = self._call_remote(sys_prompt, {**context, "retry_attempt": attempt})
                return PlannerProposal.model_validate(extract_json_object(raw_text))
            except (ValueError, ValidationError, KeyError, RuntimeError) as exc:
                last_err = exc
        raise RuntimeError(f"Planner failed schema validation after retries: {last_err}")

    def critique(self, evidence: dict[str, Any]) -> CriticDecision:
        if self.provider in ("heuristic", "random", "single_layer"):
            status = evidence["stage1_status"]
            promote = bool(evidence.get("gate_decision", {}).get("promote"))
            if not evidence.get("guardrail_passed", True):
                return CriticDecision(
                    run_id=evidence.get("run_id"),
                    decision="revert",
                    status="blocked",
                    pareto_improving=False,
                    metric_deltas={},
                    reason=str(evidence.get("reason") or "Guardrail blocked"),
                )
            if status == "accepted" and promote:
                return CriticDecision(
                    run_id=evidence.get("run_id"),
                    decision="promote_to_signoff",
                    status="accepted",
                    pareto_improving=True,
                    metric_deltas=evidence.get("metric_deltas") or {},
                    reason=str(evidence.get("gate_decision", {}).get("reason") or evidence.get("reason")),
                )
            if status == "accepted":
                return CriticDecision(
                    run_id=evidence.get("run_id"),
                    decision="accept",
                    status="accepted",
                    pareto_improving=False,
                    metric_deltas=evidence.get("metric_deltas") or {},
                    reason=str(evidence.get("reason") or "Accepted on Stage-1"),
                )
            return CriticDecision(
                run_id=evidence.get("run_id"),
                decision="revert",
                status="reverted",
                pareto_improving=False,
                metric_deltas=evidence.get("metric_deltas") or {},
                reason=str(evidence.get("reason") or "Reverted regression"),
            )

        sys_prompt = load_role_prompt("critic")
        last_err: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                raw_text = self._call_remote(sys_prompt, {**evidence, "retry_attempt": attempt})
                return CriticDecision.model_validate(extract_json_object(raw_text))
            except (ValueError, ValidationError, KeyError, RuntimeError) as exc:
                last_err = exc
        raise RuntimeError(f"Critic failed schema validation after retries: {last_err}")
