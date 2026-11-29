"""Trace the existing detector on the frozen deferred pilot. No ledger writes."""

import argparse
from collections import Counter
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
import shutil
import tempfile
from unittest.mock import patch

import cv2
import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import workspace

workspace.activate()
import run_single_corridor_campaign as campaign
from sample_deferred_frames import build


def geometry(fg):
    # A proposal score describes confidence, not whether the region is the near-camera path.
    # Geometry is evaluated separately.
    h, w = fg.shape
    # OpenCV groups touching nonzero pixels and returns a count, a component-ID grid, statistics and centroids.
    # Index 0 represents background.
    # Component IDs describe connected shapes, not semantic classes like sidewalk.
    _, lab, stats, _ = cv2.connectedComponentsWithStats(fg.astype("uint8"), connectivity = 8)
    ids, hits = np.unique(lab[int(0.9 * h) :, int(0.35 * w) : int(0.65 * w)], return_counts = True)
    anchors = [i for i, n in zip(ids, hits) if i and n > 0.003 * h * w]

    if len(anchors) != 1:
        return "No single near-camera anchor", None

    area = int(stats[anchors[0], cv2.CC_STAT_AREA])

    if not 0.15 <= area / fg.size <= 0.94:
        return "Anchored region outside 15-94% coverage", None

    return None, int(fg.sum()) - area


def replay(detector, photo, stem, out):
    rgb = np.asarray(photo)
    prompts, pair, final = [], {}, {}

    def overlay(mask, suffix):
        img = rgb.copy()
        img[mask] = 0.55 * img[mask] + 0.45 * np.array([0, 210, 150])
        name = f"{stem}-{suffix}.jpg"
        # Interpret the NumPy grid as image samples. A class-ID array containing 0 and 1 will look almost black when displayed as grayscale, even though those IDs are distinct and valid.
        Image.fromarray(img).save(out / name, quality = 92)
        return name

    select, compare, prepare = campaign.instance, campaign.filter_masks, campaign.prepare_target
    adapt = campaign.hf_outputs
    captured = {}

    def scoring_head(_module, _args, output):
        # Last decoder layer, before presence is folded into the detection logit.
        # Keep the candidate and presence signals separate for diagnosis.
        # An empty final result does not tell us which signal suppressed a proposal.
        captured["logits"] = output[-1, 0, :, 0].detach().clone()

    def capture_components(raw, joint):
        outputs = adapt(raw, joint)
        presence = raw["presence_logit_dec"].reshape(()).detach()
        scores = outputs.pred_logits[0].sigmoid()

        if not joint:
            scores = scores * presence.sigmoid()

        logits = captured.pop("logits")

        if logits.shape != scores.shape:
            raise ValueError("Unaligned SAM query logits")

        keep = scores > 0.4
        captured.update(
            scores = scores[keep].tolist(),
            candidate = logits[keep].float().tolist(),
            presence = float(presence),
        )
        return outputs

    def instance(masks, scores, threshold):
        # Preserve individual proposal identities: merging them at this point would hide which candidates competed for the anchored sidewalk.
        idx = len(prompts)
        info = dict(prompt = campaign.PROMPTS[idx], threshold = threshold, candidates = [])
        prompts.append(info)

        if scores != captured["scores"]:
            raise ValueError("Returned proposals differ from the diagnostic score order")

        eligible = []

        for n, (raw, score) in enumerate(zip(masks, scores)):
            fg = raw.reshape(raw.shape[-2:]).astype(bool)
            check, extra = geometry(fg)
            reason = (
                "Score below prompt threshold"
                if score < threshold
                else check
                or (
                    "Too many detached pixels"
                    if extra > 128 * fg.size / (1280 * 720)
                    else "Eligible for instance selection"
                )
            )

            if reason == "Eligible for instance selection":
                eligible.append((score, n, campaign.anchored(fg)))

            info["candidates"].append(
                dict(
                    score = score,
                    area = float(fg.mean()),
                    gate = reason,
                    candidate_logit = captured["candidate"][n],
                    presence_logit = captured["presence"],
                    detached = extra,
                    overlay = overlay(fg, f"{idx}-{n}"),
                )
            )

        picked, reason = select(masks, scores, threshold)
        info["decision"] = reason or "selected"
        eligible.sort(key = lambda item: -item[0])

        if eligible:
            _, best, region = eligible[0]
            info["selected"] = best + 1 if picked is not None else None

            # Report competing proposals with one-based viewer numbers and their overlap with the leading region.
            info["conflicts"] = [
                [best + 1, n + 1, overlap]
                for _, n, r in eligible[1:]
                if (overlap := campaign.iou(region, r)) < 0.90
            ]

        return picked, reason

    def filtered(*args):
        mask, detail = compare(*args)
        pair.update(detail)
        pair["overlay"] = overlay(mask == 1, "consensus")
        return mask, detail

    def prepared(*args):
        result = prepare(*args)
        labels = result[0]
        fg = labels == 1
        check, extra = geometry(fg)
        final.update(
            anchor = check,
            detached = extra,
            background = float((labels == 0).mean()),
            overlay = overlay(fg, "final"),
        )
        return result

    with ExitStack() as stack:
        stack.enter_context(detector.model.dot_prod_scoring.register_forward_hook(scoring_head))

        for key, fn in [
            ("hf_outputs", capture_components),
            ("instance", instance),
            ("filter_masks", filtered),
            ("prepare_target", prepared),
        ]:
            stack.enter_context(patch.object(campaign, key, fn))

        labels, reasons, _ = detector.predict(photo)

    if reasons == ["no_confident_anchored_instance"]:
        gates = sorted({c["gate"] for c in prompts[-1]["candidates"]})
        explanation = "; ".join(gates) or "No proposal above the 0.40 detector cutoff"
    elif reasons == ["invalid_final_corridor"]:
        explanation = "; ".join(
            x
            for x in [
                final["anchor"],
                "Detached final pixels" if final["detached"] else None,
                "Under 3% known background" if final["background"] < 0.03 else None,
            ]
            if x
        )
    elif reasons == ["competing_sidewalk_instances"]:
        explanation = "Two eligible regions disagree (instance IoU below 0.90)"
    else:
        explanation = "; ".join(r.replace("_", " ") for r in reasons) or "Passed on replay only"

    return dict(prompts = prompts, pair = pair, final = final, reasons = reasons, explanation = explanation)


