#!/usr/bin/env python3
"""Train experimental Series 4 CF: current target plus future-target supervision."""

# run_fixed_experiment is a function defined in series_4_common.py, not a model class. Read its
# four positional arguments in order: "4.0fg" names the experiment, "cf" selects the input/output
# contract, "4.0f" names the final checkpoint, and "4.0g" names the best checkpoint. They describe
# one training run, not four different networks.
from series_4_common import run_fixed_experiment


if __name__ == "__main__":
    # CF adds future steering supervision without providing previous steering targets as inputs.
    run_fixed_experiment("4.0fg", "cf", "4.0f", "4.0g")
