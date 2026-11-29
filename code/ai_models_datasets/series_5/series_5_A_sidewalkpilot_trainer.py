#!/usr/bin/env python3
"""Run the fixed 5.A training recipe."""

from series_5_sidewalkpilot_trainer import run_fixed_experiment


if __name__ == "__main__":
    # 5.A is the reviewed-data binary baseline. The common trainer turns each RGB frame into
    # per-pixel class scores, not steering angles.
    run_fixed_experiment("5.A")
