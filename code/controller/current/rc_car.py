#!/usr/bin/python3
"""RC car controller entrypoint.

Model selection remains on the dashboard. Steering inference runs on the Jetson
Orin Nano.
"""

from __future__ import annotations

import argparse


def _parser() -> argparse.ArgumentParser:
    return argparse.ArgumentParser(description = __doc__)


def main(argv: list[str] | None = None) -> None:
    # Keep command-line startup separate from importing the package. Reading controller
    # utilities should not start the drive loop.
    _parser().parse_args(argv)
    # Importing inside main defers loading runtime dependencies until after argument parsing. For
    # example, --help can exit before hardware-related runtime modules are needed. run is a
    # function reference until the following parentheses invoke it.
    from rc_car_app.runtime import run

    run()


if __name__ == "__main__":
    main()
