"""Real deterministic NumPy quantization & sparsity accuracy proxy (Phase 2).

Trains a tiny 2-layer MLP on a reproducible synthetic multi-class benchmark
(no internet download, no PyTorch overhead, runs in <0.5 s), then evaluates
real quantized forward passes for 1-bit BNN, INT4, or INT8 with optional
magnitude pruning (`sparsity_ratio`).
"""

from __future__ import annotations

import argparse
import json
from typing import Any

import numpy as np


def _make_dataset(
    *,
    num_samples: int = 800,
    in_dim: int = 16,
    num_classes: int = 4,
    seed: int = 2026,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    centers = rng.normal(0.0, 1.35, size=(num_classes, in_dim)).astype(np.float32)
    labels = rng.integers(0, num_classes, size=num_samples)
    noise = rng.normal(0.0, 0.95, size=(num_samples, in_dim)).astype(np.float32)
    x = centers[labels] + noise
    split = int(num_samples * 0.75)
    return x[:split], labels[:split], x[split:], labels[split:]


def _train_fp32_mlp(
    x_train: np.ndarray,
    y_train: np.ndarray,
    *,
    hidden_dim: int = 16,
    num_classes: int = 4,
    epochs: int = 140,
    lr: float = 0.08,
    seed: int = 2026,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed + 1)
    n, d = x_train.shape
    w1 = (rng.normal(0.0, 0.35, size=(d, hidden_dim))).astype(np.float32)
    b1 = np.zeros(hidden_dim, dtype=np.float32)
    w2 = (rng.normal(0.0, 0.35, size=(hidden_dim, num_classes))).astype(np.float32)
    b2 = np.zeros(num_classes, dtype=np.float32)

    y_oh = np.eye(num_classes, dtype=np.float32)[y_train]
    for _ in range(epochs):
        z1 = x_train @ w1 + b1
        h1 = np.tanh(z1)
        logits = h1 @ w2 + b2
        logits = logits - logits.max(axis=1, keepdims=True)
        exp_l = np.exp(logits)
        probs = exp_l / exp_l.sum(axis=1, keepdims=True)

        d_logits = (probs - y_oh) / n
        dw2 = h1.T @ d_logits
        db2 = d_logits.sum(axis=0)
        dh1 = d_logits @ w2.T
        dz1 = dh1 * (1.0 - h1 * h1)
        dw1 = x_train.T @ dz1
        db1 = dz1.sum(axis=0)

        w1 -= lr * dw1
        b1 -= lr * db1
        w2 -= lr * dw2
        b2 -= lr * db2

    return w1, b1, w2, b2


def _prune_tensor(t: np.ndarray, sparsity_ratio: float) -> np.ndarray:
    if sparsity_ratio <= 0.0:
        return t.copy()
    flat = np.abs(t).ravel()
    k = int(round(flat.size * sparsity_ratio))
    if k <= 0:
        return t.copy()
    if k >= flat.size:
        return np.zeros_like(t)
    thresh = np.partition(flat, k - 1)[k - 1]
    out = t.copy()
    out[np.abs(out) <= thresh] = 0.0
    return out


def _quantize_symmetric(t: np.ndarray, bits: int) -> np.ndarray:
    if bits == 1:
        signs = np.where(t >= 0.0, 1.0, -1.0).astype(np.float32)
        zero_mask = t == 0.0
        scale = float(np.mean(np.abs(t[~zero_mask]))) if np.any(~zero_mask) else 1.0
        out = signs * scale
        out[zero_mask] = 0.0
        return out
    qmax = float((1 << (bits - 1)) - 1)
    max_abs = float(np.max(np.abs(t)))
    if max_abs == 0.0:
        return np.zeros_like(t)
    scale = max_abs / qmax
    return np.clip(np.round(t / scale), -qmax, qmax).astype(np.float32) * scale


def _eval_mlp(
    x: np.ndarray,
    y: np.ndarray,
    w1: np.ndarray,
    b1: np.ndarray,
    w2: np.ndarray,
    b2: np.ndarray,
    act_bits: int | None = None,
) -> float:
    xq = _quantize_symmetric(x, act_bits) if act_bits is not None else x
    h1 = np.tanh(xq @ w1 + b1)
    h1q = _quantize_symmetric(h1, act_bits) if act_bits is not None else h1
    logits = h1q @ w2 + b2
    preds = np.argmax(logits, axis=1)
    return float(np.mean(preds == y))


def evaluate_quantization(
    *,
    precision_bits: int,
    sparsity_mode: str = "dense",
    sparsity_ratio: float = 0.0,
    vec_len: int = 16,
    num_lanes: int = 8,
    seed: int = 2026,
) -> dict[str, Any]:
    """Run real FP32 vs quantized+pruned MLP evaluation and return measured metrics."""
    if precision_bits not in (1, 4, 8):
        raise ValueError(f"Unsupported precision_bits={precision_bits}; expected 1, 4, or 8.")
    eff_sparsity = sparsity_ratio if sparsity_mode == "zero_skip" else 0.0

    x_tr, y_tr, x_te, y_te = _make_dataset(in_dim=max(4, vec_len), seed=seed)
    w1, b1, w2, b2 = _train_fp32_mlp(x_tr, y_tr, hidden_dim=max(4, num_lanes), seed=seed)
    fp32_acc = _eval_mlp(x_te, y_te, w1, b1, w2, b2, act_bits=None)

    w1_p = _prune_tensor(w1, eff_sparsity)
    w2_p = _prune_tensor(w2, eff_sparsity)
    w1_q = _quantize_symmetric(w1_p, precision_bits)
    w2_q = _quantize_symmetric(w2_p, precision_bits)
    quant_acc = _eval_mlp(x_te, y_te, w1_q, b1, w2_q, b2, act_bits=precision_bits)

    total_params = w1_q.size + w2_q.size
    zero_params = int(np.sum(w1_q == 0.0) + np.sum(w2_q == 0.0))
    measured_sparsity = zero_params / total_params

    return {
        "quant_benchmark": "synthetic_mlp_v1",
        "fp32_accuracy": round(fp32_acc, 4),
        "quant_accuracy": round(quant_acc, 4),
        "accuracy_drop_pct": round((fp32_acc - quant_acc) * 100.0, 2),
        "measured_sparsity": round(measured_sparsity, 4),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate deterministic quantization accuracy proxy.")
    parser.add_argument("--precision", type=int, choices=(1, 4, 8), default=4)
    parser.add_argument("--sparsity-mode", choices=("dense", "zero_skip"), default="dense")
    parser.add_argument("--sparsity-ratio", type=float, default=0.0)
    parser.add_argument("--vec-len", type=int, default=16)
    parser.add_argument("--lanes", type=int, default=8)
    args = parser.parse_args(argv)
    print(
        json.dumps(
            evaluate_quantization(
                precision_bits=args.precision,
                sparsity_mode=args.sparsity_mode,
                sparsity_ratio=args.sparsity_ratio,
                vec_len=args.vec_len,
                num_lanes=args.lanes,
            ),
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
