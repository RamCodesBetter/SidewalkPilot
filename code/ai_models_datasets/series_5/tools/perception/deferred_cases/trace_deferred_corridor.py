"""Trace frozen pilot masks, without running SAM or changing any dataset or rule."""

import argparse
import json
from pathlib import Path
import sys

import numpy as np
from PIL import Image
from scipy import ndimage

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import workspace

workspace.activate()
import run_single_corridor_campaign as c
from screen_deferred_proposals import choose, islands


def trace(raw, frame):
    # Trace the decision for the same photo and proposals so a difference can be attributed to a
    # particular screening step.
    proposals = frame["proposals"]
    masks = {p["key"]: np.asarray(Image.open(raw / p["mask"])) == 1 for p in proposals}
    picked = {}

    # Test each saved prompt separately, even if the original detector would
    # return early. This separates missing proposals from rejected proposals.
    for j, threshold in enumerate((0.65, 0.55, 0.55)):
        items = [p for p in proposals if p["prompt"] == j]
        select, reason = c.instance(
            [masks[p["key"]] for p in items], [p["score"] for p in items], threshold
        )
        picked[c.PROMPTS[j]] = reason or "eligible"

    result, target, decision = choose(proposals, masks)
    ret = dict(original_prompt_checks = picked, pilot_decision = decision, **result)

    if target is not None and result.get("selected"):
        intersection = np.logical_and.reduce([c.anchored(masks[k]) for k in result["selected"]])
        radius = max(1, round(2 * np.sqrt(intersection.size / (1280 * 720))))
        eroded = ndimage.binary_erosion(intersection, iterations = radius, border_value = 1)
        # Compare the same proposals on both sides of erosion. An increase here
        # means the filter split the region, not that SAM returned detached pixels.
        ret["before_erosion"] = islands(intersection)[1]
        ret["after_erosion"] = islands(eroded)[1]
        # Counterfactual only: never add foreground, and never trust it as ground truth.
        main, info, _ = islands(target == 1)

        if (
            main is not None
            and not ret["before_erosion"].get("total", 1)
            and info["total"] <= 512 * target.size / (1280 * 720)
        ):
            draft = target.copy()
            draft[(target == 1) & ~main] = 255
            ret["cleanup_diagnostic"] = dict(
                removed = int(np.sum(draft != target)),
                # Require equal shapes and corresponding values. This is an exact array
                # comparison, not a tolerance-based floating-point comparison or a visual
                # similarity score.
                single_anchored = bool(np.array_equal(c.anchored(draft == 1), draft == 1)),
                known_background = float((draft == 0).mean()),
            )

    return ret


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description = __doc__)
    parser.add_argument("raw", type = Path)
    parser.add_argument("images", nargs = "+", type = int)
    args = parser.parse_args()
    frames = c.read_json(args.raw / "manifest.json")["frames"]
    # Serialize Python values to JSON text. This returns a string; writing bytes to a file or a
    # socket is a separate operation.
    print(json.dumps({i: trace(args.raw, frames[i - 1]) for i in args.images}, indent = 2))
