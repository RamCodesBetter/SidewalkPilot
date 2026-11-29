#!/usr/bin/env python3
"""Train Series 4.1 CF with current-dominant future trajectory supervision."""

# run_fixed_experiment is a function defined in series_4_common.py, not a model class. Read its
# four positional arguments in order: "4.1fg" names the experiment, "cf" selects the input/output
# contract, "4.1f" names the final checkpoint, and "4.1g" names the best checkpoint. They describe
# one training run, not four different networks.
from series_4_common import run_fixed_experiment


if __name__ == "__main__":
    # Future targets provide an auxiliary trajectory signal. The current steering prediction is
    # still the one needed at drive time.
    run_fixed_experiment(
        "4.1fg",
        "cf",
        "4.1f",
        "4.1g",
        training_profile = "future_trajectory",
    )
