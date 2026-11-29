#!/usr/bin/python3
import argparse


def parse_args():
    # This is the archived controller entry point. Options parsed here belong to that controller
    # revision, not automatically to the current runtime.
    parser = argparse.ArgumentParser(description = "RC car controller")
    # add_argument declares an option and its allowed values. This call builds a parser rule; it
    # does not load a model. Actual command-line strings are checked when parse_args() runs.
    parser.add_argument(
        "--model",
        choices = ("1.0", "1.0b", "1.1", "1.1b", "1.2", "1.2b"),
        default = "1.0",
        help = "Steering autonomy model to load from code/ai_models.",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    from rc_car_app.runtime import run

    run(model_choice = args.model)
