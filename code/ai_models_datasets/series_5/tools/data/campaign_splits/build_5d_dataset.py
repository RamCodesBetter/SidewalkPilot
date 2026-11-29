"""Build the 5.D dataset and grouped split without moving any frozen C/E examples."""

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
import json
import os
from pathlib import Path
import random
from tempfile import TemporaryDirectory

from freeze_ce_partitions import read, digest, timestamp, phash


def build(history, output):
    old = history / "series5-ce-grouped/campaign-only-v1"
    split = read(old / "split.json")

    if digest(old / "manifest.json") != split["manifest_sha256"]:
        raise ValueError("Prior split manifest mismatch")

    # Index prior image IDs by partition. A frame already used for C/E testing must not reappear as new D training data.
    pinned = {i: k for k, ids in split["partitions"].items() for i in ids}
    first, full = history / "strict-pass-10000", history / "series5-df-screen"
    invpath = history / "series5-5CD-labeling/manifest.json"
    policy = read(first / "policy.json")

    if digest(invpath) != policy["contract"]["inventory"]:
        raise ValueError("Inventory mismatch")

    inv = read(invpath)
    source = Path(inv["source"])
    photos = {r["id"]: r for r in inv["frames"]}
    masks = {}

    for root, identity in [
        (first, policy["identity"]),
        (full, read(full / "progress.json")["identity"]),
    ]:
        for path in sorted((root / "loops").glob("*.json")):
            batch = read(path)
            assert batch["identity"] == identity

            for r in batch["records"]:
                if r["status"] == "candidate":
                    i = r["id"]
                    assert i not in masks and photos[i]["image"] == r["image"]
                    masks[i] = (root / r["candidates"], r["mask_sha256"])

    assert len(masks) == 23266 and len(pinned) == 10000 and pinned.keys() <= masks.keys()
    # Index times of all aliases, but only join previously admitted IDs.
    times = defaultdict(list)

    for i in masks:
        for a in photos[i]["aliases"]:
            times[a["recording_run"]].append((timestamp(a), i))

    for entries in times.values():
        entries.sort()

    parent, pin, bins, excluded = {}, {}, defaultdict(dict), {}

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in sorted(masks, key = lambda x: (x not in pinned, x)):
        row = photos[i]
        path = source / row["image"]
        h = phash(path)
        # At most four differing bits cannot change all five chunks.
        # Only images sharing a chunk need the full Hamming-distance check.
        keys = [(k, (h >> (13 * k)) & 8191) for k in range(5)]

        # Link hash-bin candidates only if their fingerprints differ in at most four bits.
        neighbors = {
            find(j) for key in keys for v, j in bins[key].items() if (v ^ h).bit_count() <= 4
        }

        for a in row["aliases"]:
            t = timestamp(a)
            entries = times[a["recording_run"]]
            neighbors.update(
                find(j)
                for _, j in entries[
                    # Find the first index where the search value could be inserted without breaking sorted order.
                    # It may point at a neighbor or the end rather than an exact match.
                    bisect_left(entries, (t - 0.5, "")) : bisect_right(entries, (t + 0.5, "z"))
                ]
                if j in parent
            )

        labels = {pin[j] for j in neighbors if pin[j]}

        if i in pinned:
            labels.add(pinned[i])

        if len(labels) > 1:
            # A new frame can resemble train AND test.
            # Dropping that bridge keeps both old assignments intact instead of leaking one scene across splits.
            if i in pinned:
                raise ValueError("Old split already crosses groups")

            excluded[i] = "would bridge frozen partitions"
            continue

        parent[i] = i
        pin[i] = next(iter(labels), None)

        for j in neighbors:
            parent[j] = i

        for key in keys:
            bins[key][h] = i

    groups = defaultdict(list)

    for i in parent:
        groups[find(i)].append(i)

    assigned = {k: [] for k in ("train", "validation", "test")}
    free = []

    for g, ids in groups.items():
        if pin[g]:
            assigned[pin[g]].extend(ids)
        else:
            free.append(g)

    print(
        "Frozen-group minimums:",
        {k: len(v) for k, v in assigned.items()},
        "bridge exclusions:",
        len(excluded),
        "free groups:",
        len(free),
        flush = True,
    )
    # Construct a separate pseudorandom generator initialized from 20261122.
    # Repeating its seed and input order reproduces its choices without having to reset the process-wide random stream.
    random.Random(20261122).shuffle(free)
    n = len(parent)
    target = round(n * 0.1)

    # Use whole free groups to fill validation and test exactly where possible.
    for part in ("validation", "test"):
        need = target - len(assigned[part])

        if need < 0:
            # Keep all old examples; only remove excess NEW pinned neighbors.
            removable = sorted(set(assigned[part]) - set(pinned))[:-need]
            assert len(removable) == -need
            excluded.update(dict.fromkeys(removable, "held-out group exceeds quota"))
            assigned[part] = sorted(set(assigned[part]) - set(removable))
            continue

        back = {0: None}

        for g in free:
            if need in back:
                break
            for s in list(back):
                z = s + len(groups[g])
                if z <= need and z not in back:
                    back[z] = (s, g)

        if need not in back:
            raise ValueError(f"Cannot fill {part} without breaking groups")

        chosen = set()

        while need:
            need, g = back[need]
            chosen.add(g)
            assigned[part].extend(groups[g])

        free = [g for g in free if g not in chosen]

    for g in free:
        assigned["train"].extend(groups[g])

    counts = {k: len(v) for k, v in assigned.items()}

    if counts["validation"] != round(sum(counts.values()) * 0.1):
        raise ValueError(f"Cannot preserve 80/10/10 at these counts: {counts}")

    refs = {k: {find(i) for i in ids} for k, ids in assigned.items()}
    assert all(
        not refs[a] & refs[b]
        for a, b in [("train", "validation"), ("train", "test"), ("validation", "test")]
    )
    assert all(set(ids) <= set(assigned[k]) for k, ids in split["partitions"].items())

    if output.exists():
        raise FileExistsError(output)

    output.parent.mkdir(parents = True, exist_ok = True)

    with TemporaryDirectory(dir = output.parent) as t:
        d = Path(t) / "data"

        for name in ["images", "masks"]:
            (d / name).mkdir(parents = True)

        records = []

        for ids in assigned.values():
            ids.sort()
            for i in ids:
                r = photos[i]
                mask, mhash = masks[i]
                im = "images/" + Path(r["image"]).name
                mk = "masks/" + i + ".png"

                # Both links share the source bytes; treat this dataset as read-only.
                # The hashes protect the photo/mask pairing independently of its name.
                if digest(source / r["image"]) != i or digest(mask) != mhash:
                    raise ValueError("Pair changed")

                os.link(source / r["image"], d / im)
                os.link(mask, d / mk)
                records.append(
                    dict(
                        id = i,
                        image = im,
                        mask = mk,
                        mask_sha256 = mhash,
                        group = find(i),
                        recording_run = r["recording_run"],
                        supervision = "pseudo-binary",
                    )
                )

        def save(name, data):
            # Serialize Python values to JSON text.
            # This returns a string; writing bytes to a file or a socket is a separate operation.
            (d / name).write_text(json.dumps(data, indent = 2) + "\n")

        save(
            "manifest.json",
            dict(
                schema = "sidewalkpilot-expanded-campaign-v1",
                accepted_pseudo = len(records),
                prior_split_sha256 = digest(old / "split.json"),
                records = records,
                excluded = excluded,
            ),
        )
        save(
            "split.json",
            dict(
                partitions = assigned,
                manifest_sha256 = digest(d / "manifest.json"),
                counts = counts,
                seed = 20261122,
                policy = "C/E partitions pinned; <=0.5s same run or pHash Hamming <=4; conflicting additions excluded",
            ),
        )
        d.rename(output)

    print(counts, Counter(excluded.values()), flush = True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description = __doc__)
    p.add_argument("history", type = Path)
    p.add_argument("output", type = Path)
    a = p.parse_args()
    build(a.history.resolve(), a.output.resolve())
