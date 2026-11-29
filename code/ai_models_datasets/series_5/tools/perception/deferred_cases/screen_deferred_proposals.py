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

# Find the Series 5 tool registry when this script runs directly from the command line.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import workspace

workspace.activate()
import run_single_corridor_campaign as campaign
from sample_deferred_frames import build

# These prefixes follow campaign.PROMPTS so CS3 identifies concrete-sidewalk proposal 3.
PREFIX = ("CS", "S", "PPW")


# Collect reproducible proposals before any repair rules change the masks.
def collect(history, output):
    """Save raw SAM proposals; collecting a proposal does not accept it as a label."""
    # Rebuild the seeded draw to confirm the 30 photos and their viewer numbering still match.
    pilot = campaign.read_json(history / "series5-df-screen/deferred-pass1-pilot.json")
    if build(history, pilot["seed"]) != pilot or len(pilot["sample"]) != 30:
        raise ValueError("Unexpected pilot identity")

    # A seed fixes the draw, not the source data; verify the inventory against the screening policy.
    inventory = history / "series5-5CD-labeling/manifest.json"
    policy = campaign.read_json(history / "strict-pass-10000/policy.json")
    if campaign.sha256(inventory) != policy["contract"]["inventory"]:
        raise ValueError("Unexpected source inventory")

    # Use the original photo root and require cached model files so this replay stays offline.
    source = Path(campaign.read_json(inventory)["source"])
    os.environ.update(HF_HUB_OFFLINE = "1", TRANSFORMERS_OFFLINE = "1")
    detector = campaign.Detector()
    records = []

    # Publish the directory only after all 30 photos and the manifest are complete.
    with tempfile.TemporaryDirectory(dir = output.parent) as tmp:
        root = Path(tmp) / "raw"
        root.mkdir()

        # Disable gradients and let autocast select BF16 for eligible CUDA operations.
        with (
            detector.torch.inference_mode(),
            detector.torch.autocast("cuda", dtype = detector.torch.bfloat16),
        ):
            # Keep the frozen order so viewer image numbers refer to the same photos on every replay.
            for frame_number, row in enumerate(pilot["sample"], 1):
                # Resolve the path under the inventory root and confirm the JPEG bytes did not change.
                photo = campaign.safe_file(source, row["image"])
                if campaign.sha256(photo) != row["id"]:
                    raise ValueError("Photo changed")

                # Accumulate proposals for one photo across all three prompts.
                proposals = []
                with Image.open(photo) as image:
                    # The processor returns a batched RGB tensor prepared for the SAM image backbone.
                    pixels = detector.processor(
                        images = image.convert("RGB"), return_tensors = "pt"
                    ).pixel_values.to("cuda")

                    # Compute spatial features once and reuse them across prompts for this photo.
                    image_features = detector.model.backbone.forward_image(pixels)

                    # Run each text prompt once; one call can return multiple candidate instances.
                    for prompt_index, prompt in enumerate(campaign.PROMPTS):
                        # Fuse cached photo and prompt features without adding a guiding point or box.
                        raw = detector.model.forward_grounding(
                            backbone_out = {**image_features, **detector.text[prompt]},
                            find_input = detector.native.find_stage,
                            geometric_prompt = detector.model._get_dummy_prompt(),
                            find_target = None,
                        )

                        # Invalid logits could turn into misleading scores or empty masks at thresholding.
                        if not all(
                            detector.torch.isfinite(raw[key]).all()
                            for key in ("pred_masks", "pred_logits", "presence_logit_dec")
                        ):
                            raise ValueError("Nonfinite logits")

                        # Use 0.4 for proposal scores and 0.5 for pixels; resize to original height and width.
                        predictions = detector.processor.post_process_instance_segmentation(
                            campaign.hf_outputs(raw, detector.model.supervise_joint_box_scores),
                            threshold = 0.4,
                            mask_threshold = 0.5,
                            target_sizes = [(image.height, image.width)],
                        )[0]

                        # Number the surviving masks from 1 within this prompt, in postprocessor order.
                        for number, (mask, score) in enumerate(
                            zip(predictions["masks"], predictions["scores"]), 1
                        ):
                            # Prefix the proposal number with both the frame number and prompt key for the PNG.
                            key = PREFIX[prompt_index] + str(number)
                            path = root / f"{frame_number:02}-{key}.png"

                            # Transfer the mask to CPU and preserve its 0/1 class IDs in an 8-bit image.
                            mask_array = (
                                mask.cpu()
                                .numpy()
                                .reshape(image.height, image.width)
                                .astype(np.uint8)
                            )

                            # Class ID 1 looks almost black in grayscale; the viewer supplies the overlay color.
                            Image.fromarray(mask_array).save(path)

                            # Preserve the score and prompt index so the same proposals can be screened offline.
                            proposals.append(
                                dict(
                                    key = key, prompt = prompt_index, score = float(score), mask = path.name
                                )
                            )

                # Finish this frame's manifest record before reporting its proposal count.
                records.append(dict(id = row["id"], photo = str(photo), proposals = proposals))
                print(f"I{frame_number}: all 3 prompts, {len(proposals)} proposals", flush = True)

        # Record model runtime and screening identity alongside the frame-to-mask mapping.
        campaign.write_json(
            root / "manifest.json",
            dict(frames = records, runtime = detector.runtime, screen = pilot["screening_identity"]),
        )

        # Move the finished bundle into place only after every mask and the manifest exist.
        root.rename(output)


