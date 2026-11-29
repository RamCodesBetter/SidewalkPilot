"""Build one offline comparison from a reproducible sample of the frozen C/E test split."""

import argparse
import base64
import json
from pathlib import Path
import random
import re
import shutil
import sys
import tempfile

import numpy as np
from PIL import Image
import torch
import torch.nn.functional as F

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import workspace

workspace.activate()
from series_5_sidewalkpilot_trainer import ConvNeXtRecipe
from label_grounded_sam2 import digest_json, sha256, write_json
from mask_encoding import encode_labels
from prepare_reviewed_dataset import safe_file
from series_5_sidewalkpilot_trainer import SidewalkDataset, autocast, load_checkpoint


ASSETS = (
    "beta.html",
    "beta.js",
    "beta.css",
    "comparison.css",
    "model_metrics.js",
    "lucide.min.js",
    "LUCIDE-LICENSE.txt",
)


def mask_record(path, root, labels):
    # Store exact integer IDs with the metadata. Review colors can be regenerated, but cannot
    # reliably reconstruct unknown pixels from a blended overlay.
    return {
        "path": str(path.relative_to(root)),
        "sha256": sha256(path),
        "positive_pixels": int((labels == 1).sum()),
        "ignored_pixels": int((labels == 255).sum()),
        "rle": encode_labels(labels),
    }


def save_prediction_preview(root, relative_prediction, labels):
    # Class ID 1 is nearly black in an ordinary grayscale viewer. Create a visible preview
    # without changing the prediction used for metrics.
    preview = root / "predictions" / relative_prediction
    preview.parent.mkdir(parents = True, exist_ok = True)

    if labels.dtype != np.uint8 or labels.ndim != 2 or labels.max() > 1:
        raise ValueError("Expected a binary class-ID prediction, not a reference or preview")

    # Interpret the NumPy grid as image samples. A class-ID array containing 0 and 1 will look
    # almost black when displayed as grayscale, even though those IDs are distinct and valid.
    Image.fromarray(labels * np.uint8(255)).save(preview)


def sample_rows(data, seed, count, blocked = ()):
    # Use the frozen test identities for model comparison; choosing a different photo for each
    # model would confuse model error with scene difficulty.
    split_path, manifest_path = data / "split.json", data / "manifest.json"
    split = json.loads(split_path.read_text())
    # Parse JSON text into Python values: objects become dictionaries and arrays become lists. A
    # filename string inside the result is still just a string; parsing the manifest does not open
    # the referenced file.
    manifest = json.loads(manifest_path.read_text())

    if (
        manifest["schema"] != "sidewalkpilot-campaign10k-v1"
        or sha256(manifest_path) != split["manifest_sha256"]
    ):
        raise ValueError("Expected the bound campaign dataset and split")

    parts = split["partitions"]
    test = set(parts["test"])

    if (
        len(test) != 1000
        or len(parts["test"]) != 1000
        or test.intersection(parts["train"])
        or test.intersection(parts["validation"])
    ):
        raise ValueError("Wrong or overlapping test partition")

    rows = {r["id"]: r for r in manifest["records"]}
    # Construct a separate pseudorandom generator initialized from seed. Repeating its seed and
    # input order reproduces its choices without having to reset the process-wide random stream.
    rng = random.Random(seed)
    chosen = rng.sample(sorted(test), count)
    blocked = set(blocked)
    replacements = iter(
        rng.sample(sorted(test - blocked - set(chosen)), len(blocked.intersection(chosen)))
    )
    chosen = [next(replacements) if i in blocked else i for i in chosen]
    return [rows[i] for i in chosen], dict(
        manifest_sha256 = split["manifest_sha256"], split_sha256 = sha256(split_path)
    )


