#!/usr/bin/env python3
"""Camera calibration & vehicle geometry utility for Series 5 Step 2 (Decisions 7 & 12).

Supports three modes:
  1. --mode provisional:
       Writes a clearly flagged PROVISIONAL_UNCALIBRATED calibration JSON using
       measured vehicle dimensions (width=0.195 m, wheel_diameter=0.070 m) and
       Camera Module 3 Wide nominal estimates so Step 2 BEV code and viewers can
       be verified offline before physical checkerboard calibration is captured.
  2. --mode checkerboard:
       Computes real camera intrinsics (K, dist, RMS reprojection error) from
       1280x720 photos of a printed checkerboard captured with the mounted camera.
  3. --mode ground:
       Computes real camera-to-ground extrinsics (height, pitch, roll, yaw, rvec,
       tvec, and ground reprojection error in cm) from one flat ground-plane photo
       of the checkerboard (or measured ground-point correspondences).
  4. --mode print-board:
       Generates a printable high-resolution PNG checkerboard target.
  5. --mode capture-checkerboard:
       Interactive Raspberry Pi 5 mode: opens the exact mounted 1280x720
       (2304x1296 full-FOV sensor, 180-deg rotated) Camera Module 3 Wide and
       waits for Xbox button A (button 0) 15 times (verifying corners on each
       shot), then immediately runs intrinsics calibration.
  6. --mode capture-ground:
       Interactive Raspberry Pi 5 mode: waits for one press of Xbox button A
       with the checkerboard flat on the ground, verifies corners, and
       immediately solves camera-to-ground extrinsics.
  7. --mode capture-all:
       Runs capture-checkerboard (15x A) followed immediately by capture-ground
       (1x A) in one session.
  8. --mode quick-ground:
       Zero-ruler 10-second Raspberry Pi 5 ground-pose calibration. Auto-captures once
       the checkerboard sits flat & steady on the floor (no tape measure needed):
         - Default (Tile-Line mode): align car wheels and board edge parallel to any
           floor tile seam / plank -> solves exact height, pitch, roll, AND yaw, with
           camera origin locked directly at (0, -height, 0).
         - With --zero-yaw (Toss-Anywhere mode): drop the board flat at ANY angle and
           ANY distance -> solves exact height, pitch, and roll with yaw = 0 deg.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import select
import sys
import time
from typing import Any, Callable

import cv2
import numpy as np
from PIL import Image


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def rotation_from_ypr_deg(yaw_deg: float, pitch_deg: float, roll_deg: float) -> np.ndarray:
    """Rotation matrix mapping level ground-aligned vectors to OpenCV camera frame.

    Ground-aligned frame: +X right, +Y down, +Z forward.
    Positive pitch_deg tilts the camera nose DOWN toward the sidewalk.
    Positive yaw_deg turns the camera RIGHT.
    Positive roll_deg banks the camera clockwise (right side down).
    """
    yaw = math.radians(yaw_deg)
    pitch = math.radians(pitch_deg)
    roll = math.radians(roll_deg)

    # Rotate world vector into camera frame: R = R_z(-roll) @ R_x(+pitch) @ R_y(-yaw)
    cy, sy = math.cos(-yaw), math.sin(-yaw)
    cp, sp = math.cos(pitch), math.sin(pitch)
    cr, sr = math.cos(-roll), math.sin(-roll)

    ry = np.array([[cy, 0.0, sy], [0.0, 1.0, 0.0], [-sy, 0.0, cy]], dtype=np.float64)
    rx = np.array([[1.0, 0.0, 0.0], [0.0, cp, -sp], [0.0, sp, cp]], dtype=np.float64)
    rz = np.array([[cr, -sr, 0.0], [sr, cr, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)
    return rz @ rx @ ry


def build_provisional_calibration(
    vehicle_width_m: float = 0.195,
    wheel_diameter_m: float = 0.070,
    wheelbase_m: float = 0.230,
    camera_height_m: float = 0.200,
    camera_pitch_deg: float = 24.0,
    camera_roll_deg: float = 0.0,
    camera_yaw_deg: float = 0.0,
    camera_forward_from_rear_axle_m: float = 0.195,
    safety_margin_m: float = 0.060,
    image_width: int = 1280,
    image_height: int = 720,
    fx: float = 545.7,
    fy: float = 545.7,
) -> dict[str, Any]:
    """Create a clearly flagged provisional calibration profile for offline BEV development."""
    cx, cy = image_width / 2.0, image_height / 2.0
    k_mat = [[fx, 0.0, cx], [0.0, fy, cy], [0.0, 0.0, 1.0]]
    dist = [0.0, 0.0, 0.0, 0.0, 0.0]

    r_mat = rotation_from_ypr_deg(camera_yaw_deg, camera_pitch_deg, camera_roll_deg)
    # In ground frame (X right, Y down, Z forward), camera is at C = (0, -h, 0).
    # For a ground point P = (X_g, 0, Z_g), P_cam = R @ (P - C) = R @ P + R @ [0, h, 0]^T.
    t_vec = (r_mat @ np.array([0.0, camera_height_m, 0.0], dtype=np.float64)).reshape(3)
    r_vec, _ = cv2.Rodrigues(r_mat)

    return {
        "schema": "sidewalkpilot-step2-calibration-v1",
        "calibration_status": "PROVISIONAL_UNCALIBRATED",
        "warning": (
            "Intrinsics (IMX708 Wide nominal f=2.75mm) and camera pitch/roll/yaw are provisional "
            "estimates for offline pipeline verification. Vehicle width (0.195m), wheelbase (0.230m), "
            "wheel diameter (0.070m), camera height (0.200m), and camera forward offset (0.195m) are "
            "measured. Replace intrinsics and ground pose with checkerboard calibration before field testing."
        ),
        "camera_model": "Raspberry Pi Camera Module 3 Wide (PI_CAMERA_ROTATE_180=True)",
        "image_size": [image_width, image_height],
        "intrinsics": {
            "source": "nominal_datasheet_estimate",
            "K": k_mat,
            "dist": dist,
            "rms_reprojection_error_px": None,
        },
        "extrinsics": {
            "source": "provisional_mount_estimate",
            "origin": "camera_ground_point",
            "axes": "+X_right_m, +Y_down_m, +Z_forward_m (ground plane at Y=0)",
            "camera_height_m": camera_height_m,
            "camera_height_measured": True,
            "pitch_deg": camera_pitch_deg,
            "roll_deg": camera_roll_deg,
            "yaw_deg": camera_yaw_deg,
            "rvec": r_vec.reshape(3).tolist(),
            "tvec": t_vec.tolist(),
            "ground_reprojection_error_cm": None,
        },
        "vehicle": {
            "chassis": "Yahboom Ackermann 520M",
            "width_m": vehicle_width_m,
            "width_measured": True,
            "wheel_diameter_m": wheel_diameter_m,
            "wheel_diameter_measured": True,
            "wheelbase_m": wheelbase_m,
            "wheelbase_measured": True,
            "camera_forward_from_rear_axle_m": camera_forward_from_rear_axle_m,
            "camera_offset_measured": True,
            "safety_margin_m": safety_margin_m,
            "total_inflation_radius_m": round(vehicle_width_m / 2.0 + safety_margin_m, 4),
        },
    }


def calibrate_intrinsics_from_checkerboard(
    images_dir: Path,
    cols: int,
    rows: int,
    square_mm: float,
    output_path: Path,
    base_calibration: Path | None = None,
) -> dict[str, Any]:
    """Solve camera matrix K and distortion from mounted 1280x720 checkerboard photos."""
    paths = sorted(
        p for p in images_dir.iterdir()
        if p.suffix.lower() in {".jpg", ".jpeg", ".png"} and p.is_file()
    )
    if len(paths) < 5:
        raise ValueError(f"Need at least 5 checkerboard images in {images_dir}, found {len(paths)}")

    objp = np.zeros((rows * cols, 3), np.float32)
    objp[:, :2] = np.mgrid[0:cols, 0:rows].T.reshape(-1, 2) * (square_mm / 1000.0)

    obj_points = []
    img_points = []
    used_files = []
    image_size = None

    for p in paths:
        bgr = cv2.imread(str(p))
        if bgr is None:
            continue
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        sz = (gray.shape[1], gray.shape[0])
        if image_size is None:
            image_size = sz
        elif sz != image_size:
            raise ValueError(f"Mismatched image size {sz} vs {image_size} in {p.name}")

        found, corners = cv2.findChessboardCornersSB(gray, (cols, rows), flags=cv2.CALIB_CB_EXHAUSTIVE)
        if not found:
            found, corners = cv2.findChessboardCorners(gray, (cols, rows), None)
            if found:
                criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 30, 0.001)
                corners = cv2.cornerSubPix(gray, corners, (11, 11), (-1, -1), criteria)
        if found:
            obj_points.append(objp)
            img_points.append(corners)
            used_files.append({"file": p.name, "sha256": sha256_file(p)})

    if len(obj_points) < 5:
        raise RuntimeError(f"Only detected checkerboard in {len(obj_points)}/{len(paths)} images (need >= 5)")

    rms, k_mat, dist, _, _ = cv2.calibrateCamera(obj_points, img_points, image_size, None, None)

    cal = json.loads(base_calibration.read_text()) if base_calibration and base_calibration.exists() else build_provisional_calibration()
    cal["image_size"] = [int(image_size[0]), int(image_size[1])]
    cal["intrinsics"] = {
        "source": "checkerboard_calibrated",
        "pattern_inner_corners": [cols, rows],
        "square_size_mm": square_mm,
        "images_used": len(used_files),
        "images_total": len(paths),
        "K": k_mat.tolist(),
        "dist": dist.reshape(-1).tolist(),
        "rms_reprojection_error_px": round(float(rms), 4),
        "files": used_files,
    }
    if cal["extrinsics"].get("source") == "ground_calibrated":
        cal["calibration_status"] = "CALIBRATED"
        cal.pop("warning", None)
    else:
        cal["calibration_status"] = "INTRINSICS_ONLY_PROVISIONAL_POSE"

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(cal, indent=2) + "\n")
    print(f"Intrinsics solved from {len(used_files)}/{len(paths)} images: RMS={rms:.4f} px -> {output_path}")
    return cal


def _estimate_blind_zone_m(
    k_mat: np.ndarray,
    dist: np.ndarray,
    r_mat: np.ndarray,
    tvec: np.ndarray,
    img_w: int,
    img_h: int,
) -> float | None:
    """Intersect bottom-center camera ray with ground plane Y=0 to report blind zone (m)."""
    pt = np.array([[[img_w / 2.0, img_h - 1.0]]], dtype=np.float64)
    undist = cv2.undistortPoints(pt, k_mat, dist).reshape(2)
    ray_cam = np.array([undist[0], undist[1], 1.0], dtype=np.float64)
    ray_g = r_mat.T @ ray_cam
    cam_pos = (-r_mat.T @ tvec).reshape(3)
    if ray_g[1] <= 1e-6:
        return None
    s = -cam_pos[1] / ray_g[1]
    hit = cam_pos + s * ray_g
    return float(hit[2]) if hit[2] > 0.0 else None


def solve_ground_extrinsics_from_corners(
    corners: np.ndarray,
    k_mat: np.ndarray,
    dist: np.ndarray,
    cols: int,
    rows: int,
    square_mm: float,
    board_origin_lateral_m: float = 0.0,
    board_origin_forward_m: float = 0.0,
    ruler_free: bool = False,
    zero_yaw: bool = False,
) -> dict[str, Any]:
    """Solve camera-to-ground extrinsics from detected checkerboard corners.

    When ruler_free=False (classic mode): uses board_origin_(lateral, forward)_m directly.
    When ruler_free=True: ignores board (X, Z) distance completely and places the ground
    origin directly underneath the camera lens at (0, -height, 0).
      - zero_yaw=False (Tile-Line mode): preserves camera yaw relative to the board edges.
      - zero_yaw=True (Toss-Anywhere mode): extracts exact height, pitch, and roll from the
        floor plane normal alone and sets camera yaw = 0 deg (works at any board angle).
    """
    pts2d = corners.reshape(rows, cols, 2)
    if pts2d[0, :, 1].mean() < pts2d[-1, :, 1].mean():
        pts2d = pts2d[::-1, :, :]
    if pts2d[0, 0, 0] > pts2d[0, -1, 0]:
        pts2d = pts2d[:, ::-1, :]
    pts2d = pts2d.reshape(-1, 1, 2).astype(np.float64)

    sq_m = square_mm / 1000.0
    ox = 0.0 if ruler_free else board_origin_lateral_m
    oz = 0.0 if ruler_free else board_origin_forward_m
    obj_ground = np.zeros((rows * cols, 3), dtype=np.float64)
    idx = 0
    for r in range(rows):
        for c in range(cols):
            obj_ground[idx] = [ox + c * sq_m, 0.0, oz + r * sq_m]
            idx += 1

    ok, rvec_raw, tvec_raw = cv2.solvePnP(obj_ground, pts2d, k_mat, dist, flags=cv2.SOLVEPNP_ITERATIVE)
    if not ok:
        raise RuntimeError("solvePnP failed on ground checkerboard")

    r_raw, _ = cv2.Rodrigues(rvec_raw)
    proj, _ = cv2.projectPoints(obj_ground, rvec_raw, tvec_raw, k_mat, dist)
    px_err = float(np.linalg.norm(proj.reshape(-1, 2) - pts2d.reshape(-1, 2), axis=1).mean())

    cam_pos_raw = (-r_raw.T @ tvec_raw).reshape(3)
    height_m = float(-cam_pos_raw[1])
    if height_m <= 0.02:
        raise RuntimeError(f"Solved invalid camera height ({height_m:.3f} m) — check board lies flat on floor")

    if ruler_free:
        if zero_yaw:
            # Ground +Y (downward floor normal in camera frame) is invariant to board X/Z/yaw.
            y_c = r_raw[:, 1] / np.linalg.norm(r_raw[:, 1])
            z_proj = np.array([0.0, 0.0, 1.0], dtype=np.float64) - float(y_c[2]) * y_c
            z_norm = float(np.linalg.norm(z_proj))
            if z_norm <= 1e-6:
                raise RuntimeError("Camera appears pointed straight down; cannot define forward axis")
            z_c = z_proj / z_norm
            x_c = np.cross(y_c, z_c)
            x_c = x_c / np.linalg.norm(x_c)
            r_mat = np.column_stack([x_c, y_c, z_c])
        else:
            r_mat = r_raw
        # Lock ground origin (0, 0, 0) directly beneath the camera lens: C = (0, -height_m, 0).
        tvec = r_mat @ np.array([[0.0], [height_m], [0.0]], dtype=np.float64)
        rvec, _ = cv2.Rodrigues(r_mat)
        cam_pos_ground = np.array([0.0, -height_m, 0.0], dtype=np.float64)
    else:
        r_mat = r_raw
        rvec = rvec_raw
        tvec = tvec_raw
        cam_pos_ground = cam_pos_raw

    fwd_axis = r_mat.T[:, 2]
    pitch_deg = math.degrees(math.asin(max(-1.0, min(1.0, float(fwd_axis[1])))))
    yaw_deg = math.degrees(math.atan2(float(fwd_axis[0]), float(fwd_axis[2])))
    right_axis = r_mat.T[:, 0]
    roll_deg = math.degrees(math.asin(max(-1.0, min(1.0, float(right_axis[1])))))

    return {
        "r_mat": r_mat,
        "rvec": rvec,
        "tvec": tvec,
        "height_m": height_m,
        "cam_pos_ground": cam_pos_ground,
        "pitch_deg": pitch_deg,
        "roll_deg": roll_deg,
        "yaw_deg": yaw_deg,
        "px_err": px_err,
    }


def calibrate_ground_pose(
    ground_image: Path,
    calibration_path: Path,
    cols: int,
    rows: int,
    square_mm: float,
    board_origin_lateral_m: float,
    board_origin_forward_m: float,
    output_path: Path,
    ruler_free: bool = False,
    zero_yaw: bool = False,
) -> dict[str, Any]:
    """Solve camera-to-ground extrinsics from a checkerboard flat on the ground ahead of the car.

    Corner (0, 0) is the nearest-left inner corner of the board at
    (X_g = board_origin_lateral_m, Y_g = 0, Z_g = board_origin_forward_m),
    with columns extending to +X (right) and rows extending to +Z (forward).
    When ruler_free=True, board (X, Z) distance is ignored and the origin is placed
    directly underneath the camera lens.
    """
    cal = json.loads(calibration_path.read_text())
    k_mat = np.array(cal["intrinsics"]["K"], dtype=np.float64)
    dist = np.array(cal["intrinsics"]["dist"], dtype=np.float64)

    bgr = cv2.imread(str(ground_image))
    if bgr is None:
        raise FileNotFoundError(ground_image)
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    found, corners = cv2.findChessboardCornersSB(gray, (cols, rows), flags=cv2.CALIB_CB_EXHAUSTIVE)
    if not found:
        raise RuntimeError(f"Could not detect {cols}x{rows} checkerboard in {ground_image}")

    solved = solve_ground_extrinsics_from_corners(
        corners,
        k_mat,
        dist,
        cols,
        rows,
        square_mm,
        board_origin_lateral_m=board_origin_lateral_m,
        board_origin_forward_m=board_origin_forward_m,
        ruler_free=ruler_free,
        zero_yaw=zero_yaw,
    )
    img_h, img_w = gray.shape[:2]
    blind_m = _estimate_blind_zone_m(k_mat, dist, solved["r_mat"], solved["tvec"], img_w, img_h)
    source_tag = (
        "ground_calibrated_zero_yaw"
        if (ruler_free and zero_yaw)
        else ("ground_calibrated_tile_line" if ruler_free else "ground_calibrated")
    )

    cal["extrinsics"] = {
        "source": source_tag,
        "origin": "camera_ground_point",
        "axes": "+X_right_m, +Y_down_m, +Z_forward_m (ground plane at Y=0)",
        "ground_image": ground_image.name,
        "ground_image_sha256": sha256_file(ground_image),
        "camera_height_m": round(solved["height_m"], 4),
        "camera_pos_ground_m": [round(float(v), 4) for v in solved["cam_pos_ground"]],
        "pitch_deg": round(solved["pitch_deg"], 2),
        "roll_deg": round(solved["roll_deg"], 2),
        "yaw_deg": round(solved["yaw_deg"], 2),
        "rvec": solved["rvec"].reshape(3).tolist(),
        "tvec": solved["tvec"].reshape(3).tolist(),
        "mean_reprojection_error_px": round(solved["px_err"], 3),
    }
    if cal["intrinsics"].get("source") == "checkerboard_calibrated":
        cal["calibration_status"] = "CALIBRATED"
        cal.pop("warning", None)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(cal, indent=2) + "\n")
    blind_str = f", blind_zone={blind_m:.2f}m" if blind_m is not None else ""
    print(
        f"Ground pose solved ({source_tag}): height={solved['height_m']:.4f}m, "
        f"pitch={solved['pitch_deg']:.2f}deg, roll={solved['roll_deg']:.2f}deg, "
        f"yaw={solved['yaw_deg']:.2f}deg, reproj={solved['px_err']:.3f}px{blind_str} -> {output_path}"
    )
    return cal


def generate_printable_checkerboard(cols: int, rows: int, square_mm: float, output_png: Path, dpi: int = 300) -> None:
    """Save a crisp printable checkerboard PNG (cols+1 by rows+1 squares) with exact scale."""
    sq_px = int(round(square_mm / 25.4 * dpi))
    margin_px = sq_px
    board_w = (cols + 1) * sq_px
    board_h = (rows + 1) * sq_px
    img = np.full((board_h + 2 * margin_px, board_w + 2 * margin_px), 255, dtype=np.uint8)
    for r in range(rows + 1):
        for c in range(cols + 1):
            if (r + c) % 2 == 0:
                y0 = margin_px + r * sq_px
                x0 = margin_px + c * sq_px
                img[y0 : y0 + sq_px, x0 : x0 + sq_px] = 0
    output_png.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(img, mode="L").save(output_png, dpi=(dpi, dpi))
    print(f"Saved printable {cols}x{rows} inner-corner board ({square_mm} mm squares @ {dpi} DPI) -> {output_png}")


def detect_checkerboard_corners(
    gray: np.ndarray, cols: int, rows: int, fast: bool = False
) -> tuple[bool, np.ndarray | None]:
    """Detect inner checkerboard corners.

    When fast=True (used for the 1 Hz live guidance preview), downscales to 640x360
    so detection runs in ~20ms on Raspberry Pi 5 without delaying button A presses.
    """
    if fast and gray.shape[1] > 640:
        scale = 640.0 / gray.shape[1]
        small = cv2.resize(gray, (640, int(round(gray.shape[0] * scale))), interpolation=cv2.INTER_AREA)
        found, corners = cv2.findChessboardCorners(
            small,
            (cols, rows),
            flags=cv2.CALIB_CB_ADAPTIVE_THRESH + cv2.CALIB_CB_NORMALIZE_IMAGE + cv2.CALIB_CB_FAST_CHECK,
        )
        if found and corners is not None:
            return True, (corners / scale).astype(np.float32)
        return False, None

    found, corners = cv2.findChessboardCornersSB(gray, (cols, rows), flags=cv2.CALIB_CB_EXHAUSTIVE)
    if not found:
        found, corners = cv2.findChessboardCorners(gray, (cols, rows), None)
        if found:
            criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 30, 0.001)
            corners = cv2.cornerSubPix(gray, corners, (11, 11), (-1, -1), criteria)
    return bool(found), corners


# Guided 15-shot checkerboard calibration plan:
# (label, x_range_frac, y_range_frac, w_range_frac)
CHECKERBOARD_SHOT_PLAN: list[tuple[str, tuple[float, float], tuple[float, float], tuple[float, float]]] = [
    ("Center, close (~35cm), flat",          (0.38, 0.62), (0.35, 0.65), (0.30, 0.85)),
    ("Center, close (~35cm), tilt left 30°", (0.35, 0.65), (0.35, 0.65), (0.26, 0.85)),
    ("Center, close (~35cm), tilt right 30°",(0.35, 0.65), (0.35, 0.65), (0.26, 0.85)),
    ("Left edge (~55cm)",                    (0.12, 0.42), (0.30, 0.70), (0.18, 0.65)),
    ("Right edge (~55cm)",                   (0.58, 0.88), (0.30, 0.70), (0.18, 0.65)),
    ("Upper half (~55cm)",                   (0.32, 0.68), (0.14, 0.44), (0.18, 0.65)),
    ("Lower half (~55cm, foreground)",       (0.32, 0.68), (0.56, 0.86), (0.18, 0.65)),
    ("Top-left corner (~60cm), tilted",      (0.12, 0.44), (0.14, 0.46), (0.16, 0.60)),
    ("Top-right corner (~60cm), tilted",     (0.56, 0.88), (0.14, 0.46), (0.16, 0.60)),
    ("Bottom-left corner (~60cm), tilted",   (0.12, 0.44), (0.54, 0.86), (0.16, 0.60)),
    ("Bottom-right corner (~60cm), tilted",  (0.56, 0.88), (0.54, 0.86), (0.16, 0.60)),
    ("Center (~65cm), tilt top BACK 30°",    (0.35, 0.65), (0.32, 0.68), (0.18, 0.62)),
    ("Center (~65cm), tilt top FORWARD 30°", (0.35, 0.65), (0.32, 0.68), (0.18, 0.62)),
    ("Farther (~90cm), left of center",      (0.20, 0.48), (0.30, 0.70), (0.11, 0.45)),
    ("Farther (~90cm), right of center",     (0.52, 0.80), (0.30, 0.70), (0.11, 0.45)),
]


def format_shot_guidance(
    shot_num: int,
    total: int,
    target_label: str,
    x_rng: tuple[float, float],
    y_rng: tuple[float, float],
    w_rng: tuple[float, float],
    corners: np.ndarray | None,
    img_w: int,
    img_h: int,
    cols: int,
    rows: int,
) -> tuple[bool, str]:
    """Evaluate live checkerboard corners against a target pose and return (is_good, status_line)."""
    prefix = f"[#{shot_num}/{total} {target_label}]"
    if corners is None:
        return False, f"{prefix} NO ({cols}x{rows} board not seen — bring all squares into frame)"

    pts = corners.reshape(-1, 2)
    x_min, y_min = float(pts[:, 0].min()), float(pts[:, 1].min())
    x_max, y_max = float(pts[:, 0].max()), float(pts[:, 1].max())
    cx, cy = 0.5 * (x_min + x_max), 0.5 * (y_min + y_max)
    bw = x_max - x_min
    cx_f, cy_f, bw_f = cx / img_w, cy / img_h, bw / img_w
    margin_px = min(x_min, y_min, img_w - 1 - x_max, img_h - 1 - y_max)

    hints: list[str] = []
    if margin_px < 12:
        hints.append("too close to frame border")
    if cx_f < x_rng[0]:
        hints.append("aim RIGHT in frame")
    elif cx_f > x_rng[1]:
        hints.append("aim LEFT in frame")
    if cy_f < y_rng[0]:
        hints.append("aim DOWN in frame")
    elif cy_f > y_rng[1]:
        hints.append("aim UP in frame")
    if bw_f < w_rng[0]:
        hints.append("move CLOSER")
    elif bw_f > w_rng[1]:
        hints.append("move BACK")

    coords = f"ALL {cols}x{rows} OK | x={cx:.0f}({cx_f*100:.0f}%) y={cy:.0f}({cy_f*100:.0f}%) w={bw:.0f}px({bw_f*100:.0f}%)"
    if not hints:
        return True, f"{prefix} {coords}  >>> GOOD! PRESS A NOW <<<"
    return False, f"{prefix} {coords}  -> {', '.join(hints)}"


def format_ground_guidance(
    corners: np.ndarray | None,
    img_w: int,
    img_h: int,
    cols: int,
    rows: int,
) -> tuple[bool, str]:
    """Evaluate live ground-pose checkerboard corners and return (is_good, status_line)."""
    prefix = "[#16 Ground Pose]"
    if corners is None:
        return False, f"{prefix} NO ({cols}x{rows} board not seen flat on ground — check glare/position)"

    pts = corners.reshape(-1, 2)
    x_min, y_min = float(pts[:, 0].min()), float(pts[:, 1].min())
    x_max, y_max = float(pts[:, 0].max()), float(pts[:, 1].max())
    cx, cy = 0.5 * (x_min + x_max), 0.5 * (y_min + y_max)
    bw, bh = x_max - x_min, y_max - y_min
    margin_px = min(x_min, y_min, img_w - 1 - x_max, img_h - 1 - y_max)

    # Nearest-left inner corner (largest y, smallest x among bottom row)
    pts2d = corners.reshape(rows, cols, 2)
    if pts2d[0, :, 1].mean() < pts2d[-1, :, 1].mean():
        pts2d = pts2d[::-1, :, :]
    if pts2d[0, 0, 0] > pts2d[0, -1, 0]:
        pts2d = pts2d[:, ::-1, :]
    nl_x, nl_y = float(pts2d[0, 0, 0]), float(pts2d[0, 0, 1])

    hints: list[str] = []
    if margin_px < 12:
        hints.append("too close to frame edge")
    if bw < bh * 1.1:
        hints.append("rotate LANDSCAPE (10 squares wide)")
    if cy / img_h < 0.30:
        hints.append("board too far — move closer")

    coords = f"ALL {cols}x{rows} OK | center=({cx:.0f},{cy:.0f}) near-left=({nl_x:.0f},{nl_y:.0f}) box={bw:.0f}x{bh:.0f}px"
    if not hints:
        return True, f"{prefix} {coords}  >>> GOOD! PRESS A NOW <<<"
    return False, f"{prefix} {coords}  -> {', '.join(hints)}"


class MountedPiCamera:
    """Exact runtime Raspberry Pi Camera Module 3 Wide capture (matches vision.py)."""

    def __init__(self, camera_num: int = 0, rotate_180: bool = True):
        self.camera_num = camera_num
        self.rotate_180 = rotate_180
        self.camera = None

    def __enter__(self) -> "MountedPiCamera":
        try:
            from libcamera import Transform
            from picamera2 import Picamera2
        except ImportError as exc:
            raise RuntimeError(
                "Picamera2/libcamera not installed. Run capture modes on the Raspberry Pi 5 "
                "(and stop sidewalkpilot-rpi-car.service first so the camera is free)."
            ) from exc

        self.camera = Picamera2(camera_num=self.camera_num)
        config_kwargs: dict[str, Any] = {
            "main": {"size": (1280, 720), "format": "BGR888"},
            "sensor": {"output_size": (2304, 1296), "bit_depth": 10},
            "controls": {"FrameRate": 30.0},
            "transform": Transform(hflip=self.rotate_180, vflip=self.rotate_180),
        }
        self.camera.configure(self.camera.create_video_configuration(**config_kwargs))
        self.camera.start()
        time.sleep(0.5)
        return self

    def capture_bgr(self) -> np.ndarray:
        frame = self.camera.capture_array()
        if frame is None:
            raise RuntimeError("Pi camera returned an empty frame")
        return frame

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.camera is not None:
            try:
                self.camera.stop()
            except Exception:
                pass
            try:
                self.camera.close()
            except Exception:
                pass
            self.camera = None


class XboxCaptureTrigger:
    """Waits for Xbox button A (button 0) capture, X (button 3) undo, or B (button 1) quit."""

    def __init__(
        self,
        capture_button: int = 0,
        cancel_button: int = 1,
        undo_button: int = 2,
        use_keyboard: bool = False,
    ):
        self.capture_button = capture_button
        self.cancel_button = cancel_button
        self.undo_button = undo_button
        self.use_keyboard = use_keyboard
        self._pygame = None
        self._joy = None
        self._last_press = 0.0

    def __enter__(self) -> "XboxCaptureTrigger":
        if self.use_keyboard:
            return self
        if not os.environ.get("DISPLAY"):
            os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
        try:
            import pygame
        except ImportError as exc:
            raise RuntimeError("pygame is required for Xbox controller capture (or pass --keyboard).") from exc

        pygame.init()
        pygame.joystick.init()
        if pygame.joystick.get_count() == 0:
            pygame.quit()
            raise RuntimeError("No Xbox/joystick controller detected. Connect it or pass --keyboard.")
        # Keep reference on self! If the Joystick object is GC'd, SDL closes it and stops events.
        self._joy = pygame.joystick.Joystick(0)
        self._joy.init()
        print(
            f"Xbox controller ready: {self._joy.get_name()} "
            f"(A=btn {self.capture_button} capture, X=btn {self.undo_button} undo last, B=btn {self.cancel_button} quit)",
            flush=True,
        )
        self._pygame = pygame
        return self

    def wait_for_action(
        self,
        prompt: str,
        on_tick: Callable[[], None] | None = None,
        tick_sec: float = 1.0,
    ) -> str:
        """Block until user presses capture ('capture'), undo ('undo'), or cancel ('cancel')."""
        print(prompt, flush=True)
        last_tick = 0.0

        if self.use_keyboard:
            print("  (Enter = capture, u + Enter = undo last, q + Enter = quit)", flush=True)
            while True:
                now = time.monotonic()
                if on_tick is not None and (now - last_tick) >= tick_sec:
                    last_tick = now
                    on_tick()
                ready, _, _ = select.select([sys.stdin], [], [], 0.05)
                if ready:
                    line = sys.stdin.readline().strip().lower()
                    if line == "q":
                        return "cancel"
                    if line == "u":
                        return "undo"
                    return "capture"

        pygame = self._pygame
        joy = self._joy
        pygame.event.clear()
        prev_cap = bool(joy.get_button(self.capture_button))
        prev_can = bool(joy.get_button(self.cancel_button))
        prev_undo = bool(joy.get_button(self.undo_button)) if self.undo_button < joy.get_numbuttons() else False
        while True:
            for event in pygame.event.get():
                if event.type == pygame.JOYBUTTONDOWN:
                    now = time.monotonic()
                    if now - self._last_press < 0.35:
                        continue
                    if event.button == self.capture_button:
                        self._last_press = now
                        return "capture"
                    if event.button == self.undo_button:
                        self._last_press = now
                        return "undo"
                    if event.button == self.cancel_button:
                        self._last_press = now
                        return "cancel"
                    print(
                        f"  [controller] pressed button {event.button} "
                        f"(A={self.capture_button} capture, X={self.undo_button} undo, B={self.cancel_button} quit)",
                        flush=True,
                    )

            # Edge-detect fallback via direct joystick state polling
            cur_cap = bool(joy.get_button(self.capture_button))
            cur_can = bool(joy.get_button(self.cancel_button))
            cur_undo = bool(joy.get_button(self.undo_button)) if self.undo_button < joy.get_numbuttons() else False
            now = time.monotonic()
            if cur_cap and not prev_cap and (now - self._last_press) >= 0.35:
                self._last_press = now
                return "capture"
            if cur_undo and not prev_undo and (now - self._last_press) >= 0.35:
                self._last_press = now
                return "undo"
            if cur_can and not prev_can and (now - self._last_press) >= 0.35:
                self._last_press = now
                return "cancel"
            prev_cap, prev_can, prev_undo = cur_cap, cur_can, cur_undo

            # Also allow Enter / u / q over SSH as a handy backup
            if sys.stdin.isatty():
                ready, _, _ = select.select([sys.stdin], [], [], 0.0)
                if ready:
                    line = sys.stdin.readline().strip().lower()
                    if line == "q":
                        return "cancel"
                    if line == "u":
                        return "undo"
                    return "capture"

            if on_tick is not None and (now - last_tick) >= tick_sec:
                last_tick = now
                on_tick()
            time.sleep(0.02)

    def __exit__(self, exc_type, exc, tb) -> None:
        self._joy = None
        if self._pygame is not None:
            try:
                self._pygame.quit()
            except Exception:
                pass
            self._pygame = None


def capture_and_calibrate_checkerboard(
    capture_dir: Path,
    count: int,
    cols: int,
    rows: int,
    square_mm: float,
    output_path: Path,
    base_calibration: Path | None,
    camera: MountedPiCamera,
    trigger: XboxCaptureTrigger,
    fresh: bool = False,
) -> dict[str, Any]:
    """Capture `count` verified checkerboard shots with Xbox A, then solve intrinsics.

    Keeps existing cb_*.jpg shots by default so nothing is accidentally wiped; pass
    fresh=True (--fresh) to start from scratch. Press X anytime to undo the last shot.
    """
    capture_dir.mkdir(parents=True, exist_ok=True)
    if fresh:
        for old in capture_dir.glob("cb_*.jpg"):
            old.unlink()
        saved = 0
    else:
        existing = sorted(capture_dir.glob("cb_*.jpg"))
        saved = len(existing)
        if saved > 0:
            print(f"\nKeeping {saved} existing shots in {capture_dir} (pass --fresh to restart from #1).")

    print(f"\n=== Checkerboard Intrinsics Capture ({count} valid shots, {cols}x{rows} inner corners) ===")
    print("Controls: A = capture, X = undo last shot, B = quit.\n")

    while saved < count:
        target_label, x_rng, y_rng, w_rng = CHECKERBOARD_SHOT_PLAN[saved % len(CHECKERBOARD_SHOT_PLAN)]

        def _tick() -> None:
            preview_bgr = camera.capture_bgr()
            preview_gray = cv2.cvtColor(preview_bgr, cv2.COLOR_BGR2GRAY)
            ok, preview_corners = detect_checkerboard_corners(preview_gray, cols, rows, fast=True)
            _, line = format_shot_guidance(
                saved + 1,
                count,
                target_label,
                x_rng,
                y_rng,
                w_rng,
                preview_corners if ok else None,
                preview_gray.shape[1],
                preview_gray.shape[0],
                cols,
                rows,
            )
            print("  " + line, flush=True)

        action = trigger.wait_for_action(
            f"\n--- Shot {saved + 1}/{count}: {target_label} (A=capture, X=undo last, B=quit) ---",
            on_tick=_tick,
            tick_sec=1.0,
        )
        if action == "cancel":
            raise KeyboardInterrupt("Cancelled by user (button B)")
        if action == "undo":
            if saved == 0:
                print("  (Nothing to undo yet — still on Shot #1.)", flush=True)
            else:
                prev_path = capture_dir / f"cb_{saved:02d}.jpg"
                if prev_path.exists():
                    prev_path.unlink()
                saved -= 1
                print(f"  ↩ UNDONE! Deleted {prev_path.name} — redoing Shot {saved + 1}/{count}.", flush=True)
            continue

        bgr = camera.capture_bgr()
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        found, full_corners = detect_checkerboard_corners(gray, cols, rows, fast=False)
        if not found or full_corners is None:
            print("  ✗ Checkerboard NOT detected at full res — hold steady until it says GOOD, then press A.", flush=True)
            continue

        pts = full_corners.reshape(-1, 2)
        cx, cy = float(pts[:, 0].mean()), float(pts[:, 1].mean())
        saved += 1
        img_path = capture_dir / f"cb_{saved:02d}.jpg"
        cv2.imwrite(str(img_path), bgr)
        print(
            f"  ✓ SAVED [{saved}/{count}] {img_path.name} "
            f"(x={cx:.0f}({cx/gray.shape[1]*100:.0f}%) y={cy:.0f}({cy/gray.shape[0]*100:.0f}%) — press X to undo)",
            flush=True,
        )

    print("\nAll shots captured! Solving lens intrinsics...", flush=True)
    return calibrate_intrinsics_from_checkerboard(
        capture_dir, cols, rows, square_mm, output_path, base_calibration
    )


def capture_and_calibrate_ground(
    capture_dir: Path,
    calibration_path: Path,
    cols: int,
    rows: int,
    square_mm: float,
    board_origin_lateral_m: float,
    board_origin_forward_m: float,
    output_path: Path,
    camera: MountedPiCamera,
    trigger: XboxCaptureTrigger,
) -> dict[str, Any]:
    """Capture one verified ground-plane checkerboard shot with Xbox A, then solve extrinsics."""
    capture_dir.mkdir(parents=True, exist_ok=True)
    print(f"\n=== Ground-Plane Pose Capture ({cols}x{rows} inner corners) ===")
    print(
        f"Lay the checkerboard FLAT on the ground ahead of the parked car with its nearest-left inner corner at\n"
        f"  lateral = {board_origin_lateral_m:+.3f} m (left=-, right=+), forward = {board_origin_forward_m:.3f} m.\n"
    )

    ground_path = capture_dir / "ground_pose.jpg"
    while True:
        def _ground_tick() -> None:
            preview_bgr = camera.capture_bgr()
            preview_gray = cv2.cvtColor(preview_bgr, cv2.COLOR_BGR2GRAY)
            ok, preview_corners = detect_checkerboard_corners(preview_gray, cols, rows, fast=True)
            _, line = format_ground_guidance(
                preview_corners if ok else None,
                preview_gray.shape[1],
                preview_gray.shape[0],
                cols,
                rows,
            )
            print("  " + line, flush=True)

        action = trigger.wait_for_action(
            "\n--- Shot #16 (Ground Pose): Lay board flat & landscape, press A when GOOD (B to quit) ---",
            on_tick=_ground_tick,
            tick_sec=1.0,
        )
        if action == "cancel":
            raise KeyboardInterrupt("Cancelled by user (button B)")

        bgr = camera.capture_bgr()
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        found, _ = detect_checkerboard_corners(gray, cols, rows, fast=False)
        if not found:
            print("  ✗ Ground checkerboard NOT detected at full res — adjust lighting/position and press A again.", flush=True)
            continue

        cv2.imwrite(str(ground_path), bgr)
        print(f"  ✓ SAVED {ground_path.name} (all {cols}x{rows} corners verified!)", flush=True)
        break

    print("\nSolving camera-to-ground pose...", flush=True)
    return calibrate_ground_pose(
        ground_path,
        calibration_path,
        cols,
        rows,
        square_mm,
        board_origin_lateral_m,
        board_origin_forward_m,
        output_path,
    )


def capture_and_calibrate_quick_ground(
    capture_dir: Path,
    calibration_path: Path,
    cols: int,
    rows: int,
    square_mm: float,
    output_path: Path,
    camera: MountedPiCamera,
    zero_yaw: bool = False,
    steady_frames_needed: int = 2,
    trigger: XboxCaptureTrigger | None = None,
) -> dict[str, Any]:
    """Zero-ruler ground-pose capture: auto-snaps as soon as the flat board is steady."""
    capture_dir.mkdir(parents=True, exist_ok=True)
    cal = json.loads(calibration_path.read_text())
    k_mat = np.array(cal["intrinsics"]["K"], dtype=np.float64)
    dist = np.array(cal["intrinsics"]["dist"], dtype=np.float64)
    ground_path = capture_dir / "ground_pose.jpg"

    mode_label = "TOSS-ANYWHERE (--zero-yaw)" if zero_yaw else "TILE-LINE (no ruler)"
    print(f"\n=== Quick Ground-Plane Pose Capture [{mode_label}] ({cols}x{rows} inner corners) ===")
    if zero_yaw:
        print("1. Drop the checkerboard FLAT anywhere on the floor where the camera sees all squares (any angle, any distance).")
        print("2. Step back — it auto-captures as soon as the board holds steady for ~1 second! (Ctrl+C to quit)\n")
    else:
        print("1. Park the car's wheels straight along ANY floor tile seam / wood plank / wall line.")
        print("2. Drop the checkerboard FLAT in front of the car with its edge parallel to that same line (NO ruler needed!).")
        print("3. Step back — it auto-captures as soon as the board holds steady for ~1 second! (Ctrl+C to quit)\n")

    if trigger is not None:
        while True:
            def _tick() -> None:
                preview_bgr = camera.capture_bgr()
                preview_gray = cv2.cvtColor(preview_bgr, cv2.COLOR_BGR2GRAY)
                ok, preview_corners = detect_checkerboard_corners(preview_gray, cols, rows, fast=True)
                if not ok or preview_corners is None:
                    print(f"  [Quick Ground] waiting for {cols}x{rows} flat board...", flush=True)
                    return
                try:
                    live = solve_ground_extrinsics_from_corners(
                        preview_corners, k_mat, dist, cols, rows, square_mm, ruler_free=True, zero_yaw=zero_yaw
                    )
                    print(
                        f"  [Quick Ground] GOOD! h={live['height_m']:.3f}m pitch={live['pitch_deg']:.1f}deg "
                        f"roll={live['roll_deg']:.1f}deg yaw={live['yaw_deg']:.1f}deg  >>> PRESS A / ENTER <<<",
                        flush=True,
                    )
                except Exception as exc:
                    print(f"  [Quick Ground] board seen, adjusting ({exc})", flush=True)

            action = trigger.wait_for_action(
                "\n--- Quick Ground (manual trigger): Press A / Enter when GOOD (B to quit) ---",
                on_tick=_tick,
                tick_sec=0.7,
            )
            if action == "cancel":
                raise KeyboardInterrupt("Cancelled by user (button B)")
            bgr = camera.capture_bgr()
            gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
            found, _ = detect_checkerboard_corners(gray, cols, rows, fast=False)
            if not found:
                print("  ✗ Full-res corners not detected — hold steady and try again.", flush=True)
                continue
            cv2.imwrite(str(ground_path), bgr)
            print(f"  ✓ SAVED {ground_path.name}", flush=True)
            break
    else:
        steady = 0
        prev_pts: np.ndarray | None = None
        while True:
            bgr = camera.capture_bgr()
            gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
            ok, preview_corners = detect_checkerboard_corners(gray, cols, rows, fast=True)
            if not ok or preview_corners is None:
                steady = 0
                prev_pts = None
                print(f"  [Quick Ground] waiting for {cols}x{rows} flat board...", flush=True)
                time.sleep(0.5)
                continue

            pts = preview_corners.reshape(-1, 2)
            x_min, y_min = float(pts[:, 0].min()), float(pts[:, 1].min())
            x_max, y_max = float(pts[:, 0].max()), float(pts[:, 1].max())
            margin_px = min(x_min, y_min, gray.shape[1] - 1 - x_max, gray.shape[0] - 1 - y_max)
            bw, bh = x_max - x_min, y_max - y_min
            if margin_px < 10:
                steady = 0
                prev_pts = None
                print("  [Quick Ground] board too close to frame border — nudge slightly inward", flush=True)
                time.sleep(0.5)
                continue
            if not zero_yaw and bw < bh * 1.1:
                steady = 0
                prev_pts = None
                print("  [Quick Ground] rotate board LANDSCAPE (10 squares wide) parallel to tile line", flush=True)
                time.sleep(0.5)
                continue

            moved_px = (
                float(np.linalg.norm(pts - prev_pts, axis=1).mean())
                if (prev_pts is not None and prev_pts.shape == pts.shape)
                else 0.0
            )
            if prev_pts is not None and moved_px < 4.0:
                steady += 1
            else:
                steady = 1
            prev_pts = pts.copy()

            try:
                live = solve_ground_extrinsics_from_corners(
                    preview_corners, k_mat, dist, cols, rows, square_mm, ruler_free=True, zero_yaw=zero_yaw
                )
                print(
                    f"  [Quick Ground] ALL {cols}x{rows} OK | h={live['height_m']:.3f}m "
                    f"pitch={live['pitch_deg']:.1f}deg roll={live['roll_deg']:.1f}deg yaw={live['yaw_deg']:.1f}deg "
                    f"| steady {steady}/{steady_frames_needed}",
                    flush=True,
                )
            except Exception as exc:
                steady = 0
                print(f"  [Quick Ground] pose check retrying ({exc})", flush=True)
                time.sleep(0.5)
                continue

            if steady >= steady_frames_needed:
                full_bgr = camera.capture_bgr()
                full_gray = cv2.cvtColor(full_bgr, cv2.COLOR_BGR2GRAY)
                found_full, _ = detect_checkerboard_corners(full_gray, cols, rows, fast=False)
                if found_full:
                    cv2.imwrite(str(ground_path), full_bgr)
                    print(
                        f"  ✓ AUTO-CAPTURED {ground_path.name} (all {cols}x{rows} corners verified at full res!)",
                        flush=True,
                    )
                    break
                steady = 0
                print("  ✗ Full-res verify missed — keep board flat and steady...", flush=True)
            time.sleep(0.5)

    print("\nSolving zero-ruler camera-to-ground pose...", flush=True)
    return calibrate_ground_pose(
        ground_path,
        calibration_path,
        cols,
        rows,
        square_mm,
        0.0,
        0.0,
        output_path,
        ruler_free=True,
        zero_yaw=zero_yaw,
    )


def main() -> None:
    configs_dir = Path(__file__).resolve().parents[1] / "configs"
    series5_dir = Path(__file__).resolve().parents[2]
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--mode",
        choices=(
            "provisional",
            "checkerboard",
            "ground",
            "print-board",
            "capture-checkerboard",
            "capture-ground",
            "capture-all",
            "quick-ground",
        ),
        required=True,
    )
    p.add_argument("--output", type=Path, default=configs_dir / "step2_calibration_provisional.json")
    p.add_argument("--images-dir", type=Path, help="Folder of checkerboard photos (--mode checkerboard)")
    p.add_argument("--ground-image", type=Path, help="Single ground-plane checkerboard photo (--mode ground)")
    p.add_argument(
        "--base-calibration",
        type=Path,
        default=configs_dir / "step2_calibration_provisional.json",
        help="Existing calibration JSON to update",
    )
    p.add_argument(
        "--capture-dir",
        type=Path,
        default=series5_dir / "reviews" / "calibration_captures",
        help="Where interactive capture modes save JPEGs",
    )
    p.add_argument("--count", type=int, default=15, help="Number of checkerboard shots in capture mode")
    p.add_argument("--resume", action="store_true", help="(Now default) Keep existing cb_*.jpg shots")
    p.add_argument("--fresh", action="store_true", help="Delete existing cb_*.jpg shots and restart from #1")
    p.add_argument("--capture-button", type=int, default=0, help="Controller button index for capture (0 = A)")
    p.add_argument("--undo-button", type=int, default=2, help="Controller button index to undo last shot (2 = X)")
    p.add_argument("--cancel-button", type=int, default=1, help="Controller button index for cancel (1 = B)")
    p.add_argument("--keyboard", action="store_true", help="Use Enter key instead of controller")
    p.add_argument(
        "--ruler-free",
        action="store_true",
        help="Ignore board X/Z distances and lock ground origin directly under camera lens (--mode ground)",
    )
    p.add_argument(
        "--zero-yaw",
        action="store_true",
        help="Toss-anywhere mode: solve exact height/pitch/roll from floor plane and lock yaw=0 deg",
    )
    p.add_argument(
        "--manual",
        action="store_true",
        help="In --mode quick-ground, wait for A/Enter instead of auto-capturing when steady",
    )
    p.add_argument("--cols", type=int, default=9, help="Inner corners horizontally")
    p.add_argument("--rows", type=int, default=6, help="Inner corners vertically")
    p.add_argument("--square-mm", type=float, default=25.0, help="Square edge length in mm")
    p.add_argument("--board-lateral-m", type=float, default=-0.10, help="Nearest-left inner corner X (right=+)")
    p.add_argument("--board-forward-m", type=float, default=0.50, help="Nearest-left inner corner Z (forward=+)")
    p.add_argument("--vehicle-width-m", type=float, default=0.195)
    p.add_argument("--wheel-diameter-m", type=float, default=0.070)
    p.add_argument("--wheelbase-m", type=float, default=0.230)
    p.add_argument("--camera-height-m", type=float, default=0.200)
    p.add_argument("--camera-forward-offset-m", type=float, default=0.195)
    p.add_argument("--camera-pitch-deg", type=float, default=24.0)
    p.add_argument("--safety-margin-m", type=float, default=0.060)
    args = p.parse_args()

    if args.mode == "provisional":
        cal = build_provisional_calibration(
            vehicle_width_m=args.vehicle_width_m,
            wheel_diameter_m=args.wheel_diameter_m,
            wheelbase_m=args.wheelbase_m,
            camera_height_m=args.camera_height_m,
            camera_forward_from_rear_axle_m=args.camera_forward_offset_m,
            camera_pitch_deg=args.camera_pitch_deg,
            safety_margin_m=args.safety_margin_m,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(cal, indent=2) + "\n")
        print(f"Wrote provisional calibration -> {args.output}")
    elif args.mode == "checkerboard":
        if not args.images_dir:
            p.error("--images-dir is required for --mode checkerboard")
        calibrate_intrinsics_from_checkerboard(
            args.images_dir, args.cols, args.rows, args.square_mm, args.output, args.base_calibration
        )
    elif args.mode == "ground":
        if not args.ground_image or not args.base_calibration:
            p.error("--ground-image and --base-calibration are required for --mode ground")
        calibrate_ground_pose(
            args.ground_image,
            args.base_calibration,
            args.cols,
            args.rows,
            args.square_mm,
            args.board_lateral_m,
            args.board_forward_m,
            args.output,
            ruler_free=args.ruler_free or args.zero_yaw,
            zero_yaw=args.zero_yaw,
        )
    elif args.mode == "print-board":
        generate_printable_checkerboard(args.cols, args.rows, args.square_mm, args.output)
    elif args.mode == "quick-ground":
        out_path = (
            configs_dir / "step2_calibration_measured.json"
            if args.output == configs_dir / "step2_calibration_provisional.json"
            else args.output
        )
        base_cal = out_path if out_path.exists() else args.base_calibration
        try:
            with MountedPiCamera() as cam:
                if args.manual:
                    with XboxCaptureTrigger(
                        capture_button=args.capture_button,
                        cancel_button=args.cancel_button,
                        undo_button=args.undo_button,
                        use_keyboard=args.keyboard,
                    ) as trig:
                        capture_and_calibrate_quick_ground(
                            args.capture_dir,
                            base_cal,
                            args.cols,
                            args.rows,
                            args.square_mm,
                            out_path,
                            cam,
                            zero_yaw=args.zero_yaw,
                            trigger=trig,
                        )
                else:
                    capture_and_calibrate_quick_ground(
                        args.capture_dir,
                        base_cal,
                        args.cols,
                        args.rows,
                        args.square_mm,
                        out_path,
                        cam,
                        zero_yaw=args.zero_yaw,
                        trigger=None,
                    )
        except KeyboardInterrupt as exc:
            print(f"\nStopped: {exc}")
    elif args.mode in ("capture-checkerboard", "capture-ground", "capture-all"):
        out_path = (
            configs_dir / "step2_calibration_measured.json"
            if args.output == configs_dir / "step2_calibration_provisional.json"
            else args.output
        )
        try:
            with MountedPiCamera() as cam, XboxCaptureTrigger(
                capture_button=args.capture_button,
                cancel_button=args.cancel_button,
                undo_button=args.undo_button,
                use_keyboard=args.keyboard,
            ) as trig:
                if args.mode == "capture-checkerboard":
                    capture_and_calibrate_checkerboard(
                        args.capture_dir / "checkerboard",
                        args.count,
                        args.cols,
                        args.rows,
                        args.square_mm,
                        out_path,
                        args.base_calibration,
                        cam,
                        trig,
                        fresh=args.fresh,
                    )
                elif args.mode == "capture-ground":
                    base_cal = out_path if out_path.exists() else args.base_calibration
                    capture_and_calibrate_ground(
                        args.capture_dir,
                        base_cal,
                        args.cols,
                        args.rows,
                        args.square_mm,
                        args.board_lateral_m,
                        args.board_forward_m,
                        out_path,
                        cam,
                        trig,
                    )
                else:  # capture-all
                    capture_and_calibrate_checkerboard(
                        args.capture_dir / "checkerboard",
                        args.count,
                        args.cols,
                        args.rows,
                        args.square_mm,
                        out_path,
                        args.base_calibration,
                        cam,
                        trig,
                        fresh=args.fresh,
                    )
                    capture_and_calibrate_ground(
                        args.capture_dir,
                        out_path,
                        args.cols,
                        args.rows,
                        args.square_mm,
                        args.board_lateral_m,
                        args.board_forward_m,
                        out_path,
                        cam,
                        trig,
                    )
        except KeyboardInterrupt as exc:
            print(f"\nStopped: {exc}")


if __name__ == "__main__":
    main()
