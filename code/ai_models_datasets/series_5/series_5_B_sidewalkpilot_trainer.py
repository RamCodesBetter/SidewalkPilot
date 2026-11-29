#!/usr/bin/env python3
"""Run the fixed 5.B training recipe."""

from series_5_sidewalkpilot_trainer import run_fixed_experiment


if __name__ == "__main__":
    # 5.B retains the mobile baseline architecture but also uses pseudo-label supervision. The
    # recipe controls how much influence those targets have on the gradient.
    run_fixed_experiment("5.B")
