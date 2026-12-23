#!/usr/bin/env python3
"""Package an offline Step 4 Pure Pursuit & Deterministic Throttle Viewer.

Runs fixed SidewalkPilot-v5.D -> Step 1 decode & cleanup -> Step 2 calibrated metric BEV ->
Step 3 clearance planner -> Step 4 Pure Pursuit steering & normalized throttle policy, plus
embeds 50 Hz closed-loop kinematic bicycle verification results.
"""
from __future__ import annotations

import argparse
import base64
from dataclasses import asdict
import gzip
import json
import math
from pathlib import Path
import shutil
import sys
import tempfile

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import workspace
workspace.activate()
from package_step1_viewer import save_blue_overlay, select_focused_frames
from package_step3_viewer import project_plan_to_camera
from step1_decode import (
    DEFAULT_ONNX_FILENAME,
    CleanupConfig,
    Series5OnnxRunner,
    clean_sidewalk_mask,
    decode_logits,
    resolve_onnx_model_meta,
)
from step2_bev import BevGridSpec, BevProjector
from step3_planner import PlannerConfig, plan_bev_path
from step4_control import ControllerConfig, compute_control_single_frame, simulate_bicycle_closed_loop


def gzip_b64(data: bytes) -> str:
    return base64.b64encode(gzip.compress(data, compresslevel=6)).decode("ascii")


def run_closed_loop_suite(calibration: dict, base_cfg: ControllerConfig) -> list[dict]:
    """Run 4 standard 50 Hz closed-loop kinematic bicycle scenarios (ideal + SysId lag)."""
    wb = float(calibration.get("vehicle", {}).get("wheelbase_m", base_cfg.wheelbase_m))
    cfg_dict = asdict(base_cfg)
    cfg_dict["wheelbase_m"] = wb
    cfg_1m = ControllerConfig(**cfg_dict)
    cfg_corner = ControllerConfig(**{**cfg_dict, "fixed_lookahead_m": 0.80})

    y1 = np.linspace(0.0, 6.0, 61)
    p1 = np.column_stack([np.zeros_like(y1), y1])
    y2 = np.linspace(0.0, 8.0, 81)
    p2 = np.column_stack([0.50 * np.sin(2 * math.pi * y2 / 8.0), y2])
    y3 = np.linspace(0.0, 6.5, 66)
    p3 = np.column_stack([0.45 * np.exp(-((y3 - 3.0) / 1.1) ** 2), y3])
    seg_a = np.column_stack([np.zeros(21), np.linspace(0.0, 2.0, 21)])
    ang = np.linspace(0.0, math.pi / 2.0, 25)[1:]
    seg_arc = np.column_stack([0.90 * (1.0 - np.cos(ang)), 2.0 + 0.90 * np.sin(ang)])
    seg_b = np.column_stack([0.90 + np.linspace(0.1, 2.5, 25), np.full(25, 2.90)])
    p4 = np.vstack([seg_a, seg_arc, seg_b])

    scenarios = [
        ("Straight 25 cm lateral offset recovery", 1.00, 1.0, p1, -0.25, 400, cfg_1m),
        ("Gentle S-curve (0.50 m amplitude)", 1.00, 1.0, p2, 0.0, 550, cfg_1m),
        ("Trash-bin chicane (0.45 m sidestep)", 1.00, 1.0, p3, 0.0, 450, cfg_1m),
        ("90° rounded right corner (R = 0.90 m)", 0.80, 0.8, p4, 0.0, 500, cfg_corner),
    ]

    out: list[dict] = []
    for name, ld, spd, path_xy, sx, steps, cfg in scenarios:
        res_sysid = simulate_bicycle_closed_loop(
            path_xy,
            start_x=sx,
            start_y=0.0,
            speed_mps=spd,
            steps=steps,
            config=cfg,
            steering_tau_s=cfg.sysid_tau_s,
            steering_dead_time_s=cfg.sysid_dead_time_s,
        )
        res_ideal = simulate_bicycle_closed_loop(
            path_xy,
            start_x=sx,
            start_y=0.0,
            speed_mps=spd,
            steps=steps,
            config=cfg,
            steering_tau_s=0.0,
            steering_dead_time_s=0.0,
        )
        out.append({
            "name": name,
            "lookahead_m": ld,
            "speed_mps": spd,
            "reached_goal": res_sysid["reached_goal"],
            "max_cross_track_m": res_sysid["max_cross_track_m"],
            "final_cross_track_m": res_sysid["final_cross_track_m"],
            "max_logical_step_deg": res_sysid["max_logical_step_deg"],
            "ideal_max_cross_track_m": res_ideal["max_cross_track_m"],
            "ideal_final_cross_track_m": res_ideal["final_cross_track_m"],
            "steering_tau_s": res_sysid["steering_tau_s"],
            "steering_dead_time_s": res_sysid["steering_dead_time_s"],
        })
    return out


