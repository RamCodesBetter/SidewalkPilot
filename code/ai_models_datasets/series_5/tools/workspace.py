"""Shared source locations for direct CLI entry points and flat module imports."""

from pathlib import Path
import sys

# Anchor the tool registry to this file so paths do not depend on the terminal's working directory.
TOOLS = Path(__file__).resolve().parent
SERIES5 = TOOLS.parent

# The common trainer reads its recipe JSONs through this stable name.
CONFIGS = TOOLS / "settings/trainer_defaults"

# Register only first-party Python directories for flat imports from direct-run scripts.
MODULE_DIRS = tuple(TOOLS / group for group in (
    "data/campaign_splits", "data/reviewed_sets", "data/review_sampling", "data/review_analysis",
    "perception/auto_labelers", "perception/assisted_labels", "perception/mask_quality",
    "perception/screening_runs", "perception/deferred_cases", "perception/model_audits",
    "outputs/mask_viewers", "outputs/progress_dashboard", "outputs/onnx_export",
))

# Find configs and viewer assets by filename without adding them to Python's import path.
RESOURCE_DIRS = (
    TOOLS / "settings/label_policy",
    CONFIGS,
    TOOLS / "outputs/mask_viewers/assets",
)


# Allow direct-run scripts to import the common trainer and sibling tools.
def activate():
    # sys.path stores directory strings; the absolute registry paths work from any starting directory.
    for directory in (SERIES5, TOOLS, *MODULE_DIRS):
        value = str(directory)

        # Repeated calls must not duplicate existing import entries.
        if value not in sys.path:
            sys.path.insert(0, value)


# Resolve a named repo resource without making its meaning depend on search order.
def source_path(name):
    """Resolve one source/config filename; never guess between duplicates."""

    # Only filenames are valid: callers cannot use a relative path to bypass the registry.
    if not isinstance(name, str) or Path(name).name != name or "\\" in name:
        raise ValueError(f"Expected a plain source filename: {name!r}")

    # Search both Python and resource directories and collect every candidate that exists as a file.
    locations = (SERIES5, TOOLS, *MODULE_DIRS, *RESOURCE_DIRS)
    matches = [root / name for root in locations if (root / name).is_file()]

    # Reject ambiguous names and missing files instead of guessing a match.
    if len(matches) != 1:
        raise FileNotFoundError(
            f"Expected exactly one source file for {name!r}, found {len(matches)}"
        )

    # Return a Path so callers can open or inspect the resolved file.
    return matches[0]
