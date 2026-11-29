#!/usr/bin/env python3
"""Run the fixed 5.C training recipe."""

from series_5_sidewalkpilot_trainer import run_fixed_experiment


if __name__ == "__main__":
    # 5.C selects the ConvNeXt encoder and skip-connected decoder. The encoder can update from
    # the start; the fixed split is not redrawn each epoch.
    run_fixed_experiment("5.C")
