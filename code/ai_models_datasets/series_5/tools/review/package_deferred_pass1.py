"""Package blind pilot results and student review side by side; never promote labels."""

import argparse
import json
from pathlib import Path
import shutil
import sys
import tempfile

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import workspace

workspace.activate()
import run_single_corridor_campaign as c
from screen_deferred_proposals import PREFIX, choose, islands


def package(h, raw, out):
    previous = h / "deferred-pass1-diagnostics"
    frames = c.read_json(raw / "manifest.json")["frames"]
    diag = c.read_json(previous / "diagnostics.json")["frames"]
    reviews = c.read_json(previous / "student-visual-review.json")["records"]

    if len(frames) != 30 or len({f["id"] for f in frames}) != 30 or out.exists():
        raise ValueError("Expected a new bundle for exactly 30 unique photos")

    with tempfile.TemporaryDirectory(dir = out.parent) as tmp:
        root = Path(tmp) / "viewer"
        root.mkdir()
        report = []

        for i, (f, d, r) in enumerate(zip(frames, diag, reviews, strict = True), 1):
            if not f["id"] == d["id"] == r["image_id"] or c.sha256(Path(f["photo"])) != f["id"]:
                raise ValueError("Review/photo identity mismatch")

            masks = {p["key"]: np.asarray(Image.open(raw / p["mask"])) == 1 for p in f["proposals"]}
            rgb = np.asarray(Image.open(f["photo"]).convert("RGB"))

            def overlay(key, mask):
                # Use a display copy for the colored highlight. The PNG of class IDs must remain
                # distinct from a JPEG meant for a human to inspect.
                image = rgb.copy()
                image[mask] = 0.55 * image[mask] + 0.45 * np.array([0, 210, 150])
                name = f"{i:02}-{key}.jpg"
                Image.fromarray(image).save(root / name, quality = 92)
                return name

            result, target, decision = choose(f["proposals"], masks)
            saved = {}

            # Verify proposal numbering on every prompt seen in the previous replay.
            for p in f["proposals"]:
                key = p["key"]
                j = p["prompt"]
                n = int(key[len(PREFIX[j]) :]) - 1
                name = overlay(key, masks[key])
                saved[key] = name

                if j < len(d["prompts"]):
                    old = d["prompts"][j]["candidates"][n]
                    if old["score"] != p["score"] or c.sha256(root / name) != c.sha256(
                        previous / old["overlay"]
                    ):
                        raise ValueError("Reviewed proposal changed: " + key)

            orig = f"{i:02}.jpg"
            shutil.copyfile(f["photo"], root / orig)
            before = (
                d["final"].get("overlay")
                or d["pair"].get("overlay")
                or (d["prompts"][-1]["candidates"] or [{}])[0].get("overlay")
            )

            if before:
                shutil.copyfile(previous / before, root / f"{i:02}-previous.jpg")

            after = None

            if target is not None:
                after = overlay("combined", target == 1)
                Image.fromarray(target).save(root / f"{i:02}-draft.png")

            special = None

            if i == 8:
                special = overlay("CS4-minus-CS5", masks["CS4"] & ~masks["CS5"])

            if i == 10:
                main, info, auto = islands(masks["CS1"])
                special = overlay("CS1-reviewed-cleanup", main)
                result["reviewed_cleanup"] = dict(**info, general_rule_allows = auto)

            selected = set(result.get("selected", []))
            picks = set(r["proposals"])
            audit = (
                "same proposal(s)"
                if picks and selected and selected <= picks
                else "partial proposal match"
                if picks & selected
                else "no proposal match"
            )
            auto = decision == "candidate_for_review"
            outcome = (
                "still_uncertain"
                if r["review_status"] == "uncertain"
                else "needs_targeted_repair"
                if r["review_status"] == "needs_fix"
                else "candidate_for_review"
                if auto and (picks & selected)
                else "still_uncertain"
            )
            report.append(
                dict(
                    image = i,
                    id = f["id"],
                    original = orig,
                    original_reasons = d["reasons"],
                    before = f"{i:02}-previous.jpg" if before else None,
                    after = after,
                    special = special,
                    automatic = decision,
                    outcome = outcome,
                    audit = audit,
                    student_status = r["review_status"],
                    picks = r["proposals"],
                    student_note = r["note"],
                    overlays = saved,
                    **result,
                )
            )
            print(i, decision, result.get("selected"), audit, outcome, flush = True)

        obj = dict(
            scope = "Frozen 30 only. No promotions. Automatic result precedes review-based disposition.",
            raw_manifest_sha256 = c.sha256(raw / "manifest.json"),
            review_sha256 = c.sha256(previous / "student-visual-review.json"),
            rows = report,
        )
        c.write_json(root / "report.json", obj)
        (root / "data.js").write_text("const rows=" + json.dumps(report) + ";")
        shutil.copyfile(workspace.source_path("deferred-pass1-pilot.html"), root / "index.html")
        root.rename(out)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description = __doc__)

    for k in ("history", "raw", "output"):
        parser.add_argument(k, type = Path)

    a = parser.parse_args()
    package(a.history, a.raw, a.output)
