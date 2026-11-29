"""Repeat the frozen initial SAM screen on deferrals, without editing earlier ledgers."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess

import run_single_corridor_campaign as c


def initial(h):
    # Start from recorded deferrals. Replaying a successful photo would inflate the amount of
    # work without recovering another label.
    first, full = h / "strict-pass-10000", h / "series5-df-screen"
    policy = c.read_json(first / "policy.json")
    contract = policy["contract"]
    inv = h / "series5-5CD-labeling/manifest.json"
    prog = c.read_json(full / "progress.json")
    identity = c.digest_json(
        dict(screen = policy["identity"], inventory = contract["inventory"], version = 1)
    )

    if (
        c.digest_json(contract) != policy["identity"]
        or c.sha256(inv) != contract["inventory"]
        or prog["identity"] != identity
        or prog["unscreened"]
        or prog["state"] != "requires_repair"
    ):
        raise ValueError("Original inventory or policy mismatch")

    for name, digest in contract["code"].items():
        if c.sha256(c.workspace.source_path(name)) != digest:
            raise ValueError(f"Original detector changed: {name}")

    seen, deferred = set(), []

    for folder, key in [(first, policy["identity"]), (full, identity)]:
        for file in sorted((folder / "loops").glob("*.json")):
            batch = c.read_json(file)

            if batch["identity"] != key:
                raise ValueError("Mixed source receipts")

            for r in batch["records"]:
                if r["id"] in seen or r["status"] not in ("candidate", "deferred"):
                    raise ValueError("Duplicate or invalid source record")

                seen.add(r["id"])

                if r["status"] == "deferred":
                    deferred.append((r["id"], r["image"]))

    if (len(seen), len(deferred), len(seen) - len(deferred)) != (
        prog["unique"],
        prog["needs_repair"],
        prog["passed"],
    ):
        raise ValueError("Source counts disagree")

    return Path(c.read_json(inv)["source"]), identity, deferred, prog["passed"]


def run(h, mirror):
    out = h / "full-deferred-retries"
    out.mkdir(exist_ok = True)
    lock = (out / "worker.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    src, identity, queue, prior = initial(h)
    template = (
        Path(__file__).resolve().parents[1] / "review/assets/campaign-history.html"
    ).read_text()
    detector, number = None, 2

    while queue:
        folder = out / f"pass-{number:02d}"
        folder.mkdir(exist_ok = True)
        summary, next_queue, passed, done = [], [], 0, 0
        contract = c.digest_json([identity, number, [fid for fid, _ in queue]])

        def status(state):
            stamp = c.utc_now()
            info = dict(
                state = state,
                updated_utc = stamp,
                pass_number = number,
                queue = len(queue),
                attempted = done,
                remaining = len(queue) - done,
                new_passes = passed,
                deferred_again = len(next_queue),
                cumulative_unique_passes = prior + passed,
            )
            c.write_json(out / "progress.json", info)
            snapshot = dict(
                unique = len(queue),
                attempted = done,
                passed = passed,
                remaining = len(queue) - done,
                deferred = len(next_queue),
                state = state,
                updated_utc = stamp,
                rows = summary,
            )
            html = (
                template.replace("5.D / 5.F labeling history", f"Deferred replay / Pass {number}")
                .replace("Passed automatic checks", "New passes this pass")
                .replace('id="snapshot">null', 'id="snapshot">' + json.dumps(snapshot))
            )
            plain = "Batch  Attempted  Passed  Deferred  Pass total  Not yet retried\n"
            plain += "\n".join("  ".join(map(str, row)) for row in summary)

            for name, data in [("STATUS.html", html), ("STATUS.txt", plain)]:
                tmp = out / (name + ".tmp")
                tmp.write_text(data)
                tmp.replace(out / name)

            print(json.dumps(info), flush = True)

            if mirror:
                try:
                    subprocess.run(
                        [
                            "rsync",
                            "-a",
                            "-e",
                            "ssh -o BatchMode=yes -o ConnectTimeout=3",
                            str(out / "STATUS.html"),
                            str(out / "STATUS.txt"),
                            mirror,
                        ],
                        check = True,
                        timeout = 10,
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    print("Status mirror unavailable:", exc, flush = True)

        try:
            for offset in range(0, len(queue), 128):
                group = queue[offset : offset + 128]
                receipt = folder / f"{offset // 128 + 1:05d}.json"
                cached = receipt.exists()

                if cached:
                    batch = c.read_json(receipt)
                    rows = batch["records"]

                    if (
                        batch["identity"] != contract
                        or [(r["id"], r["image"]) for r in rows] != group
                    ):
                        raise ValueError("Resume queue mismatch")
                else:
                    if done == 0 or detector is None:
                        status("running")

                    if shutil.disk_usage(out).free < 20 * 1024**3:
                        raise OSError("Less than 20 GiB available")

                    if detector is None:
                        detector = c.Detector()

                    rows = []

                    for fid, image in group:
                        photo = c.safe_file(src, image)

                        if c.sha256(photo) != fid:
                            raise ValueError(f"Source changed: {fid}")

                        with c.Image.open(photo) as im:
                            mask, reasons, detail = detector.predict(im.convert("RGB"))

                        row = dict(
                            id = fid,
                            image = image,
                            status = "deferred",
                            reasons = reasons,
                            human_verified = False,
                        )

                        if mask is not None:
                            dest = out / "masks" / (fid + ".png")
                            dest.parent.mkdir(exist_ok = True)
                            tmp = dest.with_suffix(".tmp.png")

                            if not c.cv2.imwrite(
                                str(tmp), mask, [c.cv2.IMWRITE_PNG_COMPRESSION, 3]
                            ):
                                raise OSError(tmp)

                            tmp.replace(dest)
                            row.update(
                                status = "candidate",
                                candidates = str(dest.relative_to(out)),
                                mask_sha256 = c.sha256(dest),
                                **detail,
                            )

                        rows.append(row)

                    c.write_json(receipt, dict(identity = contract, records = rows))

                n = 0

                for r in rows:
                    if r["status"] == "deferred":
                        next_queue.append((r["id"], r["image"]))
                    elif r["status"] == "candidate":
                        if (
                            cached
                            and c.sha256(c.safe_file(out, r["candidates"])) != r["mask_sha256"]
                        ):
                            raise ValueError("Retry mask changed")
                        n += 1
                    else:
                        raise ValueError("Invalid retry status")

                passed += n
                done += len(rows)
                summary.append(
                    [len(summary) + 1, len(rows), n, len(rows) - n, passed, len(queue) - done]
                )

                if not cached:
                    status("running")

            state = (
                "all_passed" if not next_queue else "no_progress" if not passed else "pass_complete"
            )
            status(state)
            shutil.copyfile(out / "progress.json", folder / "summary.json")

            if state != "pass_complete":
                return

            queue, prior, number = next_queue, prior + passed, number + 1
        except BaseException:
            status("stopped")
            raise


if __name__ == "__main__":
    p = argparse.ArgumentParser(description = __doc__)
    p.add_argument("history", type = Path)
    p.add_argument("--mirror", help = "Optional rsync destination for aggregate viewer only")
    args = p.parse_args()
    os.environ.update(HF_HUB_OFFLINE = "1", TRANSFORMERS_OFFLINE = "1")
    c.cv2.setNumThreads(1)
    run(args.history.resolve(), args.mirror)
