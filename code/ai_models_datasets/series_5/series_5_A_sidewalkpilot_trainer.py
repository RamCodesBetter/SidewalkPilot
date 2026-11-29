#!/usr/bin/env python3
"""Run the fixed 5.A training recipe."""

# This import binds a name to the shared trainer function; importing does not run the recipe. When
# Python executes this file directly, __name__ is "__main__", so the call below passes the string
# "5.A" to the dispatcher. Follow that function to run_a() for the implementation.
from series_5_sidewalkpilot_trainer import run_fixed_experiment


if __name__ == "__main__":
    # 5.A is the reviewed-data binary baseline. The common trainer turns each RGB frame into
    # per-pixel class scores, not steering angles.
    run_fixed_experiment("5.A")
