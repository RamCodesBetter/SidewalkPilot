#!/usr/bin/env python3
"""Run the fixed 5.B training recipe."""

# This import binds a name to the shared trainer function; importing does not run the recipe. When
# Python executes this file directly, __name__ is "__main__", so the call below passes the string
# "5.B" to the dispatcher. Follow that function to run_b() for the implementation.
from series_5_sidewalkpilot_trainer import run_fixed_experiment


if __name__ == "__main__":
    # 5.B retains the mobile baseline architecture but also uses pseudo-label supervision. The
    # recipe controls how much influence those targets have on the gradient.
    run_fixed_experiment("5.B")
