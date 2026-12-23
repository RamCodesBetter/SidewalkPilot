#!/usr/bin/env python3
"""Package an offline Step 1 viewer (image, mask overlay, raw logits, softmax, argmax, cleanup)."""
from __future__ import annotations

import argparse
import base64
import gzip
import json
from pathlib import Path
import shutil
import sys
import tempfile

import cv2
import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import workspace
workspace.activate()
from step1_decode import (
    DEFAULT_ONNX_FILENAME,
    CleanupConfig,
    Series5OnnxRunner,
    clean_sidewalk_mask,
    decode_logits,
    resolve_onnx_model_meta,
)

# Curated 25 high-signal frames from model-viewer (1-indexed), plus 5 run-balanced controls = 30.
CURATED_FRAMES: list[tuple[int, str]] = [
    (143, "Bottom-left/right blur & hole"),
    (67, "Bottom-right corner cutout"),
    (42, "Horizontal expansion joint"),
    (48, "Bottom expansion joint & specks"),
    (115, "Bottom-left car shadow"),
    (108, "Bottom-edge foreground shadow"),
    (35, "Interior obstacle hole & bottom edge"),
    (122, "Tactile paving split"),
    (32, "Bottom-left edge cutout"),
    (18, "Bottom-left corner gap"),
    (83, "Bottom-left & bottom strip"),
    (68, "Bottom-right corner gap"),
    (117, "Multiple interior holes"),
    (77, "Large interior hole"),
    (118, "Interior hole"),
    (112, "Two interior holes"),
    (46, "Interior hole"),
    (78, "Small interior holes"),
    (149, "Small interior holes"),
    (141, "Small interior holes"),
    (47, "Small interior hole"),
    (54, "Detached sidewalk specks"),
    (91, "Detached sidewalk speck"),
    (25, "Detached sidewalk specks"),
    (70, "Detached sidewalk speck"),
]


