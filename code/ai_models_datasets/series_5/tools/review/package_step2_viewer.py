#!/usr/bin/env python3
"""Package an offline Step 2 Metric BEV & Free-Space Viewer from fixed 5.D + Step 1 + calibration."""
from __future__ import annotations

import argparse
import base64
import gzip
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
from package_step1_viewer import save_blue_overlay, select_focused_frames
from step1_decode import (
    DEFAULT_ONNX_FILENAME,
    CleanupConfig,
    Series5OnnxRunner,
    clean_sidewalk_mask,
    decode_logits,
    resolve_onnx_model_meta,
)
from step2_bev import BevGridSpec, BevProjector


def gzip_b64(data: bytes) -> str:
    return base64.b64encode(gzip.compress(data, compresslevel=6)).decode("ascii")


def build_camera_rulers(projector: BevProjector) -> dict:
    """Precompute metric distance lines and vehicle width rails projected into camera pixels."""
    distance_lines = []
    lat_sweep = np.linspace(-1.5, 1.5, 61)
    for fwd_m in (0.5, 1.0, 2.0, 3.0, 4.0):
        u, v, valid = projector.project_ground_points(lat_sweep, np.full_like(lat_sweep, fwd_m))
        pts = [[round(float(ux), 1), round(float(vx), 1)] for ux, vx, ok in zip(u, v, valid) if ok]
        distance_lines.append({"forward_m": fwd_m, "pts": pts})

    rails = []
    fwd_sweep = np.linspace(max(0.15, projector.blind_zone_forward_m), 4.0, 50)
    hw = projector.vehicle_width_m / 2.0
    inf = projector.inflation_radius_m
    for kind, lat in (("car", -hw), ("car", hw), ("inflate", -inf), ("inflate", inf)):
        u, v, valid = projector.project_ground_points(np.full_like(fwd_sweep, lat), fwd_sweep)
        pts = [[round(float(ux), 1), round(float(vx), 1)] for ux, vx, ok in zip(u, v, valid) if ok]
        rails.append({"kind": kind, "lateral_m": round(lat, 4), "pts": pts})

    return {"distance_lines": distance_lines, "rails": rails}


