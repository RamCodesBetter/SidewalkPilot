"""Offline repair experiment restricted to the 30 frozen deferred-pilot photos."""

import argparse
from itertools import combinations
import os
from pathlib import Path
import sys
import tempfile

import cv2
import numpy as np
from PIL import Image
from scipy import ndimage

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import workspace

workspace.activate()
import run_single_corridor_campaign as campaign
from sample_deferred_frames import build

PREFIX = ("CS", "S", "PPW")

def collect(history, output):
    """Save raw SAM proposals; collecting a proposal does not accept it as a label."""
    # Proposal numbers only make sense for the original photo and prompt order.

    pilot = campaign.read_json(history / "series5-df-screen/deferred-pass1-pilot.json")

    if build(history, pilot["seed"]) != pilot or len(pilot["sample"]) != 30:
        raise ValueError("Unexpected pilot identity")

    # A seed fixes the draw, but not its source data. Check the inventory hash as well so a
    # replaced collection cannot silently reuse the old decisions.
    inventory = history / "series5-5CD-labeling/manifest.json"
    policy = campaign.read_json(history / "strict-pass-10000/policy.json")

    if campaign.sha256(inventory) != policy["contract"]["inventory"]:
        raise ValueError("Unexpected source inventory")

    source = Path(campaign.read_json(inventory)["source"])
    os.environ.update(HF_HUB_OFFLINE = "1", TRANSFORMERS_OFFLINE = "1")
    detector = campaign.Detector()
    records = []

    # Publish the directory only after all 30 photos and the manifest are complete.
    with tempfile.TemporaryDirectory(dir = output.parent) as tmp:
        root = Path(tmp) / "raw"
        root.mkdir()

        with (detector.torch.inference_mode(), detector.torch.autocast("cuda", dtype = detector.torch.bfloat16)):
            for frame_number, row in enumerate(pilot["sample"], 1):
                photo = campaign.safe_file(source, row["image"])

                if campaign.sha256(photo) != row["id"]:
                    raise ValueError("Photo changed")

                proposals = []

                with Image.open(photo) as image:
                    pixels = detector.processor(images = image.convert("RGB"), return_tensors = "pt").pixel_values.to("cuda")

                    image_features = detector.model.backbone.forward_image(pixels)
                    # Encode the photo once. Each prompt can return several object masks; CS3 means proposal 3 from the concrete-sidewalk prompt.

                    for prompt_index, prompt in enumerate(campaign.PROMPTS):
                        # The backbone has already encoded this photo. Combine those image
                        # features with the text features for this prompt, then run the grounding
                        # head. The result contains raw tensors for proposals: proposal number 3
                        # is one output within this invocation, not a third rerun.
                        raw = detector.model.forward_grounding(
                            backbone_out = {**image_features, **detector.text[prompt]},
                            find_input = detector.native.find_stage,
                            geometric_prompt = detector.model._get_dummy_prompt(),
                            find_target = None,
                        )

                        if not all(detector.torch.isfinite(raw[k]).all() for k in ("pred_masks", "pred_logits", "presence_logit_dec")):
                            raise ValueError("Nonfinite logits")

                        # 0.4 filters whole proposals; 0.5 binarizes individual pixels.
                        predictions = detector.processor.post_process_instance_segmentation(
                            campaign.hf_outputs(raw, detector.model.supervise_joint_box_scores),
                            threshold = 0.4,
                            mask_threshold = 0.5,
                            target_sizes = [(image.height, image.width)],
                        )[0]

                        for number, (mask, score) in enumerate(zip(predictions["masks"], predictions["scores"]), 1):
                            key = PREFIX[prompt_index] + str(number)

                            path = root / f"{frame_number:02}-{key}.png"

                            mask_array = (
                                mask.cpu()
                                .numpy()
                                .reshape(image.height, image.width)
                                .astype(np.uint8)
                            )

                            # Interpret the NumPy grid as image samples. A class-ID array
                            # containing 0 and 1 will look almost black when displayed as
                            # grayscale, even though those IDs are distinct and valid.
                            Image.fromarray(mask_array).save(path)

                            proposals.append(
                                dict(
                                    key = key, prompt = prompt_index, score = float(score), mask = path.name
                                )
                            )

                records.append(dict(id = row["id"], photo = str(photo), proposals = proposals))
                print(f"I{frame_number}: all 3 prompts, {len(proposals)} proposals", flush = True)

        campaign.write_json(
            root / "manifest.json",
            dict(frames = records, runtime = detector.runtime, screen = pilot["screening_identity"]),
        )

        root.rename(output)


def islands(foreground):
    """Measure foreground outside the one region connected to the camera-side anchor."""
    main = campaign.anchored(foreground)

    if main is None:
        return None, {}, False

    # Subtract the anchored component before counting islands. Otherwise the actual sidewalk
    # would be counted as the largest defect.
    extra = foreground & ~main
    # OpenCV groups touching nonzero pixels and returns a count, a component-ID grid, statistics
    # and centroids. Index 0 represents background. Component IDs describe connected shapes, not
    # semantic classes like sidewalk.
    _, _, stats, _ = cv2.connectedComponentsWithStats(extra.astype(np.uint8), connectivity = 8)

    # OpenCV's first stats row is background, not a detached sidewalk piece.
    sizes = sorted(map(int, stats[1:, cv2.CC_STAT_AREA]), reverse = True)
    scale = foreground.size / (1280 * 720)

    return (
        main,
        dict(total = sum(sizes), largest = max(sizes, default = 0), pieces = len(sizes)),
        (max(sizes, default = 0) <= 128 * scale and sum(sizes) <= 512 * scale),
    )


