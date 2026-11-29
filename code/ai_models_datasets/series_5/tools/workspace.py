"""Shared source locations for direct CLI entry points and flat module imports."""

from pathlib import Path
import sys

TOOLS = Path(__file__).resolve().parent
SERIES5 = TOOLS.parent
# The common trainer reads its recipe JSONs through this stable name.
CONFIGS = TOOLS / "settings/trainer_defaults"

# Only Python source directories belong on the import path. Settings and viewer
# assets are files we look up by name, not directories to import modules from.
MODULE_DIRS = tuple(TOOLS / group for group in (
    "data/campaign_splits", "data/reviewed_sets", "data/review_sampling", "data/review_analysis",
    "perception/auto_labelers", "perception/assisted_labels", "perception/mask_quality",
    "perception/screening_runs", "perception/deferred_cases", "perception/model_audits",
    "outputs/mask_viewers", "outputs/progress_dashboard", "outputs/onnx_export",
))
RESOURCE_DIRS = (
    TOOLS / "settings/label_policy",
    CONFIGS,
    TOOLS / "outputs/mask_viewers/assets",
)


def activate():
    # These tools are runnable as individual scripts. Resolve sibling imports from the workspace
    # layout rather than the caller's current directory.
    for directory in (SERIES5, TOOLS, *MODULE_DIRS):
        value = str(directory)
        if value not in sys.path:
            sys.path.insert(0, value)


def source_path(name):
    """Resolve one source/config filename; never guess between duplicates."""

    # Look up a specific source filename across tool folders; silently picking the first
    # duplicate would make the loaded implementation depend on path order.
    if not isinstance(name, str) or Path(name).name != name or "\\" in name:
        raise ValueError(f"Expected a plain source filename: {name!r}")

    locations = (SERIES5, TOOLS, *MODULE_DIRS, *RESOURCE_DIRS)
    # root / name constructs a candidate path; is_file() checks whether that candidate really
    # exists. Collect all matches before choosing: zero means missing, and more than one means an
    # ambiguous import.
    matches = [root / name for root in locations if (root / name).is_file()]

    if len(matches) != 1:
        raise FileNotFoundError(
            f"Expected exactly one source file for {name!r}, found {len(matches)}"
        )

    return matches[0]
