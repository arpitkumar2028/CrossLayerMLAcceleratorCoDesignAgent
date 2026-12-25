"""Real-dataset quantization & sparsity accuracy proxy (Phase A).

Uses the bundled **UCI Handwritten Digits** benchmark (`sklearn.datasets.load_digits`:
1,797 real 8x8 grayscale images across 10 classes — zero runtime network download).
Trains an FP32 2-layer MLP deterministically (cached per run) and evaluates real
post-training symmetric quantization (1-bit BNN, INT4, INT8) plus magnitude pruning.
"""

from __future__ import annotations

import argparse
import json
from functools import lru_cache
from typing import Any

import numpy as np
from sklearn.datasets import load_digits
from sklearn.model_selection import train_test_split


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


@lru_cache(maxsize=8)
def _load_and_train_digits(
    hidden_dim: int,
    seed: int,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, float]:
    digits = load_digits()
    # Center and normalize 8x8 pixel intensities to [-1, 1] for symmetric quantization
    x = ((digits.data.astype(np.float32) / 16.0) - 0.5) * 2.0
    y = digits.target.astype(np.int64)
    x_tr, x_te, y_tr, y_te = train_test_split(x, y, test_size=0.25, random_state=seed, stratify=y)

    rng = np.random.default_rng(seed)
    n, d = x_tr.shape
    num_classes = 10
    w1 = rng.normal(0.0, np.sqrt(1.0 / d), size=(d, hidden_dim)).astype(np.float32)
    b1 = np.zeros(hidden_dim, dtype=np.float32)
    w2 = rng.normal(0.0, np.sqrt(1.0 / hidden_dim), size=(hidden_dim, num_classes)).astype(np.float32)
    b2 = np.zeros(num_classes, dtype=np.float32)

    y_oh = np.eye(num_classes, dtype=np.float32)[y_tr]
    lr = 0.25
    batch_size = 128
    for _ in range(180):
        perm = rng.permutation(n)
        for start in range(0, n, batch_size):
            idx = perm[start : start + batch_size]
            xb = x_tr[idx]
            yb = y_oh[idx]
            bs = float(xb.shape[0])

            h1 = np.tanh(xb @ w1 + b1)
            logits = h1 @ w2 + b2
            logits = logits - logits.max(axis=1, keepdims=True)
            exp_l = np.exp(logits)
            probs = exp_l / exp_l.sum(axis=1, keepdims=True)

            d_logits = (probs - yb) / bs
            dw2 = h1.T @ d_logits
            db2 = d_logits.sum(axis=0)
            dh1 = d_logits @ w2.T
            dz1 = dh1 * (1.0 - h1 * h1)
            dw1 = xb.T @ dz1
            db1 = dz1.sum(axis=0)

            w1 -= lr * dw1
            b1 -= lr * db1
            w2 -= lr * dw2
            b2 -= lr * db2

    fp32_acc = _eval_mlp(x_te, y_te, w1, b1, w2, b2, act_bits=None)
    return x_te, y_te, w1, b1, w2, b2, fp32_acc


def evaluate_quantization(
    *,
    precision_bits: int,
    sparsity_mode: str = "dense",
    sparsity_ratio: float = 0.0,
    vec_len: int = 16,
    num_lanes: int = 8,
    seed: int = 2026,
) -> dict[str, Any]:
    """Evaluate FP32 vs quantized+pruned 10-class UCI Digits MLP."""
    if precision_bits not in (1, 4, 8):
        raise ValueError(f"Unsupported precision_bits={precision_bits}; expected 1, 4, or 8.")
    eff_sparsity = sparsity_ratio if sparsity_mode == "zero_skip" else 0.0

    # Map tile geometry (`num_lanes`) into hidden layer width (bounded for speed & signal)
    hidden_dim = max(16, min(64, int(num_lanes) * 2))
    _ = vec_len  # kept in signature for interface compatibility
    x_te, y_te, w1, b1, w2, b2, fp32_acc = _load_and_train_digits(hidden_dim, seed)

    w1_p = _prune_tensor(w1, eff_sparsity)
    w2_p = _prune_tensor(w2, eff_sparsity)
    w1_q = _quantize_symmetric(w1_p, precision_bits)
    w2_q = _quantize_symmetric(w2_p, precision_bits)
    quant_acc = _eval_mlp(x_te, y_te, w1_q, b1, w2_q, b2, act_bits=precision_bits)

    total_params = w1_q.size + w2_q.size
    zero_params = int(np.sum(w1_q == 0.0) + np.sum(w2_q == 0.0))
    measured_sparsity = zero_params / total_params

    return {
        "quant_benchmark": "uci_digits_10class_v1",
        "hidden_dim": hidden_dim,
        "test_samples": int(len(y_te)),
        "fp32_accuracy": round(fp32_acc, 4),
        "quant_accuracy": round(quant_acc, 4),
        "accuracy_drop_pct": round((fp32_acc - quant_acc) * 100.0, 2),
        "measured_sparsity": round(measured_sparsity, 4),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate UCI Digits 10-class quantization proxy.")
    parser.add_argument("--check", action="store_true", help="Print dataset metadata and full bit-width accuracy curve")
    parser.add_argument("--precision", type=int, choices=(1, 4, 8), default=4)
    parser.add_argument("--sparsity-mode", choices=("dense", "zero_skip"), default="dense")
    parser.add_argument("--sparsity-ratio", type=float, default=0.0)
    parser.add_argument("--lanes", type=int, default=8)
    args = parser.parse_args(argv)
    if args.check:
        digits = load_digits()
        curve = [
            evaluate_quantization(precision_bits=8, sparsity_mode="dense", num_lanes=args.lanes),
            evaluate_quantization(precision_bits=4, sparsity_mode="dense", num_lanes=args.lanes),
            evaluate_quantization(precision_bits=4, sparsity_mode="zero_skip", sparsity_ratio=0.5, num_lanes=args.lanes),
            evaluate_quantization(precision_bits=1, sparsity_mode="dense", num_lanes=args.lanes),
        ]
        print(
            json.dumps(
                {
                    "dataset": "uci_digits_10class_v1",
                    "total_samples": int(digits.data.shape[0]),
                    "features": int(digits.data.shape[1]),
                    "classes": int(len(np.unique(digits.target))),
                    "test_samples": curve[0]["test_samples"],
                    "fp32_accuracy": curve[0]["fp32_accuracy"],
                    "curve": [
                        {
                            "precision_bits": p,
                            "sparsity_mode": m,
                            "quant_accuracy": row["quant_accuracy"],
                            "accuracy_drop_pct": row["accuracy_drop_pct"],
                            "measured_sparsity": row["measured_sparsity"],
                        }
                        for (p, m), row in zip(
                            [(8, "dense"), (4, "dense"), (4, "zero_skip_0.5"), (1, "dense")],
                            curve,
                        )
                    ],
                },
                indent=2,
            )
        )
        return 0
    print(
        json.dumps(
            evaluate_quantization(
                precision_bits=args.precision,
                sparsity_mode=args.sparsity_mode,
                sparsity_ratio=args.sparsity_ratio,
                num_lanes=args.lanes,
            ),
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
