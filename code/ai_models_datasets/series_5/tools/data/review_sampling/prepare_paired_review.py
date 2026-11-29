#!/usr/bin/env python3
"""Freeze a new, review-disjoint sample and a private balanced A/B assignment."""

import sys as _sys
from pathlib import Path as _Path

# Register the Series 5 tool directories before importing the shared labeling helpers.
_sys.path.insert(0, str(_Path(__file__).resolve().parents[2]))
import workspace as _workspace

_workspace.activate()

import argparse
from bisect import bisect_left, insort
from collections import Counter, defaultdict
from datetime import datetime
import json
from pathlib import Path
import random
import re
import subprocess

import numpy as np
from PIL import Image

from label_grounded_sam2 import DEFAULT_SOURCE, digest_json, sha256, utc_now, write_json

# Recognize source filenames inside older exports; reject neighbors by seconds or differing hash bits.
IMAGE_PATTERN = re.compile(r"\d{4}_\d{2}_\d{2}_run_\d+__photo_\d{8}_\d{6}_\d{6}\.jpg")
GUARD_SECONDS = 5.0
HASH_DISTANCE = 4


def timestamp(name):
    # Use the capture time encoded in the filename, not the file's last modification time.
    return datetime.strptime(
        name.split("__photo_", 1)[1].removesuffix(".jpg"), "%Y%m%d_%H%M%S_%f"
    ).timestamp()


def near_time(value, ordered, gap = GUARD_SECONDS):
    # A different filename can still describe almost the same view a fraction of a second later.
    # Check neighbors in time as well as exact identity.
    index = bisect_left(ordered, value)
    return any(abs(value - ordered[i]) <= gap for i in (index - 1, index) if 0 <= i < len(ordered))


def dhash(image):
    # Compare image structure as well as capture time.
    # Re-encoding a near-identical view can change its file checksum.
    pixels = np.asarray(image.convert("L").resize((9, 8), Image.Resampling.LANCZOS))
    return int.from_bytes(np.packbits(pixels[:, 1:] > pixels[:, :-1]).tobytes(), "big")


def image_names(value):
    # Exports may embed source names in free text, object keys, or nested review records.
    if isinstance(value, str):
        yield from IMAGE_PATTERN.findall(value)
    elif isinstance(value, dict):
        # Some exports key their annotations by filename instead of storing an image field.
        for key, item in value.items():
            yield from image_names(key)
            yield from image_names(item)
    elif isinstance(value, list):
        # Traverse every review entry, even if the list mixes strings and objects.
        for item in value:
            yield from image_names(item)


