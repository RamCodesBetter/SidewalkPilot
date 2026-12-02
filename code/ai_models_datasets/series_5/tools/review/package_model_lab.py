"""Build an offline comparison from a held-out split or a run-balanced inventory sample."""
import argparse
import base64
from collections import Counter, defaultdict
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
from freeze_ce_partitions import phash, timestamp
from prepare_reviewed_dataset import safe_file
from series_5_sidewalkpilot_trainer import MEAN, STD, TVF, autocast, load_checkpoint


ASSETS = ("beta.html", "beta.js", "beta.css", "comparison.css", "model_metrics.js",
          "lucide.min.js", "LUCIDE-LICENSE.txt")


def mask_record(path, root, labels):
    return {"path": str(path.relative_to(root)), "sha256": sha256(path),
            "positive_pixels": int((labels == 1).sum()),
            "ignored_pixels": int((labels == 255).sum()), "rle": encode_labels(labels)}


def save_prediction_preview(root, relative_prediction, labels):
    preview = root / "predictions" / relative_prediction
    preview.parent.mkdir(parents=True, exist_ok=True)
    if labels.dtype != np.uint8 or labels.ndim != 2 or labels.max() > 1:
        raise ValueError("Expected a binary class-ID prediction, not a reference or preview")
    Image.fromarray(labels * np.uint8(255)).save(preview)


def sample_rows(data, seed, count, blocked=()):
    split_path, manifest_path = data / "split.json", data / "manifest.json"
    split = json.loads(split_path.read_text())
    manifest = json.loads(manifest_path.read_text())
    if manifest["schema"] != "sidewalkpilot-campaign10k-v1" or sha256(manifest_path) != split["manifest_sha256"]:
        raise ValueError("Expected the bound campaign dataset and split")
    parts = split["partitions"]
    test = set(parts["test"])
    if len(test) != 1000 or len(parts["test"]) != 1000 or test.intersection(parts["train"]) or test.intersection(parts["validation"]):
        raise ValueError("Wrong or overlapping test partition")
    rows = {r["id"]: r for r in manifest["records"]}
    rng = random.Random(seed)
    chosen = rng.sample(sorted(test), count)
    blocked = set(blocked)
    replacements = iter(rng.sample(sorted(test - blocked - set(chosen)), len(blocked.intersection(chosen))))
    chosen = [next(replacements) if i in blocked else i for i in chosen]
    return [rows[i] for i in chosen], dict(manifest_sha256=split["manifest_sha256"], split_sha256=sha256(split_path))


