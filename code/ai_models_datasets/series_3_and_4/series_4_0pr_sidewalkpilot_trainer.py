#!/usr/bin/env python3
"""Train experimental Series 4 PC: previous targets -> current target."""

# run_fixed_experiment is a function defined in series_4_common.py, not a model class. Read its
# four positional arguments in order: "4.0pr" names the experiment, "pc" selects the input/output
# contract, "4.0p" names the final checkpoint, and "4.0r" names the best checkpoint. They describe
# one training run, not four different networks.
from series_4_common import run_fixed_experiment


if __name__ == "__main__":
    # PC uses previous targets to help estimate the current one. Unlike PCF, it needs no future
    # output horizon.
    run_fixed_experiment("4.0pr", "pc", "4.0p", "4.0r")
