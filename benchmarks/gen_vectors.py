"""Standalone golden-model test vector generator for accel_tile_wb."""

from __future__ import annotations

import argparse
import random
from pathlib import Path


def _encode_twos(val: int, bits: int) -> int:
    mask = (1 << bits) - 1
    return val & mask


def _decode_val(raw: int, bits: int) -> int:
    if bits == 1:
        return 1 if (raw & 1) else -1
    sign_bit = 1 << (bits - 1)
    return raw - (1 << bits) if (raw & sign_bit) else raw


def generate_vectors(
    *,
    out_dir: Path,
    precision_bits: int,
    num_lanes: int,
    vec_len: int,
    num_tests: int = 8,
    seed: int = 42,
) -> dict:
    if precision_bits not in (1, 4, 8):
        raise ValueError(f"Unsupported precision_bits={precision_bits}; expected 1, 4, or 8.")

    rng = random.Random(seed)
    out_dir.mkdir(parents=True, exist_ok=True)

    lo, hi = (0, 1) if precision_bits == 1 else (-(1 << (precision_bits - 1)), (1 << (precision_bits - 1)) - 1)

    weights_raw: list[list[int]] = []
    for _ in range(num_lanes):
        lane = [_encode_twos(rng.randint(lo, hi), precision_bits) for _ in range(vec_len)]
        weights_raw.append(lane)

    acts_raw: list[list[int]] = []
    expected: list[list[int]] = []
    for _ in range(num_tests):
        vec = [_encode_twos(rng.randint(lo, hi), precision_bits) for _ in range(vec_len)]
        acts_raw.append(vec)
        out_vec: list[int] = []
        for lane in range(num_lanes):
            acc = sum(
                _decode_val(vec[k], precision_bits) * _decode_val(weights_raw[lane][k], precision_bits)
                for k in range(vec_len)
            )
            out_vec.append(acc & 0xFFFFFFFF)
        expected.append(out_vec)

    (out_dir / "weights.hex").write_text(
        "\n".join(f"{val:02x}" for lane in weights_raw for val in lane) + "\n",
        encoding="utf-8",
    )
    (out_dir / "activations.hex").write_text(
        "\n".join(f"{val:02x}" for vec in acts_raw for val in vec) + "\n",
        encoding="utf-8",
    )
    (out_dir / "expected.hex").write_text(
        "\n".join(f"{val:08x}" for vec in expected for val in vec) + "\n",
        encoding="utf-8",
    )
    return {
        "precision_bits": precision_bits,
        "num_lanes": num_lanes,
        "vec_len": vec_len,
        "num_tests": num_tests,
        "seed": seed,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate golden vectors for accel_tile_wb.")
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--precision", type=int, choices=(1, 4, 8), default=4)
    parser.add_argument("--lanes", type=int, default=8)
    parser.add_argument("--vec-len", type=int, default=16)
    parser.add_argument("--num-tests", type=int, default=8)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args(argv)

    generate_vectors(
        out_dir=Path(args.out_dir),
        precision_bits=args.precision,
        num_lanes=args.lanes,
        vec_len=args.vec_len,
        num_tests=args.num_tests,
        seed=args.seed,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