def select_focused_frames(manifest: dict, count: int, batch: str = "curated") -> list[tuple[int, str]]:
    """Return `count` 1-indexed (viewer_index, category) pairs.

    - batch='curated': the initial 25 high-signal frames starting with #143 + 5 controls.
    - batch='validation': `count` completely disjoint, run-balanced unseen frames from model-viewer.
    - batch='validation2': another `count` run-balanced frames disjoint from both curated and validation.
    """
    if batch in ("validation", "validation2"):
        excluded = {idx for idx, _ in select_focused_frames(manifest, count=30, batch="curated")}
        if batch == "validation2":
            excluded |= {idx for idx, _ in select_focused_frames(manifest, count=30, batch="validation")}
        label_prefix = "Validation batch" if batch == "validation" else "Fresh validation #2"
        by_run: dict[str, list[int]] = {}
        for i, f in enumerate(manifest["frames"], 1):
            if i not in excluded:
                by_run.setdefault(f["recording_run"], []).append(i)
        runs = sorted(by_run)
        per_run = count // len(runs)
        extra = count % len(runs)
        selected: list[tuple[int, str]] = []
        for r_i, run in enumerate(runs):
            quota = per_run + int(r_i < extra)
            pool = by_run[run]
            step = len(pool) / max(quota, 1)
            seen: set[int] = set()
            picked: list[int] = []
            for k in range(quota):
                cand = pool[int(round(k * step + step / 2)) % len(pool)]
                if cand not in seen:
                    picked.append(cand)
                    seen.add(cand)
            for cand in pool:
                if len(picked) >= quota:
                    break
                if cand not in seen:
                    picked.append(cand)
                    seen.add(cand)
            selected.extend((c, f"{label_prefix} ({run})") for c in picked)
        return selected[:count]

    selected = []
    used: set[int] = set()
    for idx, cat in CURATED_FRAMES:
        if 1 <= idx <= len(manifest["frames"]) and idx not in used:
            selected.append((idx, cat))
            used.add(idx)
            if len(selected) == count:
                return selected

    # Fill remaining slots with clean baseline controls distributed across recording runs.
    runs = sorted({f["recording_run"] for f in manifest["frames"]})
    by_run = {r: [] for r in runs}
    for i, f in enumerate(manifest["frames"], 1):
        if i not in used:
            by_run[f["recording_run"]].append(i)

    cursor = 0
    while len(selected) < count and any(by_run.values()):
        run = runs[cursor % len(runs)]
        pool = by_run[run]
        if pool:
            pick = pool.pop(len(pool) // 2)
            selected.append((pick, "Clean control"))
            used.add(pick)
        cursor += 1
    return selected


def encode_logits_delta_gzip_b64(model_logits: np.ndarray, scale: int = 1000) -> str:
    """Losslessly quantize [2, H, W] float32 logits to 0.001 precision, delta + gzip + base64."""
    q = np.clip(np.round(model_logits * scale), -32767, 32767).astype("<i2")
    delta = q.copy()
    delta[:, :, 1:] = q[:, :, 1:] - q[:, :, :-1]
    gz = gzip.compress(delta.tobytes(order="C"), compresslevel=6)
    return base64.b64encode(gz).decode("ascii")


def encode_binary_rle(mask: np.ndarray) -> dict:
    """Compact run-length encoding for a binary 2D uint8 mask."""
    flat = (mask.ravel() > 0).astype(np.uint8)
    if flat.size == 0:
        return {"start": 0, "runs": []}
    changes = np.flatnonzero(flat[1:] != flat[:-1]) + 1
    starts = np.concatenate(([0], changes))
    ends = np.concatenate((changes, [flat.size]))
    runs = (ends - starts).tolist()
    return {"start": int(flat[0]), "runs": runs}


def save_blue_overlay(mask: np.ndarray, dest: Path) -> None:
    h, w = mask.shape
    rgba = np.zeros((h, w, 4), dtype=np.uint8)
    sw = mask == 1
    rgba[sw] = (41, 121, 255, 255)
    dest.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(rgba, mode="RGBA").save(dest, optimize=True)


def save_diff_overlay(raw_mask: np.ndarray, diff_mask: np.ndarray, dest: Path) -> None:
    h, w = raw_mask.shape
    rgba = np.zeros((h, w, 4), dtype=np.uint8)
    kept = (raw_mask == 1) & (diff_mask == 0)
    added = diff_mask == 1
    removed = diff_mask == -1
    rgba[kept] = (41, 121, 255, 215)
    rgba[added] = (16, 185, 129, 255)
    rgba[removed] = (239, 68, 68, 255)
    dest.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(rgba, mode="RGBA").save(dest, optimize=True)


def save_softmax_heatmap(p_sidewalk: np.ndarray, dest: Path) -> None:
    """Color-map P(sidewalk) in [0, 1]: slate/indigo -> warm amber at 0.50 -> emerald/cyan."""
    stops = np.array([0.0, 0.25, 0.50, 0.75, 1.0], dtype=np.float32)
    r_vals = np.array([30, 71, 245, 52, 16], dtype=np.float32)
    g_vals = np.array([41, 85, 158, 211, 185], dtype=np.float32)
    b_vals = np.array([59, 125, 11, 153, 129], dtype=np.float32)

    p = np.clip(p_sidewalk, 0.0, 1.0)
    r = np.interp(p, stops, r_vals).astype(np.uint8)
    g = np.interp(p, stops, g_vals).astype(np.uint8)
    b = np.interp(p, stops, b_vals).astype(np.uint8)
    # Emphasize borderline uncertainty & sidewalk; keep confident sky slightly softer
    a = np.where((p >= 0.20) & (p <= 0.80), 245, 200).astype(np.uint8)
    rgba = np.stack([r, g, b, a], axis=-1)
    dest.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(rgba, mode="RGBA").save(dest, optimize=True)


def build_hotspots(
    raw_mask: np.ndarray,
    p_sidewalk: np.ndarray,
    cleanup_events: list[dict],
) -> list[dict]:
    """Generate clickable inspection hotspots for a frame."""
    h, w = raw_mask.shape
    hotspots: list[dict] = []

    def add(label: str, x: int, y: int) -> None:
        cx = max(0, min(w - 1, int(x)))
        cy = max(0, min(h - 1, int(y)))
        if all(abs(hp["x"] - cx) + abs(hp["y"] - cy) > 35 for hp in hotspots):
            hotspots.append({"label": label, "x": cx, "y": cy})

    # Prioritize interesting cleanup events (largest added, kept hole, removed speck)
    by_priority = sorted(
        cleanup_events,
        key=lambda ev: (
            0 if ev["action"] == "fill_bottom_foreground" else
            1 if ev["action"] == "fill_expansion_joint" else
            2 if ev["action"] == "fill_side_joint" else
            3 if ev["action"] == "fill_interior_hole" else
            4 if ev["action"] == "keep_large_interior_hole" else
            5 if ev["action"] == "remove_disconnected_component" else 6,
            -ev["area"],
        ),
    )
    pretty = {
        "fill_bottom_foreground": "Bottom cutout (filled)",
        "fill_expansion_joint": "Expansion joint (filled)",
        "fill_side_joint": "Side crack/hole (filled)",
        "fill_interior_hole": "Interior hole (filled)",
        "keep_large_interior_hole": "Large hole (kept)",
        "remove_disconnected_component": "Disconnected mask (removed)",
        "fill_bottom_strip": "Bottom strip (filled)",
    }
    for ev in by_priority:
        if len(hotspots) >= 3:
            break
        x, y, cw, ch = ev["bbox"]
        add(pretty.get(ev["action"], ev["action"]), x + cw // 2, y + ch // 2)

    # Borderline pixel closest to P(sidewalk) = 0.50 in lower 70% of image
    band = np.abs(p_sidewalk[int(h * 0.30) :, :] - 0.5)
    by, bx = np.unravel_index(int(np.argmin(band)), band.shape)
    add("Borderline edge (P≈0.50)", int(bx), int(by + int(h * 0.30)))

    # Center of sidewalk
    ys, xs = np.nonzero(raw_mask == 1)
    if xs.size:
        add("Sidewalk interior", int(np.median(xs)), int(np.median(ys)))
    else:
        add("Frame center", w // 2, h // 2)

    return hotspots


def package_viewer(
    model_viewer_dir: Path,
    onnx_path: Path,
    output_dir: Path,
    count: int = 30,
    batch: str = "curated",
    overwrite: bool = False,
) -> dict:
    if output_dir.exists():
        if not overwrite:
            raise FileExistsError(f"{output_dir} already exists (pass --overwrite to replace)")
        shutil.rmtree(output_dir)

    source_manifest = json.loads((model_viewer_dir / "manifest.json").read_text())
    model_info = source_manifest["models"]["d"]
    input_size = tuple(model_info["input_size"])  # (960, 540)
    runner = Series5OnnxRunner(onnx_path=onnx_path, input_size=input_size)
    selected = select_focused_frames(source_manifest, count=count, batch=batch)
    cleanup_cfg = CleanupConfig()

    assets_dir = Path(__file__).resolve().parent / "assets"
    output_dir.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=output_dir.parent) as tmp:
        root = Path(tmp) / "step1-viewer"
        (root / "images").mkdir(parents=True)
        (root / "data").mkdir(parents=True)
        (root / "assets").mkdir(parents=True)

        frame_records = []
        max_parity_diff = 0

        for pos, (viewer_idx, category) in enumerate(selected, 1):
            src = source_manifest["frames"][viewer_idx - 1]
            src_img = model_viewer_dir / src["image"]
            dst_img = root / "images" / f"{pos:02d}_{src_img.name}"
            shutil.copyfile(src_img, dst_img)

            model_logits, native_size = runner.infer_logits(src_img)
            decoded = decode_logits(model_logits, target_size=native_size)
            cleaned = clean_sidewalk_mask(
                decoded["raw_mask"], decoded["p_sidewalk"], config=cleanup_cfg
            )

            saved_pred = np.asarray(Image.open(model_viewer_dir / src["predictions"]["d"]["path"]))
            parity_diff = int((decoded["raw_mask"] != saved_pred).sum())
            max_parity_diff = max(max_parity_diff, parity_diff)

            raw_ov = root / "overlays" / "raw" / f"{pos:02d}.png"
            clean_ov = root / "overlays" / "cleaned" / f"{pos:02d}.png"
            diff_ov = root / "overlays" / "diff" / f"{pos:02d}.png"
            heat_ov = root / "overlays" / "heatmap" / f"{pos:02d}.png"
            save_blue_overlay(decoded["raw_mask"], raw_ov)
            save_blue_overlay(cleaned["cleaned_mask"], clean_ov)
            save_diff_overlay(decoded["raw_mask"], cleaned["diff_mask"], diff_ov)
            save_softmax_heatmap(decoded["p_sidewalk"], heat_ov)

            hotspots = build_hotspots(decoded["raw_mask"], decoded["p_sidewalk"], cleaned["events"])

            frame_payload = {
                "logit_size": [int(model_logits.shape[2]), int(model_logits.shape[1])],
                "native_size": [int(native_size[0]), int(native_size[1])],
                "logit_scale": 1000,
                "logits_delta_gzip_b64": encode_logits_delta_gzip_b64(model_logits, scale=1000),
                "cleaned_rle": encode_binary_rle(cleaned["cleaned_mask"]),
            }
            data_js_rel = f"data/frame_{pos:02d}.js"
            (root / data_js_rel).write_text(
                f"window.__STEP1_FRAME_LOADED__({pos - 1},{json.dumps(frame_payload, separators=(',', ':'))});\n"
            )

            frame_records.append({
                "position": pos,
                "viewer_index": viewer_idx,
                "category": category,
                "id": src["id"],
                "name": src["name"],
                "recording_run": src["recording_run"],
                "image": str(dst_img.relative_to(root)),
                "data_js": data_js_rel,
                "parity_diff_pixels": parity_diff,
                "overlays": {
                    "raw": str(raw_ov.relative_to(root)),
                    "cleaned": str(clean_ov.relative_to(root)),
                    "diff": str(diff_ov.relative_to(root)),
                    "heatmap": str(heat_ov.relative_to(root)),
                },
                "hotspots": hotspots,
                "decode_stats": decoded["stats"],
                "cleanup": {
                    "counts": cleaned["counts"],
                    "events": cleaned["events"],
                },
            })
            print(
                f"[{pos:2d}/{len(selected)}] Viewer #{viewer_idx:3d} ({category}): "
                f"parity_diff={parity_diff}, +{cleaned['counts']['total_added_px']} / "
                f"-{cleaned['counts']['total_removed_px']} px",
                flush=True,
            )

        model_name, model_precision = resolve_onnx_model_meta(onnx_path, model_info)
        manifest_obj = {
            "schema": "sidewalkpilot-step1-decoding-viewer-v1",
            "batch": batch,
            "source_viewer_package_id": source_manifest["package_id"],
            "count": len(frame_records),
            "model": {
                "name": model_name,
                "epoch": model_info["epoch"],
                "pth_checkpoint_sha256": model_info["checkpoint_sha256"],
                "onnx_file": onnx_path.name,
                "onnx_sha256": runner.sha256,
                "inference_backend": runner.backend,
                "input_size": list(input_size),
                "precision": model_precision,
                "max_parity_diff_pixels": max_parity_diff,
            },
            "cleanup_config": cleaned["config"],
            "frames": frame_records,
        }
        (root / "data" / "manifest.json").write_text(json.dumps(manifest_obj, indent=2) + "\n")
        (root / "data" / "manifest.js").write_text(
            "window.STEP1_VIEWER_MANIFEST=" + json.dumps(manifest_obj, separators=(",", ":")) + ";\n"
        )

        # Copy static viewer assets
        shutil.copyfile(assets_dir / "step1-decoding.html", root / "index.html")
        for asset in ("step1-decoding.css", "step1-decoding.js", "lucide.min.js", "LUCIDE-LICENSE.txt"):
            shutil.copyfile(assets_dir / asset, root / "assets" / asset)

        root.rename(output_dir)

    return manifest_obj


def main() -> None:
    series5_dir = Path(__file__).resolve().parents[2]
    repo_root = series5_dir.parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--model-viewer",
        type=Path,
        default=series5_dir / "reviews" / "model-viewer",
    )
    parser.add_argument(
        "--onnx",
        type=Path,
        default=repo_root / "code" / "ai_models" / DEFAULT_ONNX_FILENAME,
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=series5_dir / "reviews" / "step1-decoding-viewer",
    )
    parser.add_argument("--count", type=int, default=30)
    parser.add_argument("--batch", choices=("curated", "validation"), default="curated")
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()
    package_viewer(
        args.model_viewer,
        args.onnx,
        args.output,
        count=args.count,
        batch=args.batch,
        overwrite=args.overwrite,
    )


if __name__ == "__main__":
    main()