@torch.inference_mode()
def package(data, output, checkpoints, seed, count, device, df_split = None):
    if output.exists():
        raise FileExistsError(output)

    blocked = set()
    split_hashes = {}

    for name, path in checkpoints:
        if name in ("5.A", "5.B"):
            split_path = path.parent / "split.json"
            split_hashes[name] = sha256(split_path)
            parts = json.loads(split_path.read_text())["partitions"]
            blocked.update(parts["train"] + parts["validation"])

    rows, identity = sample_rows(data, seed, count, blocked)
    df_identity = None

    if any(name[2:3] in ("D", "F") for name, _ in checkpoints):
        if df_split is None:
            raise ValueError("D/F comparison requires the training run's frozen --df-split")

        split = json.loads(df_split.read_text())
        df_identity = dict(manifest_sha256 = split["manifest_sha256"], split_sha256 = sha256(df_split))
        old = json.loads((data / "split.json").read_text())["partitions"]
        parts = {k: set(split["partitions"][k]) for k in ("train", "validation", "test")}

        if (
            any(not set(old[k]) <= parts[k] for k in parts)
            or parts["test"] & parts["train"]
            or parts["test"] & parts["validation"]
            or parts["train"] & parts["validation"]
        ):
            raise ValueError("D/F split does not preserve the C/E partitions")

    frames = []
    manifest = dict(
        schema = "sidewalkpilot-model-lab-v1",
        partition = "test",
        count = count,
        population = 1000,
        seed = seed,
        data_identity = identity,
        models = {},
        frames = frames,
        reference_policy = "Original SAM 3 pseudo-labels. Ignore 255; never infer missing background.",
        prediction_policy = "Native-size bilinear logits then raw argmax; no filtering.",
    )
    torch.set_num_threads(4)
    torch.backends.cuda.matmul.allow_tf32 = torch.backends.cudnn.allow_tf32 = False
    output.parent.mkdir(parents = True, exist_ok = True)

    # Create an isolated directory for the lifetime of the context. Files left inside are cleaned
    # up at exit, so a result meant to survive must be moved or copied out first.
    with tempfile.TemporaryDirectory(dir = output.parent) as tmp:
        root = Path(tmp) / "viewer"

        for i, r in enumerate(rows, 1):
            image, mask = safe_file(data, r["image"]), safe_file(data, r["mask"])

            if sha256(image) != r["id"] or sha256(mask) != r["mask_sha256"]:
                raise ValueError("Input pair changed")

            photo, ref = root / "images" / image.name, root / "references" / f"{i:03}.png"

            for src, dest in [(image, photo), (mask, ref)]:
                dest.parent.mkdir(parents = True, exist_ok = True)
                shutil.copyfile(src, dest)

            with Image.open(ref) as im:
                labels = np.array(im)
                size = im.size

            with Image.open(photo) as im:
                if im.size != size or labels.ndim != 2 or not set(np.unique(labels)) <= {0, 1, 255}:
                    raise ValueError("Invalid reference")

            frames.append(
                dict(
                    id = r["id"],
                    source_sha256 = r["id"],
                    name = image.name,
                    size = size,
                    image = str(photo.relative_to(root)),
                    supervision = r["supervision"],
                    recording_run = r["recording_run"],
                    reference = mask_record(ref, root, labels),
                    predictions = {},
                )
            )

        for name, path in checkpoints:
            key = name.removeprefix("5.").lower()

            # Require the entire string to satisfy the pattern. A substring match would allow
            # trailing or leading text that does not belong to the expected identifier.
            if not re.fullmatch(r"5\.[A-F](?:[bs])?", name) or key in manifest["models"]:
                raise ValueError(f"Invalid or duplicate checkpoint label {name}")

            convnext = name[2] in "CDEF"
            expected = df_identity if name[2] in "DF" else identity
            model, state = load_checkpoint(
                path, model_definition = ConvNeXtRecipe if convnext else None
            )
            cfg = state["config"]

            if (
                name in split_hashes
                and state["data_identity"]["split_sha256"] != split_hashes[name]
            ):
                raise ValueError(f"Unexpected training split for {name}")

            if (
                cfg["smoke_only"]
                or cfg["model_name"] != name[:3]
                or (convnext and (state["data_identity"] != expected or path.stem != name))
            ):
                raise ValueError(f"Checkpoint identity mismatch: {path}")

            model.to(device).eval()
            size = [cfg["width"], cfg["height"]]
            dataset = SidewalkDataset(data, rows, size, original_targets = True)
            manifest["models"][key] = dict(
                name = name,
                epoch = state["epoch"],
                checkpoint_sha256 = sha256(path),
                input_size = size,
                precision = cfg["precision"],
                data_identity = state["data_identity"],
            )
            folder = root / "prediction-class-ids" / key
            folder.mkdir(parents = True)

            for i, f in enumerate(frames):
                x, y, _, _ = dataset[i]

                with autocast(device, cfg["precision"]):
                    scores = model(x.unsqueeze(0).to(device))["out"]

                if not torch.isfinite(scores).all():
                    raise ValueError("Nonfinite logits")

                labels = F.interpolate(
                    scores.float(), size = y.shape, mode = "bilinear", align_corners = False
                )
                labels = labels.argmax(1)[0].cpu().numpy().astype(np.uint8)
                dest = folder / f"{i + 1:03}.png"
                Image.fromarray(labels).save(dest)
                save_prediction_preview(
                    root, dest.relative_to(root / "prediction-class-ids"), labels
                )
                f["predictions"][key] = {
                    **mask_record(dest, root, labels),
                    "png_base64": base64.b64encode(dest.read_bytes()).decode("ascii"),
                }

            print(f"{name} epoch {state['epoch']}: {count} predictions", flush = True)

        manifest["package_id"] = digest_json(manifest)
        write_json(root / "manifest.json", manifest)
        (root / "data.js").write_text(
            # Serialize Python values to JSON text. This returns a string; writing bytes to a file
            # or a socket is a separate operation.
            "window.BETA_COMPARISON_DATA=" + json.dumps(manifest, separators = (",", ":")) + ";\n"
        )

        for name in ASSETS:
            shutil.copyfile(
                Path(__file__).parent / "assets" / name,
                root / ("index.html" if name == "beta.html" else name),
            )

        root.rename(output)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description = __doc__)
    p.add_argument("dataset", type = Path)
    p.add_argument("output", type = Path)
    p.add_argument(
        "--checkpoint", nargs = 2, action = "append", required = True, metavar = ("NAME", "PATH")
    )
    p.add_argument("--seed", type = int, default = 20261123)
    p.add_argument("--count", type = int, default = 50)
    p.add_argument("--df-split", type = Path)
    args = p.parse_args()
    package(
        args.dataset,
        args.output,
        [(n, Path(f)) for n, f in args.checkpoint],
        args.seed,
        args.count,
        torch.device("cuda"),
        args.df_split,
    )
