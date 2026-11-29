#!/usr/bin/env python3
"""Train Series 4.1 PC with robust, bounded steering-motion history."""

# run_fixed_experiment is a function defined in series_4_common.py, not a model class. Read its
# four positional arguments in order: "4.1pr" names the experiment, "pc" selects the input/output
# contract, "4.1p" names the final checkpoint, and "4.1r" names the best checkpoint. They describe
# one training run, not four different networks.
from series_4_common import run_fixed_experiment


if __name__ == "__main__":
    # History describes recent steering motion. Bounding its influence keeps the previous
    # command from dominating the current camera evidence.
    run_fixed_experiment(
        "4.1pr",
        "pc",
        "4.1p",
        "4.1r",
        training_profile = "history_robust",
    )