def run(history, out):
    screen = history / "series5-df-screen"
    pilot = campaign.read_json(screen / "deferred-pass1-pilot.json")

    if pilot != build(history, pilot["seed"]) or len(pilot["sample"]) != 30:
        raise ValueError("Pilot no longer matches the frozen deferred records")

    policy = campaign.read_json(history / "strict-pass-10000/policy.json")["contract"]
    inventory = history / "series5-5CD-labeling/manifest.json"

    if campaign.sha256(inventory) != policy["inventory"]:
        raise ValueError("Source inventory changed")

    for name, digest in policy["code"].items():
        if campaign.sha256(campaign.workspace.source_path(name)) != digest:
            raise ValueError(f"Detector source changed: {name}")

    source = Path(campaign.read_json(inventory)["source"])

    if out.exists() or out.resolve().is_relative_to(screen.resolve()):
        raise ValueError("Use a new diagnostic directory outside screening")

    os.environ.update(HF_HUB_OFFLINE = "1", TRANSFORMERS_OFFLINE = "1")
    cv2.setNumThreads(1)
    detector = campaign.Detector()
    frames = []

    # Create an isolated directory for the lifetime of the context.
    # Files left inside are cleaned up at exit, so a result meant to survive must be moved or copied out first.
    with tempfile.TemporaryDirectory(dir = out.parent) as tmp:
        root = Path(tmp) / "viewer"
        root.mkdir()

        for i, row in enumerate(pilot["sample"], 1):
            image = campaign.safe_file(source, row["image"])

            if campaign.sha256(image) != row["id"]:
                raise ValueError("Photo identity changed")

            stem = f"{i:02d}"
            shutil.copyfile(image, root / (stem + ".jpg"))

            with Image.open(image) as im:
                record = replay(detector, im.convert("RGB"), stem, root)

            frames.append(
                dict(
                    **record,
                    id = row["id"],
                    original = stem + ".jpg",
                    name = row["image"],
                    original_reasons = row["reasons"],
                )
            )
            print(f"{i}/30: {record['explanation']}", flush = True)

        manifest = dict(
            stage = "diagnosis_only",
            pilot_sha256 = campaign.sha256(screen / "deferred-pass1-pilot.json"),
            identity = pilot["screening_identity"],
            runtime = detector.runtime,
            frames = frames,
        )
        campaign.write_json(root / "diagnostics.json", manifest)
        # Serialize Python values to JSON text.
        # This returns a string; writing bytes to a file or a socket is a separate operation.
        (root / "data.js").write_text("const frames=" + json.dumps(frames) + ";")
        shutil.copyfile(
            campaign.workspace.source_path("deferred-diagnostics.html"), root / "index.html"
        )
        root.rename(out)

    print(Counter(f["explanation"] for f in frames))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description = __doc__)
    parser.add_argument("history", type = Path)
    parser.add_argument("output", type = Path)
    args = parser.parse_args()
    run(args.history, args.output)
