#!/usr/bin/env python3
"""Run the fixed 5.E training recipe."""

# This import binds a name to the shared trainer function; importing does not run the recipe.
# When Python executes this file directly, __name__ is "__main__", so the call below passes the string
# "5.E" to the dispatcher. Follow that function to run_convnext("5.E") for the implementation.
from series_5_sidewalkpilot_trainer import run_fixed_experiment


if __name__ == "__main__":
    # E is the freeze-first counterpart to C.
    # Freezing the encoder initially does not freeze the decoder that learns to draw the mask.
    run_fixed_experiment("5.E")