def package_step4_viewer(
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
    planner_cfg = PlannerConfig()
    ctrl_cfg = ControllerConfig()
    selected = select_focused_frames(source_manifest, count=count, batch=batch)
    sim_suite = run_closed_loop_suite(calibration, ctrl_cfg)

    assets_dir = Path(__file__).resolve().parent / "assets"
    output_dir.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=output_dir.parent) as tmp:
        root = Path(tmp) / "step4-viewer"
        (root / "images").mkdir(parents=True)
        (root / "overlays").mkdir(parents=True)
        (root / "data").mkdir(parents=True)
        (root / "assets").mkdir(parents=True)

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
            plan = plan_bev_path(bev, calibration, config=planner_cfg)
            control = compute_control_single_frame(plan, calibration=calibration, config=ctrl_cfg)
            cam_proj = project_plan_to_camera(projector, plan)

            ov_path = root / "overlays" / f"{pos:02d}_cleaned.png"
            save_blue_overlay(cleaned["cleaned_mask"], ov_path)

            frame_payload = {
                "state_gzip_b64": gzip_b64(bev["bev_state"].tobytes(order="C")),
            }
            data_js_rel = f"data/frame_{pos:02d}.js"
            (root / data_js_rel).write_text(
                f"window.__STEP4_FRAME_LOADED__({pos - 1},{json.dumps(frame_payload, separators=(',', ':'))});\n"
            )

            if control["valid"]:
                valid_count += 1
            st = control["steering"]
            th = control["throttle"]
            bs = bev["stats"]
            mt = plan["metrics"]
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
                "bev_stats": bs,
                "plan": plan,
                "control": control,
                "camera_projection": cam_proj,
            })
            print(
                f"[{pos:2d}/{len(selected)}] V#{viewer_idx:3d}: {'DRIVE' if control['valid'] else 'STOP '} "
                f"log={st['logical_deg']:5.1f}deg -> phys={st['physical_servo_deg']:5.1f}deg "
                f"(k={st['curvature_inv_m']:+.2f}rad/m, {st['yaw_pid_region']}) "
                f"thr={th['normalized_throttle']:.2f} "
                f"({bs['bev_stage_ms']:.2f}+{mt['planner_stage_ms']:.2f}+{control['control_stage_ms']:.2f}ms)",
                flush=True,
            )

        in_band_count = sum(
            1 for f in frame_records if f["control"]["valid"] and f["control"]["steering"]["in_yaw_straight_band"]
        )
        nudge_held_count = sum(
            1 for f in frame_records
            if f["control"]["valid"] and f["control"]["steering"]["yaw_pid_region"] == "straight_band_nudge_held"
        )
        open_loop_count = sum(
            1 for f in frame_records
            if f["control"]["valid"] and f["control"]["steering"]["yaw_pid_region"] == "open_loop_lcr_turn"
        )

        manifest_obj = {
            "schema": "sidewalkpilot-step4-control-viewer-v2",
            "batch": batch,
            "count": len(frame_records),
            "valid_count": valid_count,
            "yaw_band_summary": {
                "in_straight_band_count": in_band_count,
                "straight_band_nudge_held_count": nudge_held_count,
                "open_loop_lcr_turn_count": open_loop_count,
            },
            "bev_size": [grid_spec.width, grid_spec.height],
            "grid_spec": bev["grid_spec"],
            "calibration": calibration,
            "camera_R": projector.R.tolist(),
            "r2_max_mono": projector.r2_max_mono,
            "controller_config": asdict(ctrl_cfg),
            "closed_loop_simulations": sim_suite,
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
            "window.STEP4_CONTROL_MANIFEST=" + json.dumps(manifest_obj, separators=(",", ":")) + ";\n"
        )

        shutil.copyfile(assets_dir / "step4-control.html", root / "index.html")
        for asset in ("step4-control.css", "step4-control.js", "lucide.min.js", "LUCIDE-LICENSE.txt"):
            shutil.copyfile(assets_dir / asset, root / "assets" / asset)

        root.rename(output_dir)

    print(f"Step 4 Control viewer ready ({valid_count}/{len(frame_records)} driveable) -> {output_dir}")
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
    p.add_argument("--output", type=Path, default=series5_dir / "reviews" / "step4-control-viewer")
    p.add_argument("--count", type=int, default=30)
    p.add_argument("--batch", choices=("curated", "validation", "validation2"), default="validation")
    p.add_argument("--overwrite", action="store_true")
    args = p.parse_args()
    package_step4_viewer(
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