def choose_diverse(rows, source, seed, count, retained=()):
    """Assign equal drive quotas, then take a visually distinct photo per time bin."""
    rng = random.Random(seed)
    pools = defaultdict(list)
    for row in rows:
        pools[row["recording_run"]].append((timestamp(row), row))
    kept_ids = {r["id"] for r in retained}
    retained_counts = Counter(r["recording_run"] for r in retained)
    bins = {}
    for n, (run, pool) in enumerate(sorted(pools.items())):
        quota = count // len(pools) + int(n < count % len(pools)) - retained_counts[run]
        pool = [(t, r) for t, r in pool if r["id"] not in kept_ids]
        if not 0 <= quota <= len(pool):
            raise ValueError(f"Cannot meet the requested quota for {run}")
        pool.sort(key=lambda x: (x[0], x[1]["id"]))
        bins[run] = [pool[j*len(pool)//quota:(j+1)*len(pool)//quota] for j in range(quota)]
    selected, hashes, times = list(retained), [], defaultdict(list)
    for row in retained:
        hashes.append(phash(safe_file(source, row["image"])))
        times[row["recording_run"]].append(timestamp(row))
    for j in range(max(map(len, bins.values()))):
        for run, strata in sorted(bins.items()):
            if j >= len(strata):
                continue
            candidates = strata[j].copy()
            rng.shuffle(candidates)
            best, score = None, -1
            for k, (t, row) in enumerate(candidates):
                if min((abs(t-u) for u in times[run]), default=float("inf")) < 3:
                    continue
                h = phash(safe_file(source, row["image"]))
                dh = min(((h ^ v).bit_count() for v in hashes), default=64)
                if dh >= 8 and dh > score:
                    best, score = (row, t, h), dh
                if k >= 15 and best is not None:
                    break
            if best is None:
                raise ValueError(f"No distinct candidate for {run}, time bin {j+1}")
            row, t, h = best
            selected.append(row)
            hashes.append(h)
            times[run].append(t)
    return selected


@torch.inference_mode()
def package(data, output, checkpoints, seed, count, device, df_split=None, reference_dataset=None, exclude_viewer=None, inventory=None, extend_viewer=None):
    if output.exists():
        raise FileExistsError(output)
    blocked = set()
    split_hashes = {}
    memberships = {}
    for name, path in checkpoints:
        if name in ("5.A", "5.B"):
            split_path = path.parent / "split.json"
            split_hashes[name] = sha256(split_path)
            parts = json.loads(split_path.read_text())["partitions"]
            memberships[name] = parts
            blocked.update(parts["train"] + parts["validation"])
    rows, identity = sample_rows(data, seed, 0 if inventory else count, blocked)
    df_identity = None
    if inventory or any(name[2:3] in ("D", "F") for name, _ in checkpoints):
        if df_split is None:
            raise ValueError("D/F comparison requires the training run's frozen --df-split")
        split = json.loads(df_split.read_text())
        df_identity = dict(manifest_sha256=split["manifest_sha256"], split_sha256=sha256(df_split))
        old = json.loads((data / "split.json").read_text())["partitions"]
        parts = {k:set(split["partitions"][k]) for k in ("train","validation","test")}
        if (any(not set(old[k]) <= parts[k] for k in parts) or parts["test"] & parts["train"]
                or parts["test"] & parts["validation"] or parts["train"] & parts["validation"]):
            raise ValueError("D/F split does not preserve the C/E partitions")
    population, selection = 1000, None
    prior = json.loads(extend_viewer.read_text()) if extend_viewer else None
    source, mask_root = data, data
    if inventory:
        expanded_path = reference_dataset / "manifest.json"
        if sha256(expanded_path) != df_identity["manifest_sha256"]:
            raise ValueError("Expanded photos do not match the checkpoint split")
        expanded = json.loads(expanded_path.read_text())
        if (expanded["schema"] != "sidewalkpilot-expanded-campaign-v1" or
                expanded["prior_split_sha256"] != identity["split_sha256"]):
            raise ValueError("Expanded dataset is not derived from the bound C/E split")
        inv = json.loads(inventory.read_text())
        source, mask_root = Path(inv["source"]), reference_dataset
        population = len(inv["frames"])
        if inv["schema"] != "sidewalkpilot-labeling-campaign-v1" or len({r["id"] for r in inv["frames"]}) != population:
            raise ValueError("Expected a deduplicated source inventory")
        previous = {f["id"] for f in json.loads(exclude_viewer.read_text())["frames"]} if exclude_viewer else set()
        pool = [r for r in inv["frames"] if r["id"] not in previous]
        retained = []
        if prior is not None:
            if (digest_json({k:v for k,v in prior.items() if k != "package_id"}) != prior["package_id"]
                    or prior["selection"]["inventory_sha256"] != sha256(inventory)
                    or count < prior["count"]):
                raise ValueError("Extension requires the same inventory and cannot remove existing photos")
            by_id = {r["id"]: r for r in pool}
            retained = [by_id[f["id"]] for f in prior["frames"]]
        rows = choose_diverse(pool, source, seed, count, retained)
        known = {r["id"]: r for r in expanded["records"]}
        for r in rows:
            if r["id"] in known:
                for k in ("mask", "mask_sha256", "supervision"):
                    r[k] = known[r["id"]][k]
        memberships.update({"5.C/E":old, "5.D":parts})
        if any(name.startswith("5.F") for name, _ in checkpoints):
            memberships["5.F"] = parts
        memberships = {m:{i:p for p,ids in split_parts.items() for i in ids} for m,split_parts in memberships.items()}
        selection = dict(policy="Equal quotas by drive; one per chronological bin; >=3 seconds apart in a drive; >=8 pHash bits apart. Visual inspection, not a test ranking.",
                         eligible=len(pool), source_files=inv["file_count"],inventory_sha256=sha256(inventory), runs=dict(Counter(r["recording_run"] for r in rows)),
                         excluded_viewer_sha256=sha256(exclude_viewer) if exclude_viewer else None)
        if prior is not None:
            selection.update(retained_count=len(retained), policy="Keep the prior viewer in order; add one photo per chronological bin within each drive to reach equal final quotas. All additions >=3 seconds apart in a drive and >=8 pHash bits from earlier selections. Visual inspection, not a test ranking.")
            if count == len(retained):
                selection["policy"] = prior["selection"]["policy"]
    frames = []
    manifest = dict(schema="sidewalkpilot-model-lab-v1", partition="test", count=count,
                    population=population, seed=seed, data_identity=identity, models={}, frames=frames,
                    reference_policy="Original SAM 3 pseudo-labels. Ignore 255; never infer missing background.",
                    prediction_policy="Native-size bilinear logits then raw argmax; no filtering.")
    if selection:
        manifest.update(selection=selection, population_name="Full photo inventory", partition="mixed inspection", data_identity={"inventory_sha256":selection["inventory_sha256"],"reference_manifest_sha256":df_identity["manifest_sha256"]})
    torch.set_num_threads(4)
    torch.backends.cuda.matmul.allow_tf32 = torch.backends.cudnn.allow_tf32 = False
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        root = Path(tmp) / "viewer"
        for i, r in enumerate(rows, 1):
            image = safe_file(source, r["image"])
            if sha256(image) != r["id"]:
                raise ValueError("Photo changed")
            photo, ref = root / "images" / image.name, root / "references" / f"{i:03}.png"
            photo.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(image, photo)
            with Image.open(photo) as im:
                size = im.size
            reference = None
            if "mask" in r:
                mask = safe_file(mask_root, r["mask"])
                if sha256(mask) != r["mask_sha256"]:
                    raise ValueError("Reference changed")
                ref.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(mask, ref)
                with Image.open(ref) as im:
                    labels = np.array(im)
                    if im.size != size or labels.ndim != 2 or not set(np.unique(labels)) <= {0, 1, 255}:
                        raise ValueError("Invalid reference")
                reference = mask_record(ref, root, labels)
            frames.append(dict(id=r["id"], source_sha256=r["id"], name=image.name, size=list(size),
                               image=str(photo.relative_to(root)), supervision=r.get("supervision","unlabelled"),
                               recording_run=r["recording_run"], reference=reference, predictions={}))
            if inventory:
                frames[-1]["split_roles"] = {m:table.get(r["id"],"not in split") for m,table in memberships.items()}
        for name, path in checkpoints:
            key = name.removeprefix("5.").lower()
            if not re.fullmatch(r"5\.[A-F](?:[bs])?", name) or key in manifest["models"]:
                raise ValueError(f"Invalid or duplicate checkpoint label {name}")
            convnext = name[2] in "CDEF"
            expected = df_identity if name[2] in "DF" else identity
            model, state = load_checkpoint(path, model_definition=ConvNeXtRecipe if convnext else None)
            cfg = state["config"]
            if name in split_hashes and state["data_identity"]["split_sha256"] != split_hashes[name]:
                raise ValueError(f"Unexpected training split for {name}")
            if (cfg["smoke_only"] or cfg["model_name"] != name[:3] or
                    (convnext and (state["data_identity"] != expected or path.stem != name))):
                raise ValueError(f"Checkpoint identity mismatch: {path}")
            model.to(device).eval()
            size = [cfg["width"], cfg["height"]]
            manifest["models"][key] = dict(name=name, epoch=state["epoch"], checkpoint_sha256=sha256(path),
                                           input_size=size, precision=cfg["precision"], data_identity=state["data_identity"])
            folder = root / "prediction-class-ids" / key
            folder.mkdir(parents=True)
            previously_scored = prior is not None and key in prior["models"]
            if previously_scored and prior["models"][key] != manifest["models"][key]:
                raise ValueError(f"Cannot reuse review ratings for a different checkpoint: {name}")
            for i, f in enumerate(frames):
                dest = folder / f"{i+1:03}.png"
                if previously_scored and i < len(retained):
                    cached = prior["frames"][i]["predictions"][key]
                    original = safe_file(extend_viewer.parent, cached["path"])
                    if sha256(original) != cached["sha256"]:
                        raise ValueError(f"Changed prior prediction: {original}")
                    shutil.copyfile(original, dest)
                    with Image.open(dest) as im:
                        save_prediction_preview(root, dest.relative_to(root / "prediction-class-ids"), np.asarray(im))
                    f["predictions"][key] = cached
                    continue
                with Image.open(root / f["image"]) as im:
                    rgb = im.convert("RGB").resize(size, Image.Resampling.BILINEAR)
                    x = TVF.normalize(TVF.to_tensor(rgb), MEAN, STD)
                with autocast(device, cfg["precision"]):
                    scores = model(x.unsqueeze(0).to(device))["out"]
                if not torch.isfinite(scores).all():
                    raise ValueError("Nonfinite logits")
                labels = F.interpolate(scores.float(), size=f["size"][::-1], mode="bilinear", align_corners=False)
                labels = labels.argmax(1)[0].cpu().numpy().astype(np.uint8)
                Image.fromarray(labels).save(dest)
                save_prediction_preview(root, dest.relative_to(root / "prediction-class-ids"), labels)
                f["predictions"][key] = {**mask_record(dest, root, labels),
                    "png_base64": base64.b64encode(dest.read_bytes()).decode("ascii")}
            print(f"{name} epoch {state['epoch']}: {count} predictions", flush=True)
        if prior is not None:
            if not prior["models"].keys() <= manifest["models"].keys():
                raise ValueError("Cannot drop a checkpoint from a compatible extension")
            for old_frame, new_frame in zip(prior["frames"], frames):
                # Only additional model predictions and split roles may differ on a retained frame.
                projected = dict(new_frame)
                for field in ("predictions", "split_roles"):
                    projected[field] = {k:new_frame[field][k] for k in old_frame[field]}
                if old_frame != projected:
                    raise ValueError(f"Prior frame or prediction changed: {old_frame['name']}")
            manifest["compatible_review_package_ids"] = [prior["package_id"], *prior.get("compatible_review_package_ids", [])]
        manifest["package_id"] = digest_json(manifest)
        write_json(root / "manifest.json", manifest)
        (root / "data.js").write_text("window.BETA_COMPARISON_DATA="+json.dumps(manifest,separators=(",",":"))+";\n")
        for name in ASSETS:
            shutil.copyfile(Path(__file__).parent / "assets" / name, root / ("index.html" if name=="beta.html" else name))
        root.rename(output)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("dataset", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--checkpoint", nargs=2, action="append", required=True, metavar=("NAME","PATH"))
    p.add_argument("--seed", type=int, default=20261123)
    p.add_argument("--count", type=int, default=50)
    p.add_argument("--df-split", type=Path)
    p.add_argument("--inventory", type=Path, help="Select across the full recording inventory instead of the C/E test split")
    p.add_argument("--reference-dataset", type=Path, help="Use accepted masks when available; does not restrict sampling")
    p.add_argument("--exclude-viewer", type=Path, help="Exclude all photos in this previous viewer manifest")
    p.add_argument("--extend-viewer", type=Path, help="Keep these inventory viewer frames and predictions first; --count is the new total")
    args = p.parse_args()
    if bool(args.inventory) != bool(args.reference_dataset) or ((args.exclude_viewer or args.extend_viewer) and not args.inventory):
        p.error("Use --inventory and --reference-dataset together; --exclude-viewer is optional")
    package(args.dataset, args.output, [(n, Path(f)) for n,f in args.checkpoint],
            args.seed, args.count, torch.device("cuda"), args.df_split, args.reference_dataset, args.exclude_viewer, args.inventory, args.extend_viewer)