def choose(proposals, masks):
    """Return diagnostics, a class-ID mask (or None), and the screening decision."""
    valid, diagnostics = {}, {}

    for proposal in proposals:
        key = proposal["key"]
        main, info, ok = islands(masks[key])
        diagnostics[key] = dict(**info, eligible = ok, score = proposal["score"])

        if ok:
            valid[key] = (main, proposal["prompt"], proposal["score"])

    # Each edge stores agreement for two different prompt descriptions of the same photo. A high
    # SAM confidence alone says nothing about their agreement.
    edges = {}

    for a, b in combinations(valid, 2):
        mask_a, prompt_a, _ = valid[a]
        mask_b, prompt_b, _ = valid[b]

        if prompt_a != prompt_b:
            edges[frozenset((a, b))] = float(campaign.iou(mask_a, mask_b))

    groups = []

    # Prefer three-way agreement. Only search for a pair when none of the three-prompt groups
    # meets the checks.
    for n in (3, 2):
        # A group needs agreement across distinct prompts, not three near-identical
        # instances from one prompt. Same-prompt pairs have no entry in edges.

        for group in combinations(valid, n):
            # Each frozenset is an unordered pair: (CS3, S2) and (S2, CS3) address the same saved
            # IoU. Missing pairs default to zero, so two proposals from one prompt cannot
            # masquerade as independent support.
            overlaps = [edges.get(frozenset(pair), 0) for pair in combinations(group, 2)]

            # Weak members may support a strong proposal but cannot win by themselves.
            has_strong_proposal = any(
                score >= (0.65 if prompt_index == 0 else 0.55)
                for _, prompt_index, score in (valid[key] for key in group)
            )

            if min(overlaps) < 0.90 or not has_strong_proposal:
                continue

            groups.append((min(overlaps), group))

        if groups:
            break

    result = dict(
        proposals = diagnostics,
        pair_iou = {"+".join(sorted(k)): v for k, v in edges.items()},
        groups = [list(g) for _, g in groups],
    )

    if not groups:
        return result, None, "no supported group"

    # Rank by the weakest pairwise overlap in each group. One excellent pair cannot conceal a
    # poor match with the third prompt.
    groups.sort(key = lambda x: (-x[0], x[1]))

    # Equal-support groups must describe the same corridor, not just share a member.
    for (_, one), (_, two) in combinations(groups, 2):
        if any(campaign.iou(valid[a][0], valid[b][0]) < 0.90 for a in one for b in two):
            return result, None, "competing equally supported groups"

    _, keys = groups[0]
    cleaned = [valid[k][0] for k in keys]
    radius = max(1, round(2 * np.sqrt(cleaned[0].size / (1280 * 720))))

    # logical_and.reduce requires all chosen masks to contain the pixel. Erosion then shrinks that
    # shared interior by radius iterations, discarding a narrow band where the boundary is less
    # certain. The output is a Boolean grid before encoding class IDs.
    positive = ndimage.binary_erosion(
        np.logical_and.reduce(cleaned), iterations = radius, border_value = 1
    )

    # Only the shared interior is sidewalk. Disagreement and boundary pixels stay
    # unknown (255); calling them background would train against uncertain edges.
    negative = ndimage.binary_erosion(
        ~np.logical_or.reduce(cleaned), iterations = radius, border_value = 1
    )

    negative &= ~np.logical_or.reduce([masks[k] & ~valid[k][0] for k in keys])
    # Start with unknown everywhere. Only the shared interior becomes sidewalk and only the
    # shared exterior becomes known background.
    target = np.full(positive.shape, 255, dtype = np.uint8)
    target[negative] = 0
    target[positive] = 1
    target, _ = campaign.prepare_target(target)
    main, info, ok = islands(target == 1)

    # Recheck AFTER erosion: shrinking can cut a thin connection and create islands
    # even when the intersection was originally one continuous region (pilot I20).
    result.update(selected = list(keys), final_islands = info)

    if not ok:
        return result, target, "final corridor split or anchor/coverage failure"

    # Turn leftover detached positives into ignore pixels, not zero: removing a speck is not
    # evidence that the surface underneath is background.
    target[(target == 1) & ~main] = 255

    # Reject a mask with too little known exterior, even when its foreground is connected.
    # Connectivity alone cannot detect a mask flooding the image.
    if (target == 0).mean() < 0.03:
        return result, target, "insufficient known background"

    return result, target, "candidate_for_review"

if __name__ == "__main__":
    p = argparse.ArgumentParser(description = __doc__)
    p.add_argument("history", type = Path)
    p.add_argument("raw_output", type = Path)
    args = p.parse_args()

    if args.raw_output.exists():
        p.error("Use a new private output directory")

    collect(args.history, args.raw_output)