def package_step2_viewer(
    model_viewer_dir: Path,
    onnx_path: Path,
    calibration_path: Path,
    output_dir: Path,
    count: int = 30,
    batch: str = "validation",
    overwrite: bool = False,
) -> dict:
    if output_dir.exists():
        if not overwrite:
            raise FileExistsError(f"{output_dir} already exists (pass --overwrite to replace)")
        shutil.rmtree(output_dir)

    source_manifest = json.loads((model_viewer_dir / "manifest.json").read_text())
    model_info = source_manifest["models"]["d"]
    runner = Series5OnnxRunner(onnx_path=onnx_path, input_size=tuple(model_info["input_size"]))
    calibration = json.loads(calibration_path.read_text())
    grid_spec = BevGridSpec()
    projector = BevProjector(calibration, grid=grid_spec)
    cleanup_cfg = CleanupConfig()
    selected = select_focused_frames(source_manifest, count=count, batch=batch)

    assets_dir = Path(__file__).resolve().parent / "assets"
    output_dir.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=output_dir.parent) as tmp:
        root = Path(tmp) / "step2-viewer"
        (root / "images").mkdir(parents=True)
        (root / "overlays").mkdir(parents=True)
        (root / "data").mkdir(parents=True)
        (root / "assets").mkdir(parents=True)

        # Shared BEV -> camera pixel LUT (int16 rounded pixel coords, -1 outside FOV)
        mx = np.where(projector.in_fov_mask, np.round(projector.map_x), -1).astype("<i2")
        my = np.where(projector.in_fov_mask, np.round(projector.map_y), -1).astype("<i2")
        lut_obj = {
            "bev_size": [grid_spec.width, grid_spec.height],
            "lut_gzip_b64": gzip_b64(mx.tobytes(order="C") + my.tobytes(order="C")),
        }
        (root / "data" / "bev_lut.js").write_text(
            "window.STEP2_BEV_LUT=" + json.dumps(lut_obj, separators=(",", ":")) + ";\n"
        )

        frame_records = []
        valid_count = 0

        for pos, (viewer_idx, category) in enumerate(selected, 1):
            src = source_manifest["frames"][viewer_idx - 1]
            src_img = model_viewer_dir / src["image"]
            dst_img = root / "images" / f"{pos:02d}_{src_img.name}"
            shutil.copyfile(src_img, dst_img)

            model_logits, native_size = runner.infer_logits(src_img)
            decoded = decode_logits(model_logits, target_size=native_size)
            cleaned = clean_sidewalk_mask(decoded["raw_mask"], decoded["p_sidewalk"], config=cleanup_cfg)
            bev = projector.project_step1_to_bev(cleaned["cleaned_mask"], decoded["p_sidewalk"])

            ov_path = root / "overlays" / f"{pos:02d}_cleaned.png"
            save_blue_overlay(cleaned["cleaned_mask"], ov_path)

            clr_mm = np.clip(np.round(bev["obstacle_clearance_m"] * 1000.0), 0, 65535).astype("<u2")
            prob_u8 = np.clip(np.round(bev["bev_p_sidewalk"] * 255.0), 0, 255).astype(np.uint8)
            frame_payload = {
                "state_gzip_b64": gzip_b64(bev["bev_state"].tobytes(order="C")),
                "clearance_mm_gzip_b64": gzip_b64(clr_mm.tobytes(order="C")),
                "prob_u8_gzip_b64": gzip_b64(prob_u8.tobytes(order="C")),
            }
            data_js_rel = f"data/frame_{pos:02d}.js"
            (root / data_js_rel).write_text(
                f"window.__STEP2_FRAME_LOADED__({pos - 1},{json.dumps(frame_payload, separators=(',', ':'))});\n"
            )

            s = bev["stats"]
            if s["geometry_valid"]:
                valid_count += 1
            frame_records.append({
                "position": pos,
                "viewer_index": viewer_idx,
                "category": category,
                "id": src["id"],
                "name": src["name"],
                "recording_run": src["recording_run"],
                "image": str(dst_img.relative_to(root)),
                "cleaned_overlay": str(ov_path.relative_to(root)),
                "data_js": data_js_rel,
                "bev_stats": s,
            })
            w1 = next((w for w in s["width_slices"] if w["forward_m"] == 1.0), None)
            w1_str = f"w@1m={w1['raw_width_m']:.2f}m(safe {w1['safe_width_m']:.2f}m)" if w1 else ""
            print(
                f"[{pos:2d}/{len(selected)}] V#{viewer_idx:3d}: valid={s['geometry_valid']} "
                f"reach={s['reachable_length_m']:.2f}m {w1_str} ({s['bev_stage_ms']:.2f}ms)",
                flush=True,
            )

        manifest_obj = {
            "schema": "sidewalkpilot-step2-bev-viewer-v1",
            "batch": batch,
            "count": len(frame_records),
            "valid_count": valid_count,
            "bev_size": [grid_spec.width, grid_spec.height],
            "grid_spec": bev["grid_spec"],
            "calibration": calibration,
            "camera_rulers": build_camera_rulers(projector),
            "model": {
                "name": resolve_onnx_model_meta(onnx_path, model_info)[0],
                "precision": resolve_onnx_model_meta(onnx_path, model_info)[1],
                "epoch": model_info["epoch"],
                "onnx_file": onnx_path.name,
                "onnx_sha256": runner.sha256,
                "inference_backend": runner.backend,
            },
            "frames": frame_records,
        }
        (root / "data" / "manifest.json").write_text(json.dumps(manifest_obj, indent=2) + "\n")
        (root / "data" / "manifest.js").write_text(
            "window.STEP2_BEV_MANIFEST=" + json.dumps(manifest_obj, separators=(",", ":")) + ";\n"
        )

        shutil.copyfile(assets_dir / "step2-bev.html", root / "index.html")
        for asset in ("step2-bev.css", "step2-bev.js", "lucide.min.js", "LUCIDE-LICENSE.txt"):
            shutil.copyfile(assets_dir / asset, root / "assets" / asset)

        root.rename(output_dir)

    print(f"Step 2 BEV viewer ready ({valid_count}/{len(frame_records)} geometry-valid) -> {output_dir}")
    return manifest_obj


def main() -> None:
    series5_dir = Path(__file__).resolve().parents[2]
    repo_root = series5_dir.parents[2]
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--model-viewer", type=Path, default=series5_dir / "reviews" / "model-viewer")
    p.add_argument("--onnx", type=Path, default=repo_root / "code" / "ai_models" / DEFAULT_ONNX_FILENAME)
    p.add_argument(
        "--calibration",
        type=Path,
        default=repo_root / "code" / "controller" / "current" / "rc_car_app" / "camera_ground_calibration.json",
    )
    p.add_argument("--output", type=Path, default=series5_dir / "reviews" / "step2-bev-viewer")
    p.add_argument("--count", type=int, default=30)
    p.add_argument("--batch", choices=("curated", "validation"), default="validation")
    p.add_argument("--overwrite", action="store_true")
    args = p.parse_args()
    package_step2_viewer(
        args.model_viewer,
        args.onnx,
        args.calibration,
        args.output,
        count=args.count,
        batch=args.batch,
        overwrite=args.overwrite,
    )


if __name__ == "__main__":
    main()
