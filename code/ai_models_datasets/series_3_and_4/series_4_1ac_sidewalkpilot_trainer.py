#!/usr/bin/env python3
"""Train Series 4.1 PCF with robust history and future trajectory supervision."""

# run_fixed_experiment is a function defined in series_4_common.py, not a model class. Read its
# four positional arguments in order: "4.1ac" names the experiment, "pcf" selects the input/output
# contract, "4.1a" names the final checkpoint, and "4.1c" names the best checkpoint. They describe
# one training run, not four different networks.
from series_4_common import run_fixed_experiment


if __name__ == "__main__":
    # The profile selects how history and future errors are handled; the PCF signature still
    # describes which inputs and outputs exist.
    run_fixed_experiment(
        "4.1ac",
        "pcf",
        "4.1a",
        "4.1c",
        training_profile = "history_future_robust",
    )