def quotas(groups, count):
    # Integer division gives each run its proportional allocation rounded down.
    total = sum(map(len, groups.values()))
    result = {run: count * len(items) // total for run, items in groups.items()}
    # Rank the discarded remainders; alphabetical run order resolves exact ties.
    order = sorted(groups, key = lambda r: (-(count * len(groups[r]) % total), r))

    # Give one extra place to each top remainder until the quotas sum to the requested count.
    for run in order[: count - sum(result.values())]:
        result[run] += 1

    return result


def validate_selection(path):
    # Check the export's schema tag before relying on any of its manifest fields.
    selection = json.loads(path.read_text())
    if selection.get("kind") != "paired-class1-review-selection-v1":
        raise ValueError("Not a paired review selection")

    # Rebuild the current inventory; checking selected names alone would miss a changed source pool.
    source = Path(selection["source"])
    names = sorted(p.name for p in source.glob("*.jpg"))
    selected = selection["images"]

    # Both identities and order matter: private A/B assignments are indexed by pair number.
    if (
        len(selected) != 200
        or len(set(selected)) != 200
        or not set(selected).issubset(names)
        or digest_json(names) != selection["source_names_sha256"]
        or sha256(source / "labels.json") != selection["steering_labels_sha256"]
        or [f["image"] for f in selection["frames"]] != selected
    ):
        raise ValueError("Changed source pool or invalid selection")

    # A replaced JPEG may retain its filename, so check the bytes of each selected photo too.
    for frame in selection["frames"]:
        if sha256(source / frame["image"]) != frame["source_sha256"]:
            raise ValueError("Selected source image changed")

    return selection


def main():
    # The seed controls review order; the history and Mac identify prior exposures to exclude.
    parser = argparse.ArgumentParser(description = __doc__)
    parser.add_argument("--source", type = Path, default = DEFAULT_SOURCE)
    parser.add_argument("--history", type = Path, default = Path.home() / "sidewalkpilot-labels")
    parser.add_argument("--output", type = Path, required = True)
    parser.add_argument("--seed", type = int, default = 20261027)
    parser.add_argument("--mac-host", required = True)
    args = parser.parse_args()

    # Overwriting a published selection could detach an existing review from its assignments.
    if args.output.exists():
        raise ValueError("Selection output already exists")

    # Use absolute roots so saved provenance does not depend on the reviewer's working directory.
    source, history = args.source.resolve(), args.history.resolve()
    names = sorted(p.name for p in source.glob("*.jpg"))

    # A missing or extra steering entry means the directory is not the expected labeled pool.
    if set(names) != set(json.loads((source / "labels.json").read_text())):
        raise ValueError("Steering labels and JPEG filenames differ")

    # Only prior manifests/review exports, not dependency trees or the full source labels.
    paths = set()

    # Older experiments stored manifests at different directory depths.
    for pattern in (
        "*/manifest.json",
        "*/selection.json",
        "*/*/selection.json",
        "*/*/manifest.json",
        "*/*review*.json",
        "*/*corrections*.json",
    ):
        paths.update(history.glob(pattern))

    # Track both excluded filenames and which export supplied evidence of prior exposure.
    excluded, provenance = set(), {}

    # Only names that also exist in the current source can disqualify a frame.
    for path in sorted(paths):
        data = json.loads(path.read_text())
        found = set(image_names(data)) & set(names)

        # Hash contributing exports so later edits to review history can be detected.
        if found:
            excluded.update(found)
            provenance[str(path)] = {"sha256": sha256(path), "source_images": len(found)}

    # The original Mac pilot predates the review manifests; include its local overlay filenames.
    listing = subprocess.check_output(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=8",
            args.mac_host,
            "ls /Users/ramsabavat/Downloads/sidewalk_label_test",
        ],
        text = True,
    )
    # Strip overlay-specific suffixes and match the captured source names against this dataset.
    mac_images = {
        match + ".jpg"
        for match in re.findall(r"(\d{4}_\d{2}_\d{2}_run_\d+__photo_\d{8}_\d{6}_\d{6})", listing)
    } & set(names)

    # Fewer than ten matches suggests an incomplete listing, not ten unseen frames.
    if len(mac_images) < 10:
        raise ValueError("Expected at least the ten previous Mac pilot images")

    # Combine pilot and export evidence; a frame can appear in both.
    excluded.update(mac_images)

    # Refuse an unexpectedly small history rather than sample previously seen frames.
    if len(excluded) < 200:
        raise ValueError("Prior review inventory unexpectedly small")

    # Index by recording: temporal neighbors are meaningful within one drive, not across drives.
    groups, old_times = defaultdict(list), defaultdict(list)

    # The filename prefix before the double underscore identifies a recording.
    for name in names:
        groups[name.split("__", 1)[0]].append(name)

    # Keep excluded times sorted for binary search in near_time.
    for name in excluded:
        insort(old_times[name.split("__", 1)[0]], timestamp(name))

    # Seed the visual duplicate check with the actual pixels of all previously reviewed photos.
    previous_hashes = []
    for name in sorted(excluded):
        with Image.open(source / name) as image:
            previous_hashes.append(dhash(image))

    # Allocate the 200 places in proportion to each recording's original frame count.
    limits = quotas(groups, 200)

    # Reuse this seeded generator for candidate order, review order, and blinded A/B sides.
    rng = random.Random(args.seed)

    # Each accepted frame joins the old visual hashes so later runs cannot repeat it either.
    chosen, hashes, rejected = [], list(previous_hashes), Counter()

    # Keep the first-pass pools and selected timestamps for redistributing unfilled quotas.
    available, chosen_times, shortages = {}, {}, {}

    # Visit runs in a stable order: changing their order changes which run gets a visual duplicate.
    for run, items in sorted(groups.items()):
        # Drop previously reviewed filenames and their close temporal neighbors in this drive.
        candidates = [
            name
            for name in items
            if name not in excluded and not near_time(timestamp(name), old_times[run])
        ]

        # Report how many frames survived the time guard, before checking visual similarity.
        print(
            json.dumps({"run": run, "time_eligible": len(candidates), "quota": limits[run]}),
            flush = True,
        )

        # Shuffle in place so earlier photos do not get first choice; retain that order for backfill.
        rng.shuffle(candidates)
        available[run] = candidates

        # Time guards apply within a recording; start a fresh sorted timeline for this drive.
        times, selected = [], []

        # Fill this drive's quota using the first eligible frames in its seeded order.
        for name in candidates:
            # Leave remaining candidates available to cover a shortage in a different recording.
            if len(selected) == limits[run]:
                break

            # A candidate far from the old reviews can still be too close to a newly chosen frame.
            value = timestamp(name)
            if near_time(value, times):
                rejected["within_new_sample_time_guard"] += 1
                continue

            # Compare scene structure across drives; filenames and timestamps cannot catch re-encodes.
            with Image.open(source / name) as image:
                descriptor, size = dhash(image), list(image.size)

            # XOR marks differing hash bits. A small count means the two views look too similar.
            if any((descriptor ^ old).bit_count() <= HASH_DISTANCE for old in hashes):
                rejected["perceptual_near_duplicate"] += 1
                continue

            # Freeze the original file identity and dimensions so the reviewer can verify its input.
            selected.append(
                {
                    "image": name,
                    "source_sha256": sha256(source / name),
                    "size": size,
                    "dhash64": f"{descriptor:016x}",
                }
            )

            # Protect subsequent selections immediately. near_time relies on times staying sorted.
            hashes.append(descriptor)
            insort(times, value)

        # Record the deficit instead of relaxing the guards to meet the quota.
        if len(selected) != limits[run]:
            shortages[run] = limits[run] - len(selected)

        # Carry this drive's accepted records and timeline into the backfill pass.
        chosen.extend(selected)
        chosen_times[run] = times

    # Preserve duplicate guards; redistribute exhausted-run slots, not near-duplicates.
    chosen_names = {f["image"] for f in chosen}

    # Offer spare places to larger drives first; run name breaks equal-size ties reproducibly.
    for run in sorted(groups, key = lambda r: (-len(groups[r]), r)):
        # Reuse the original eligible pool; do not reintroduce frames excluded before shuffling.
        for name in available[run]:
            # An extra eligible frame is unnecessary once the full review set is filled.
            if len(chosen) == 200:
                break

            # Skip a repeat selection or a time neighbor of any already chosen frame in this drive.
            if name in chosen_names or near_time(timestamp(name), chosen_times[run]):
                continue

            # Use the same visual descriptor and distance limit as in the quota pass.
            with Image.open(source / name) as image:
                descriptor, size = dhash(image), list(image.size)

            # Compare with old reviews and both passes' accepted frames, not just this drive.
            if any((descriptor ^ old).bit_count() <= HASH_DISTANCE for old in hashes):
                continue

            # Backfilled frames carry the same provenance fields as the first-pass selections.
            chosen.append(
                {
                    "image": name,
                    "source_sha256": sha256(source / name),
                    "size": size,
                    "dhash64": f"{descriptor:016x}",
                }
            )

            # Reserve the name, visual fingerprint, and time before considering the next frame.
            chosen_names.add(name)
            hashes.append(descriptor)
            insort(chosen_times[run], timestamp(name))

    # Fail before publishing any files if the review count and duplicate guards cannot both hold.
    if len(chosen) != 200:
        raise ValueError("Cannot fill 200 without relaxing duplicate guards")

    # Mix runs in the displayed order rather than presenting one whole recording at a time.
    rng.shuffle(chosen)

    # Keep an exclusion ledger so the selection records which earlier reviews it avoided.
    args.output.mkdir(parents = True)
    exclusions = {
        "created_utc": utc_now(),
        "images": sorted(excluded),
        "prior_records": provenance,
        "mac_images": sorted(mac_images),
        "mac_listing": listing,
    }
    write_json(args.output / "exclusions.json", exclusions)
    # Bind the chosen order to this source inventory, sampler version, and duplicate policy.
    selection = {
        "kind": "paired-class1-review-selection-v1",
        "created_utc": utc_now(),
        "source": str(source),
        "source_count": len(names),
        "source_names_sha256": digest_json(names),
        "steering_labels_sha256": sha256(source / "labels.json"),
        "seed": args.seed,
        "images": [f["image"] for f in chosen],
        "frames": chosen,
        "sample_runs": dict(Counter(f["image"].split("__", 1)[0] for f in chosen)),
        "original_quotas": limits,
        "exhausted_run_shortages": shortages,
        "prior_images_excluded": len(excluded),
        "guard_seconds": GUARD_SECONDS,
        "dhash64_max_excluded_distance": HASH_DISTANCE,
        "rejections": dict(rejected),
        "exclusions_sha256": sha256(args.output / "exclusions.json"),
        "runner_sha256": sha256(Path(__file__)),
        "sampling": "Proportional original-run quotas; seeded candidate permutation; temporal/dHash rejection. Exhausted-run slots go to eligible runs in descending source size, with the same guards. Shuffled review order.",
        "limits": "A fresh, duplicate-reduced development review, not an IID dataset accuracy estimate. Perceptual/time guards cannot exclude all semantically similar scenes.",
    }
    write_json(args.output / "selection.json", selection)
    # Exactly half the pairs put SAM 3 on side A. Keep the assignment out of the public selection.
    sides = [False] * 100 + [True] * 100
    rng.shuffle(sides)

    # Pair numbers refer to the shuffled review order; the private map reveals which model occupied each side.
    mapping = {
        f"pair-{i:03d}": {
            "image": f["image"],
            "A": "sam3" if swap else "gsam2",
            "B": "gsam2" if swap else "sam3",
        }
        for i, (f, swap) in enumerate(zip(chosen, sides), 1)
    }
    # Pin this private mapping to one selection file so it cannot silently decode another review.
    write_json(
        args.output / "private-assignment.json",
        {"selection_sha256": sha256(args.output / "selection.json"), "pairs": mapping},
    )
    # Summarize actual run representation and shortages for the operator after all files are written.
    print(
        json.dumps(
            {
                "sample_runs": selection["sample_runs"],
                "excluded": len(excluded),
                "rejections": dict(rejected),
                "redistributed": shortages,
            },
            indent = 2,
        )
    )


# Imports may validate a saved selection without starting a new review or contacting the Mac.
if __name__ == "__main__":
    main()
