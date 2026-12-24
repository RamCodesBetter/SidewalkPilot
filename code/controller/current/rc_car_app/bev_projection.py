"""Step 2 of the Series 5 path-planning pipeline: metric BEV projection & free-space inflation.

Implements Decisions 7 and 12 from the Series 5 Decision Register:
  - Maps Step 1 cleaned binary sidewalk masks and softmax probabilities from the
    1280x720 camera view into a metric vehicle-centered bird's-eye-view (BEV) grid
    using camera intrinsics (K, dist) and ground-plane extrinsics (rvec, tvec).
  - Preserves explicit unknown / occupied / inflated-margin / unreachable-free /
    reachable-safe-free states so unseen regions are never assumed drivable.
  - Inflates non-drivable space by half the measured vehicle width plus safety margin
    using exact metric Euclidean clearance (cv2.distanceTransform).
  - Selects only the connected safe free-space component reachable from the vehicle's
    projected starting corridor and validates minimum reachable geometry.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import time
from typing import Any

import cv2
import numpy as np

# Explicit 5-state BEV cell codes
BEV_UNKNOWN = 0
BEV_OCCUPIED = 1
BEV_INFLATED_MARGIN = 2
BEV_UNREACHABLE_FREE = 3
BEV_SAFE_FREE = 4

STATE_NAMES = {
    BEV_UNKNOWN: "unknown",
    BEV_OCCUPIED: "occupied",
    BEV_INFLATED_MARGIN: "inflated_margin",
    BEV_UNREACHABLE_FREE: "unreachable_free",
    BEV_SAFE_FREE: "safe_free",
}


@dataclass(frozen=True)
class BevGridSpec:
    """Metric bird's-eye-view grid definition.

    Row 0 is farthest ahead (+forward_max_m); row H-1 is closest (+forward_min_m).
    Col 0 is leftmost (-lateral_half_m); col W-1 is rightmost (+lateral_half_m).
    """

    forward_min_m: float = 0.0
    forward_max_m: float = 5.0
    lateral_half_m: float = 2.5
    resolution_m: float = 0.02
    min_reachable_length_m: float = 0.50
    anchor_box_forward_span_m: float = 0.85
    anchor_box_lateral_half_m: float = 0.35
    max_anchor_fallback_dist_m: float = 0.65

    @property
    def height(self) -> int:
        return int(round((self.forward_max_m - self.forward_min_m) / self.resolution_m))

    @property
    def width(self) -> int:
        return int(round((2.0 * self.lateral_half_m) / self.resolution_m))

    def cell_to_metric(self, row: float, col: float) -> tuple[float, float]:
        """Return (lateral_m, forward_m) for a BEV (row, col)."""
        fwd = self.forward_max_m - (row + 0.5) * self.resolution_m
        lat = -self.lateral_half_m + (col + 0.5) * self.resolution_m
        return lat, fwd

    def metric_to_cell(self, lateral_m: float, forward_m: float) -> tuple[float, float]:
        """Return floating (row, col) for a ground point (lateral_m, forward_m)."""
        row = (self.forward_max_m - forward_m) / self.resolution_m - 0.5
        col = (lateral_m + self.lateral_half_m) / self.resolution_m - 0.5
        return row, col


def compute_monotonic_r2_limit(dist: np.ndarray) -> float:
    """Return the largest normalized radius squared r^2 where Brown-Conrady radial distortion
    f(r) = r * (1 + k1*r^2 + k2*r^4 + k3*r^6) remains strictly increasing and positive.

    Prevents wide-angle polynomial foldback (e.g. negative k3) from mapping far-outside-FOV
    ground points back into the center of the camera image.
    """
    d = np.asarray(dist, dtype=np.float64).ravel()
    k1 = float(d[0]) if d.size > 0 else 0.0
    k2 = float(d[1]) if d.size > 1 else 0.0
    k3 = float(d[4]) if d.size > 4 else 0.0
    if k1 == 0.0 and k2 == 0.0 and k3 == 0.0:
        return 100.0
    r2 = np.linspace(0.0, 16.0, 16001)
    scale = 1.0 + k1 * r2 + k2 * (r2 ** 2) + k3 * (r2 ** 3)
    df_dr = 1.0 + 3.0 * k1 * r2 + 5.0 * k2 * (r2 ** 2) + 7.0 * k3 * (r2 ** 3)
    bad = np.flatnonzero((df_dr <= 0.05) | (scale <= 0.1))
    return float(r2[bad[0]]) if bad.size else 16.0


class BevProjector:
    """Precomputed camera-to-BEV lookup projector and free-space inflation engine."""

    def __init__(self, calibration: dict[str, Any], grid: BevGridSpec = BevGridSpec()):
        self.calibration = calibration
        self.grid = grid

        self.image_w, self.image_h = [int(v) for v in calibration["image_size"]]
        self.K = np.array(calibration["intrinsics"]["K"], dtype=np.float64)
        self.dist = np.array(calibration["intrinsics"]["dist"], dtype=np.float64).reshape(-1)
        self.r2_max_mono = compute_monotonic_r2_limit(self.dist)
        self.rvec = np.array(calibration["extrinsics"]["rvec"], dtype=np.float64).reshape(3, 1)
        self.tvec = np.array(calibration["extrinsics"]["tvec"], dtype=np.float64).reshape(3, 1)
        self.R, _ = cv2.Rodrigues(self.rvec)

        veh = calibration["vehicle"]
        self.vehicle_width_m = float(veh["width_m"])
        self.wheel_diameter_m = float(veh.get("wheel_diameter_m", 0.070))
        self.wheelbase_m = float(veh.get("wheelbase_m", 0.215))
        self.safety_margin_m = float(veh.get("safety_margin_m", 0.060))
        self.inflation_radius_m = self.vehicle_width_m / 2.0 + self.safety_margin_m

        # Precompute exact backward-warp LUT from BEV cells -> raw camera pixels
        gh, gw = grid.height, grid.width
        rows = np.arange(gh, dtype=np.float64)
        cols = np.arange(gw, dtype=np.float64)
        col_grid, row_grid = np.meshgrid(cols, rows)

        self.lat_grid = (-grid.lateral_half_m + (col_grid + 0.5) * grid.resolution_m).astype(np.float32)
        self.fwd_grid = (grid.forward_max_m - (row_grid + 0.5) * grid.resolution_m).astype(np.float32)

        pts_ground = np.stack(
            [self.lat_grid.ravel(), np.zeros(gh * gw, dtype=np.float32), self.fwd_grid.ravel()],
            axis=1,
        ).astype(np.float64)

        pts_cam = (self.R @ pts_ground.T + self.tvec).T
        z_cam = pts_cam[:, 2].reshape(gh, gw)
        safe_z = np.where(z_cam > 0.05, z_cam, 1.0)
        x_norm = pts_cam[:, 0].reshape(gh, gw) / safe_z
        y_norm = pts_cam[:, 1].reshape(gh, gw) / safe_z
        r2_norm = x_norm ** 2 + y_norm ** 2

        uv, _ = cv2.projectPoints(pts_ground, self.rvec, self.tvec, self.K, self.dist)
        uv = uv.reshape(gh, gw, 2)
        u = uv[:, :, 0]
        v = uv[:, :, 1]

        # Valid ground projection: strictly in front of camera, inside monotonic lens cone, and within image bounds
        in_fov = (
            (z_cam > 0.05)
            & (r2_norm <= self.r2_max_mono)
            & np.isfinite(u)
            & np.isfinite(v)
            & (u >= 0.0)
            & (u <= self.image_w - 1.0)
            & (v >= 0.0)
            & (v <= self.image_h - 1.0)
        )
        self.in_fov_mask = in_fov
        self.map_x = np.where(in_fov, u, -1.0).astype(np.float32)
        self.map_y = np.where(in_fov, v, -1.0).astype(np.float32)

        # Closest visible ground distance along centerline (camera bumper blind zone)
        center_col = gw // 2
        center_vis_rows = np.flatnonzero(in_fov[:, center_col])
        if center_vis_rows.size:
            nearest_row = int(center_vis_rows.max())
            self.blind_zone_forward_m = float(self.fwd_grid[nearest_row, center_col])
        else:
            self.blind_zone_forward_m = float(grid.forward_max_m)

        # Static geometry depends only on fixed calibration; precompute once at startup.
        res = grid.resolution_m
        if (~self.in_fov_mask).any():
            fov_dist_px = cv2.distanceTransform(self.in_fov_mask.astype(np.uint8), cv2.DIST_L2, 5)
            self._fov_clearance_m = (fov_dist_px * res).astype(np.float32)
        else:
            self._fov_clearance_m = np.full(self.in_fov_mask.shape, 10.0, dtype=np.float32)
        fwd_lo = self.blind_zone_forward_m
        fwd_hi = self.blind_zone_forward_m + grid.anchor_box_forward_span_m
        self._anchor_box = (
            (self.fwd_grid >= fwd_lo)
            & (self.fwd_grid <= fwd_hi)
            & (np.abs(self.lat_grid) <= grid.anchor_box_lateral_half_m)
        )
        self._dist_to_start = np.hypot(self.lat_grid, self.fwd_grid - fwd_lo).astype(np.float32)
        self._scaled_maps: dict[tuple[int, int], tuple[np.ndarray, np.ndarray]] = {
            (self.image_h, self.image_w): (self.map_x, self.map_y),
        }

    def _maps_for_shape(self, shape_hw: tuple[int, int]) -> tuple[np.ndarray, np.ndarray]:
        """Return (map_x, map_y) LUT scaled to `shape_hw`, preserving exact pixel centers."""
        if shape_hw in self._scaled_maps:
            return self._scaled_maps[shape_hw]
        in_h, in_w = int(shape_hw[0]), int(shape_hw[1])
        sx = float(in_w) / float(self.image_w)
        sy = float(in_h) / float(self.image_h)
        mx = np.where(
            self.in_fov_mask,
            np.clip((self.map_x + 0.5) * sx - 0.5, 0.0, float(in_w - 1)),
            -1.0,
        ).astype(np.float32)
        my = np.where(
            self.in_fov_mask,
            np.clip((self.map_y + 0.5) * sy - 0.5, 0.0, float(in_h - 1)),
            -1.0,
        ).astype(np.float32)
        self._scaled_maps[shape_hw] = (mx, my)
        return mx, my

    @classmethod
    def from_json(cls, calibration_path: Path, grid: BevGridSpec = BevGridSpec()) -> "BevProjector":
        return cls(json.loads(Path(calibration_path).read_text()), grid=grid)

    def project_ground_points(
        self, lateral_m: np.ndarray, forward_m: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Project ground points (lateral_m, forward_m) -> (u, v, valid_bool) in camera pixels."""
        lat = np.asarray(lateral_m, dtype=np.float64).ravel()
        fwd = np.asarray(forward_m, dtype=np.float64).ravel()
        pts = np.stack([lat, np.zeros_like(lat), fwd], axis=1)
        pts_cam = (self.R @ pts.T + self.tvec).T
        safe_z = np.where(pts_cam[:, 2] > 0.05, pts_cam[:, 2], 1.0)
        r2_norm = (pts_cam[:, 0] / safe_z) ** 2 + (pts_cam[:, 1] / safe_z) ** 2
        uv, _ = cv2.projectPoints(pts, self.rvec, self.tvec, self.K, self.dist)
        uv = uv.reshape(-1, 2)
        u, v = uv[:, 0], uv[:, 1]
        valid = (
            (pts_cam[:, 2] > 0.05)
            & (r2_norm <= self.r2_max_mono)
            & np.isfinite(u)
            & np.isfinite(v)
            & (u >= 0.0)
            & (u <= self.image_w - 1.0)
            & (v >= 0.0)
            & (v <= self.image_h - 1.0)
        )
        return u, v, valid

    def project_step1_to_bev(
        self,
        cleaned_mask: np.ndarray,
        p_sidewalk: np.ndarray,
        *,
        p_is_logit_diff: bool = False,
    ) -> dict[str, Any]:
        """Project Step 1 cleaned mask & probabilities (or logit diff) into metric BEV."""
        t0 = time.perf_counter()
        if cleaned_mask.ndim != 2 or p_sidewalk.shape != cleaned_mask.shape:
            raise ValueError(
                f"Expected matching 2D cleaned_mask and p_sidewalk, got {cleaned_mask.shape} vs {p_sidewalk.shape}"
            )
        map_x, map_y = self._maps_for_shape((int(cleaned_mask.shape[0]), int(cleaned_mask.shape[1])))

        # 1. Single-pass remap into metric BEV grid
        warped_mask = cv2.remap(
            cleaned_mask.astype(np.uint8, copy=False),
            map_x,
            map_y,
            interpolation=cv2.INTER_NEAREST,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=0,
        )
        warped_p = cv2.remap(
            p_sidewalk.astype(np.float32, copy=False),
            map_x,
            map_y,
            interpolation=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=0.0,
        )
        if p_is_logit_diff:
            neg = np.clip(-warped_p, -80.0, 80.0)
            np.exp(neg, out=neg)
            neg += 1.0
            np.reciprocal(neg, out=neg)
            bev_p_sw = np.where(self.in_fov_mask, neg, np.float32(0.0))
        else:
            bev_p_sw = np.where(self.in_fov_mask, np.clip(warped_p, 0.0, 1.0), np.float32(0.0))

        raw_free = self.in_fov_mask & (warped_mask == 1)
        occupied = self.in_fov_mask & (warped_mask == 0)

        # 2. Exact Euclidean clearance in meters to nearest OCCUPIED cell and nearest UNKNOWN cell
        res = self.grid.resolution_m
        if occupied.any():
            # distanceTransform computes distance to nearest zero pixel
            obs_dist_px = cv2.distanceTransform((~occupied).astype(np.uint8), cv2.DIST_L2, 5)
            obstacle_clearance_m = (obs_dist_px * res).astype(np.float32)
        else:
            obstacle_clearance_m = np.full(raw_free.shape, 10.0, dtype=np.float32)

        fov_clearance_m = self._fov_clearance_m

        # 3. Inflate occupied space by half vehicle width + safety margin
        safe_candidate = raw_free & (obstacle_clearance_m >= self.inflation_radius_m)

        # 4. Keep only the connected safe component reachable from the vehicle's starting corridor
        num_cc, cc, stats, _ = cv2.connectedComponentsWithStats(safe_candidate.astype(np.uint8), connectivity=8)
        reachable_safe = np.zeros_like(safe_candidate)
        selected_cc = 0
        invalid_reason = None

        if num_cc > 1:
            anchor_counts = np.bincount(cc[self._anchor_box], minlength=num_cc)
            best_overlap = 0
            best_area = 0
            for cid in range(1, num_cc):
                overlap = int(anchor_counts[cid])
                area = int(stats[cid, cv2.CC_STAT_AREA])
                if overlap > best_overlap or (overlap == best_overlap and overlap > 0 and area > best_area):
                    best_overlap = overlap
                    best_area = area
                    selected_cc = cid

            # Fallback: nearest safe component to vehicle centerline right past blind zone
            if selected_cc == 0:
                best_dist = float("inf")
                for cid in range(1, num_cc):
                    dmin = float(self._dist_to_start[cc == cid].min())
                    if dmin <= self.grid.max_anchor_fallback_dist_m and dmin < best_dist:
                        best_dist = dmin
                        selected_cc = cid

            if selected_cc > 0:
                reachable_safe = cc == selected_cc
            else:
                invalid_reason = "no_safe_corridor_near_vehicle_start"
        else:
            invalid_reason = "no_safe_free_space_after_inflation"

        # 5. Assemble explicit 5-state BEV grid
        bev_state = np.full(raw_free.shape, BEV_UNKNOWN, dtype=np.uint8)
        bev_state[occupied] = BEV_OCCUPIED
        bev_state[raw_free & ~safe_candidate] = BEV_INFLATED_MARGIN
        bev_state[safe_candidate & ~reachable_safe] = BEV_UNREACHABLE_FREE
        bev_state[reachable_safe] = BEV_SAFE_FREE

        # 6. Compute metric sanity widths & validity
        if reachable_safe.any():
            safe_fwds = self.fwd_grid[reachable_safe]
            min_reach_m = float(safe_fwds.min())
            max_reach_m = float(safe_fwds.max())
            reach_length_m = max(0.0, max_reach_m - min_reach_m)
            max_clearance_m = float(obstacle_clearance_m[reachable_safe].max())
            mean_safe_prob = float(bev_p_sw[reachable_safe].mean())
        else:
            min_reach_m = max_reach_m = reach_length_m = max_clearance_m = 0.0
            mean_safe_prob = 0.0

        geometry_valid = bool(
            invalid_reason is None and reach_length_m >= self.grid.min_reachable_length_m
        )
        if not geometry_valid and invalid_reason is None:
            invalid_reason = f"reachable_length_too_short ({reach_length_m:.2f}m < {self.grid.min_reachable_length_m:.2f}m)"

        # Measure raw & safe widths at key forward distances (0.5, 1.0, 2.0, 3.0 m)
        slices: list[dict[str, Any]] = []
        for target_m in (0.5, 1.0, 2.0, 3.0):
            r_idx = int(round(self.grid.metric_to_cell(0.0, target_m)[0]))
            if not (0 <= r_idx < self.grid.height):
                continue
            raw_cols = np.flatnonzero(raw_free[r_idx])
            safe_cols = np.flatnonzero(reachable_safe[r_idx])
            raw_w = float((raw_cols[-1] - raw_cols[0] + 1) * res) if raw_cols.size else 0.0
            safe_w = float((safe_cols[-1] - safe_cols[0] + 1) * res) if safe_cols.size else 0.0
            safe_center = float(self.lat_grid[r_idx, safe_cols].mean()) if safe_cols.size else None
            slices.append({
                "forward_m": target_m,
                "raw_width_m": round(raw_w, 3),
                "safe_width_m": round(safe_w, 3),
                "safe_center_lateral_m": round(safe_center, 3) if safe_center is not None else None,
            })

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        stats_summary = {
            "geometry_valid": geometry_valid,
            "invalid_reason": invalid_reason,
            "calibration_status": self.calibration.get("calibration_status", "UNKNOWN"),
            "inflation_radius_m": round(self.inflation_radius_m, 4),
            "blind_zone_forward_m": round(self.blind_zone_forward_m, 3),
            "min_reachable_forward_m": round(min_reach_m, 3),
            "max_reachable_forward_m": round(max_reach_m, 3),
            "reachable_length_m": round(reach_length_m, 3),
            "max_safe_clearance_m": round(max_clearance_m, 3),
            "mean_safe_p_sidewalk": round(mean_safe_prob, 4),
            "safe_free_cells": int(reachable_safe.sum()),
            "inflated_margin_cells": int((bev_state == BEV_INFLATED_MARGIN).sum()),
            "unreachable_free_cells": int((bev_state == BEV_UNREACHABLE_FREE).sum()),
            "occupied_cells": int(occupied.sum()),
            "unknown_cells": int((bev_state == BEV_UNKNOWN).sum()),
            "width_slices": slices,
            "bev_stage_ms": round(elapsed_ms, 2),
        }

        return {
            "bev_state": bev_state,
            "raw_free": raw_free,
            "reachable_safe": reachable_safe,
            "obstacle_clearance_m": obstacle_clearance_m,
            "fov_clearance_m": fov_clearance_m,
            "bev_p_sidewalk": bev_p_sw,
            "grid_spec": asdict(self.grid),
            "stats": stats_summary,
        }