# Separate tiny detached artifacts from the region connected to the near-camera anchor.
def islands(foreground):
    """Measure foreground outside the one region connected to the camera-side anchor."""
    # No qualifying anchor means there is no main region to clean up.
    main = campaign.anchored(foreground)
    if main is None:
        return None, {}, False

    # Subtract the main sidewalk before counting detached foreground as defects.
    extra = foreground & ~main

    # OpenCV counts diagonal contacts as connected with connectivity 8; only the component stats are needed.
    _, _, stats, _ = cv2.connectedComponentsWithStats(extra.astype(np.uint8), connectivity = 8)

    # OpenCV's first stats row is background, not a detached sidewalk piece.
    sizes = sorted(map(int, stats[1:, cv2.CC_STAT_AREA]), reverse = True)
    scale = foreground.size / (1280 * 720)

    # Scale the single-island and total-island pixel limits relative to a 1280 x 720 frame.
    return (
        main,
        dict(total = sum(sizes), largest = max(sizes, default = 0), pieces = len(sizes)),
        (max(sizes, default = 0) <= 128 * scale and sum(sizes) <= 512 * scale),
    )


# Accept consensus on one corridor without turning prompt disagreement into background.
def choose(proposals, masks):
    """Return diagnostics, a class-ID mask (or None), and the screening decision."""
    # Keep reasons for rejected proposals, but use only eligible masks for agreement checks.
    valid, diagnostics = {}, {}

    for proposal in proposals:
        key = proposal["key"]
        main, info, ok = islands(masks[key])
        diagnostics[key] = dict(**info, eligible = ok, score = proposal["score"])

        # Compare the anchored component, not the original mask with detached artifacts.
        if ok:
            valid[key] = (main, proposal["prompt"], proposal["score"])

    # Store mask IoU only for different prompts; duplicate proposals from one prompt are not independent evidence.
    edges = {}
    for a, b in combinations(valid, 2):
        mask_a, prompt_a, _ = valid[a]
        mask_b, prompt_b, _ = valid[b]

        if prompt_a != prompt_b:
            edges[frozenset((a, b))] = float(campaign.iou(mask_a, mask_b))

    # Look for eligible triples first, then pairs only if no triple passes.
    groups = []
    for n in (3, 2):
        # Enumerate each possible support group once.
        for group in combinations(valid, n):
            # Unordered keys retrieve pair IoU in either direction; missing same-prompt edges score zero.
            overlaps = [edges.get(frozenset(pair), 0) for pair in combinations(group, 2)]

            # Weak members may support a strong proposal but cannot win by themselves.
            has_strong_proposal = any(
                score >= (0.65 if prompt_index == 0 else 0.55)
                for _, prompt_index, score in (valid[key] for key in group)
            )

            # Require every pair to overlap by at least 90% IoU and at least one strong proposal.
            if min(overlaps) < 0.90 or not has_strong_proposal:
                continue

            groups.append((min(overlaps), group))

        # A passing triple outranks every pair, regardless of the pair's overlap.
        if groups:
            break

    # Serialize the evidence before returning, even when no mask can be selected.
    result = dict(
        proposals = diagnostics,
        pair_iou = {"+".join(sorted(k)): v for k, v in edges.items()},
        groups = [list(g) for _, g in groups],
    )

    # Without cross-prompt support, leave this photo deferred rather than use one detector score.
    if not groups:
        return result, None, "no supported group"

    # Rank by the weakest pair so excellent agreement between two masks cannot conceal a poor third match.
    groups.sort(key = lambda x: (-x[0], x[1]))

    # Equal-support groups must describe the same corridor, not just share a member.
    for (_, one), (_, two) in combinations(groups, 2):
        if any(campaign.iou(valid[a][0], valid[b][0]) < 0.90 for a in one for b in two):
            return result, None, "competing equally supported groups"

    # Build the uncertainty band from the winning group and scale its width with image dimensions.
    _, keys = groups[0]
    cleaned = [valid[k][0] for k in keys]
    radius = max(1, round(2 * np.sqrt(cleaned[0].size / (1280 * 720))))

    # Intersect all anchored masks and erode the shared interior to leave uncertain edge pixels unlabeled.
    positive = ndimage.binary_erosion(
        np.logical_and.reduce(cleaned), iterations = radius, border_value = 1
    )

    # Only pixels safely outside every anchored mask can be confidently treated as background.
    negative = ndimage.binary_erosion(
        ~np.logical_or.reduce(cleaned), iterations = radius, border_value = 1
    )

    # Detached pieces remain uncertain: removing them does not prove those pixels are background.
    negative &= ~np.logical_or.reduce([masks[k] & ~valid[k][0] for k in keys])

    # Start with ignored pixels (255), then fill confident background (0) and sidewalk (1).
    target = np.full(positive.shape, 255, dtype = np.uint8)
    target[negative] = 0
    target[positive] = 1
    # Recheck the final class IDs; erosion can break a narrow connection even in a previously connected mask.
    target, _ = campaign.prepare_target(target)
    main, info, ok = islands(target == 1)

    # Keep the final fragment counts for diagnosis even if the output does not pass.
    result.update(selected = list(keys), final_islands = info)

    if not ok:
        return result, target, "final corridor split or anchor/coverage failure"

    # Turn leftover detached positives into ignore pixels, not zero: removing a speck is not evidence that the surface underneath is background.
    target[(target == 1) & ~main] = 255

    # A connected mask can still flood the frame; require at least 3% known background.
    if (target == 0).mean() < 0.03:
        return result, target, "insufficient known background"

    # A passing candidate still needs visual review before it is treated as a reference.
    return result, target, "candidate_for_review"


# Importing the screening functions must not start the GPU proposal run.
if __name__ == "__main__":
    # Read the history root and a separate destination for this replay's raw masks.
    p = argparse.ArgumentParser(description = __doc__)
    p.add_argument("history", type = Path)
    p.add_argument("raw_output", type = Path)
    args = p.parse_args()

    # Require a new destination rather than overwrite proposals referenced by an earlier review.
    if args.raw_output.exists():
        p.error("Use a new private output directory")

    # The CLI collects proposals only; choose() is used by downstream offline screening.
    collect(args.history, args.raw_output)
