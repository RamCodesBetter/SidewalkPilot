#!/usr/bin/env python3
"""Run the fixed 5.E training recipe."""

from series_5_sidewalkpilot_trainer import run_fixed_experiment


if __name__ == "__main__":
    # E is the freeze-first counterpart to C. Freezing the encoder initially does not freeze the
    # decoder that learns to draw the mask.
    run_fixed_experiment("5.E")
