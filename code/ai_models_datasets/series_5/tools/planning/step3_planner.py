"""Step 3 of the Series 5 path-planning pipeline: clearance-based metric BEV path planner.

Implements Decision 13 from the Series 5 Decision Register:
  - Uses Step 2's metric Euclidean obstacle clearance, reachable safe free space,
    and warped P(sidewalk) in the 5.0 m x 5.0 m bird's-eye-view grid.
  - Selects a continuity-aware forward waypoint path strictly inside BEV_SAFE_FREE
    that rewards obstacle clearance and forward progress while penalizing lateral
    jumps, curvature changes, and uncertain space.
  - Explicitly returns valid=False with a machine-readable invalid_reason whenever
    geometry, reachable start, path length, minimum clearance, path confidence, or
    maximum curvature gates fail.
  - Emits compact metric waypoints in both camera-ground and rear-axle frames for
    downstream Step 4 Pure Pursuit and Step 5 Jetson->Pi transport.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import math
import time
from typing import Any

import numpy as np

from step2_bev import BEV_SAFE_FREE, BevGridSpec


@dataclass(frozen=True)
class PlannerConfig:
    """Parameters for the Step 3 continuity-aware clearance planner (Decision 13)."""

    planner_id: str = "step3_clearance_continuity_v1"

    # Forward planning range & sampling
    slice_step_m: float = 0.10
    waypoint_step_m: float = 0.20
    max_plan_forward_m: float = 4.00
    start_search_window_m: float = 0.45

    # Continuity & clearance scoring weights
    clearance_cap_m: float = 0.85
    w_clearance: float = 1.60
    w_lateral_jump: float = 9.00
    w_curvature: float = 42.0
    w_uncertainty: float = 2.50
    w_fov_edge: float = 0.60
    w_start_center: float = 2.20

    # Hard physical / reachability step limits
    max_lateral_step_m: float = 0.14  # per 0.10 m forward slice (~54 deg max slope)
    start_max_lateral_m: float = 0.65
    segment_check_samples: int = 8
    smoothing_passes: int = 8

    # Safety & validity gates (Decision 13 & 17)
    min_path_length_m: float = 0.70
    min_mean_p_sidewalk: float = 0.85
    max_abs_curvature_inv_m: float = 2.00  # min turning radius = 0.50 m
    preview_lookahead_m: float = 1.00


def _grid_spec_from_bev(bev_result: dict[str, Any]) -> BevGridSpec:
    gs = bev_result.get("grid_spec")
    if isinstance(gs, BevGridSpec):
        return gs
    if isinstance(gs, dict):
        return BevGridSpec(**{k: gs[k] for k in BevGridSpec.__dataclass_fields__ if k in gs})
    return BevGridSpec()


def _segment_is_safe(
    safe_mask: np.ndarray,
    grid: BevGridSpec,
    lat0: float,
    fwd0: float,
    lat1: float,
    fwd1: float,
    n_samples: int,
) -> bool:
    """Check whether the straight line between two metric points stays inside BEV_SAFE_FREE."""
    h, w = safe_mask.shape
    inv_res = 1.0 / grid.resolution_m
    fwd_max = grid.forward_max_m
    lat_half = grid.lateral_half_m
    steps = max(2, n_samples)
    inv_denom = 1.0 / (steps - 1)
    dlat = lat1 - lat0
    dfwd = fwd1 - fwd0
    for k in range(steps):
        t = k * inv_denom
        r = int(round((fwd_max - (fwd0 + t * dfwd)) * inv_res - 0.5))
        c = int(round(((lat0 + t * dlat) + lat_half) * inv_res - 0.5))
        if r < 0 or r >= h or c < 0 or c >= w or not safe_mask[r, c]:
            return False
    return True


def _sample_grid_bilinear_or_nearest(
    arr: np.ndarray,
    grid: BevGridSpec,
    lat: float,
    fwd: float,
) -> float:
    r_f, c_f = grid.metric_to_cell(lat, fwd)
    r = int(np.clip(round(r_f), 0, arr.shape[0] - 1))
    c = int(np.clip(round(c_f), 0, arr.shape[1] - 1))
    return float(arr[r, c])


def _smooth_lateral_path(
    lats: np.ndarray,
    fwds: np.ndarray,
    safe_mask: np.ndarray,
    grid: BevGridSpec,
    passes: int,
    n_samples: int,
) -> np.ndarray:
    """Apply gentle endpoint-anchored smoothing while strictly preserving BEV_SAFE_FREE membership."""
    out = lats.astype(np.float64).copy()
    n = out.size
    if n < 3 or passes <= 0:
        return out
    h, w = safe_mask.shape
    inv_res = 1.0 / grid.resolution_m
    fwd_max = grid.forward_max_m
    lat_half = grid.lateral_half_m
    ts = np.linspace(0.0, 1.0, max(2, n_samples), dtype=np.float64)
    # Precompute forward sample rows for every consecutive segment (n-1, S)
    f0 = fwds[:-1, None]
    f1 = fwds[1:, None]
    seg_rows = np.rint((fwd_max - (f0 + (f1 - f0) * ts[None, :])) * inv_res - 0.5).astype(np.int32)
    seg_rows_ok = (seg_rows >= 0) & (seg_rows < h)
    seg_rows_clip = np.clip(seg_rows, 0, h - 1)

    for _ in range(passes):
        cand = out.copy()
        cand[1:-1] = 0.25 * out[:-2] + 0.50 * out[1:-1] + 0.25 * out[2:]
        # Vectorized check of all (n-1) candidate segments at once
        l0 = cand[:-1, None]
        l1 = cand[1:, None]
        seg_cols = np.rint(((l0 + (l1 - l0) * ts[None, :]) + lat_half) * inv_res - 0.5).astype(np.int32)
        cols_ok = (seg_cols >= 0) & (seg_cols < w)
        seg_cols_clip = np.clip(seg_cols, 0, w - 1)
        seg_safe = np.all(seg_rows_ok & cols_ok & safe_mask[seg_rows_clip, seg_cols_clip], axis=1)
        if np.all(seg_safe):
            out = cand
            continue
        # Only revert vertices adjacent to any unsafe segment
        bad_verts = np.zeros(n, dtype=bool)
        bad_segs = ~seg_safe
        bad_verts[:-1] |= bad_segs
        bad_verts[1:] |= bad_segs
        cand[bad_verts] = out[bad_verts]
        out = cand
    return out


def _resample_arc_length(
    lats: np.ndarray,
    fwds: np.ndarray,
    step_m: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Resample polyline at uniform arc-length intervals, always keeping endpoints."""
    diffs_x = np.diff(lats)
    diffs_y = np.diff(fwds)
    seg_lens = np.hypot(diffs_x, diffs_y)
    cum_s = np.concatenate([[0.0], np.cumsum(seg_lens)])
    total_s = float(cum_s[-1])
    if total_s <= 1e-6:
        return lats[:1].copy(), fwds[:1].copy(), np.array([0.0], dtype=np.float64)

    n_intervals = max(1, int(round(total_s / step_m)))
    target_s = np.linspace(0.0, total_s, n_intervals + 1)
    res_lat = np.interp(target_s, cum_s, lats)
    res_fwd = np.interp(target_s, cum_s, fwds)
    return res_lat, res_fwd, target_s


def _compute_signed_curvature(lats: np.ndarray, fwds: np.ndarray) -> np.ndarray:
    """Compute signed Menger curvature (1/m) at each waypoint; + means curving right (+lat)."""
    n = lats.size
    kappas = np.zeros(n, dtype=np.float64)
    if n < 3:
        return kappas
    for i in range(1, n - 1):
        x0, y0 = float(lats[i - 1]), float(fwds[i - 1])
        x1, y1 = float(lats[i]), float(fwds[i])
        x2, y2 = float(lats[i + 1]), float(fwds[i + 1])
        a = math.hypot(x1 - x0, y1 - y0)
        b = math.hypot(x2 - x1, y2 - y1)
        c = math.hypot(x2 - x0, y2 - y0)
        denom = a * b * c
        if denom <= 1e-9:
            kappas[i] = 0.0
            continue
        # In (lateral=right, forward=up) frame:
        # turning right means v2 rotates clockwise relative to v1 -> (dx1*dy2 - dy1*dx2) > 0
        dx1, dy1 = x1 - x0, y1 - y0
        dx2, dy2 = x2 - x1, y2 - y1
        signed_2area = dx1 * dy2 - dy1 * dx2
        # Invert sign so right turn (+lateral bend) gives positive curvature
        # Check: (0,0)->(0,1)->(1,2): dx1=0, dy1=1, dx2=1, dy2=1 -> dx1*dy2 - dy1*dx2 = -1 -> negate -> +1
        kappas[i] = float(-2.0 * signed_2area / denom)
    kappas[0] = kappas[1]
    kappas[-1] = kappas[-2]
    return kappas


def _compute_swept_edges(
    lats: np.ndarray,
    fwds: np.ndarray,
    half_width_m: float,
) -> tuple[list[list[float]], list[list[float]]]:
    """Compute left and right wheel-track polylines offset by +/- half_width_m normal to path."""
    n = lats.size
    left_pts: list[list[float]] = []
    right_pts: list[list[float]] = []
    for i in range(n):
        i0 = max(0, i - 1)
        i1 = min(n - 1, i + 1)
        tx = float(lats[i1] - lats[i0])
        ty = float(fwds[i1] - fwds[i0])
        norm = math.hypot(tx, ty)
        if norm <= 1e-9:
            tx, ty = 0.0, 1.0
        else:
            tx, ty = tx / norm, ty / norm
        # Right-hand normal in (lateral=right, forward=up): (ty, -tx)
        nx, ny = ty, -tx
        lx = float(lats[i] - half_width_m * nx)
        ly = float(fwds[i] - half_width_m * ny)
        rx = float(lats[i] + half_width_m * nx)
        ry = float(fwds[i] + half_width_m * ny)
        left_pts.append([round(lx, 4), round(ly, 4)])
        right_pts.append([round(rx, 4), round(ry, 4)])
    return left_pts, right_pts


def plan_bev_path(
    bev_result: dict[str, Any],
    calibration: dict[str, Any],
    config: PlannerConfig = PlannerConfig(),
) -> dict[str, Any]:
    """Plan a continuity-aware metric path inside Step 2's reachable BEV_SAFE_FREE corridor."""
    t0 = time.perf_counter()

    grid = _grid_spec_from_bev(bev_result)
    bev_state: np.ndarray = bev_result["bev_state"]
    obs_clr: np.ndarray = bev_result["obstacle_clearance_m"]
    fov_clr: np.ndarray = bev_result["fov_clearance_m"]
    bev_prob: np.ndarray = bev_result["bev_p_sidewalk"]
    bev_stats: dict[str, Any] = bev_result["stats"]

    veh = calibration.get("vehicle", {})
    vehicle_width_m = float(veh.get("width_m", 0.195))
    half_width_m = vehicle_width_m / 2.0
    inflation_radius_m = float(bev_stats.get("inflation_radius_m", half_width_m + 0.060))
    cam_fwd_from_rear_m = float(veh.get("camera_forward_from_rear_axle_m", 0.195))
    blind_zone_m = float(bev_stats.get("blind_zone_forward_m", 0.13))

    def _invalid_response(reason: str, raw_waypoints: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        wps = raw_waypoints or []
        return {
            "planner_id": config.planner_id,
            "valid": False,
            "invalid_reason": reason,
            "camera_forward_from_rear_axle_m": round(cam_fwd_from_rear_m, 4),
            "waypoints": wps,
            "swept_left_m": [],
            "swept_right_m": [],
            "preview_target": None,
            "metrics": {
                "waypoint_count": len(wps),
                "path_length_m": 0.0,
                "start_forward_m": 0.0,
                "end_forward_m": 0.0,
                "min_clearance_m": 0.0,
                "mean_clearance_m": 0.0,
                "min_edge_buffer_m": 0.0,
                "mean_p_sidewalk": 0.0,
                "min_p_sidewalk": 0.0,
                "max_abs_curvature_inv_m": 0.0,
                "mean_abs_curvature_inv_m": 0.0,
                "preview_curvature_inv_m": 0.0,
                "max_lateral_offset_m": 0.0,
                "planner_stage_ms": round(elapsed_ms, 3),
            },
            "config": asdict(config),
        }

    # Gate 1: Step 2 geometric validity
    if not bev_stats.get("geometry_valid", False):
        step2_reason = bev_stats.get("invalid_reason") or "step2_geometry_invalid"
        return _invalid_response(f"geometry_invalid:{step2_reason}")

    safe_mask = bev_state == BEV_SAFE_FREE
    if not np.any(safe_mask):
        return _invalid_response("no_safe_free_space")

    gh, gw = safe_mask.shape
    lat_axis = (-grid.lateral_half_m + (np.arange(gw, dtype=np.float64) + 0.5) * grid.resolution_m)

    # Determine forward slice grid starting cleanly inside reachable safe space
    min_reach_m = float(bev_stats.get("min_reachable_forward_m", blind_zone_m))
    max_reach_m = float(bev_stats.get("max_reachable_forward_m", 0.0))
    first_fwd_m = max(blind_zone_m + 0.04, min_reach_m + 0.02)
    last_fwd_m = min(config.max_plan_forward_m, max_reach_m)
    if last_fwd_m <= first_fwd_m:
        return _invalid_response("path_too_short:reachable_span_collapsed")

    slice_fwds = np.arange(first_fwd_m, last_fwd_m + 1e-6, config.slice_step_m, dtype=np.float64)
    if slice_fwds.size < 2:
        return _invalid_response("path_too_short:insufficient_forward_slices")

    # Find initial safe start slice within start_search_window_m
    selected_lats: list[float] = []
    selected_fwds: list[float] = []
    start_idx = -1
    prev_lat = 0.0
    prev_dx = 0.0

    for idx, fwd_m in enumerate(slice_fwds):
        if fwd_m > first_fwd_m + config.start_search_window_m:
            break
        row = int(np.clip(round(grid.metric_to_cell(0.0, float(fwd_m))[0]), 0, gh - 1))
        cols = np.flatnonzero(safe_mask[row])
        if cols.size == 0:
            continue
        c_lats = lat_axis[cols]
        near_mask = np.abs(c_lats) <= config.start_max_lateral_m
        if not np.any(near_mask):
            continue
        cols = cols[near_mask]
        c_lats = c_lats[near_mask]
        c_clr = np.minimum(obs_clr[row, cols].astype(np.float64), config.clearance_cap_m)
        c_prob = bev_prob[row, cols].astype(np.float64)
        # Anchor start near the vehicle centerline (lat=0) while respecting clearance & confidence
        score = (
            0.8 * config.w_clearance * c_clr
            - config.w_start_center * (c_lats ** 2)
            - config.w_uncertainty * (1.0 - c_prob)
        )
        best = int(np.argmax(score))
        prev_lat = float(c_lats[best])
        prev_dx = 0.0
        selected_lats.append(prev_lat)
        selected_fwds.append(float(fwd_m))
        start_idx = idx
        break

    if start_idx < 0:
        return _invalid_response("no_reachable_start")

    # Step forward slice by slice inside BEV_SAFE_FREE with continuity & clearance scoring
    for idx in range(start_idx + 1, slice_fwds.size):
        fwd_m = float(slice_fwds[idx])
        row = int(np.clip(round(grid.metric_to_cell(0.0, fwd_m)[0]), 0, gh - 1))
        cols = np.flatnonzero(safe_mask[row])
        if cols.size == 0:
            break
        c_lats = lat_axis[cols]
        step_dx = c_lats - prev_lat
        reach_mask = np.abs(step_dx) <= config.max_lateral_step_m
        if not np.any(reach_mask):
            break

        cols = cols[reach_mask]
        c_lats = c_lats[reach_mask]
        step_dx = step_dx[reach_mask]
        ddx = step_dx - prev_dx

        c_clr = np.minimum(obs_clr[row, cols].astype(np.float64), config.clearance_cap_m)
        c_prob = bev_prob[row, cols].astype(np.float64)

        # Softly discourage hugging left/right unseen FOV boundary past the bottom blind zone
        if fwd_m > blind_zone_m + 0.30:
            c_fov = fov_clr[row, cols].astype(np.float64)
            fov_pen = np.maximum(0.0, inflation_radius_m - c_fov)
        else:
            fov_pen = 0.0

        score = (
            config.w_clearance * c_clr
            - config.w_lateral_jump * (step_dx ** 2)
            - config.w_curvature * (ddx ** 2)
            - config.w_uncertainty * (1.0 - c_prob)
            - config.w_fov_edge * fov_pen
        )

        # Pick highest-scoring candidate whose connecting segment stays strictly inside BEV_SAFE_FREE
        order = np.argsort(score)[::-1]
        chosen_lat: float | None = None
        prev_fwd = selected_fwds[-1]
        for rank in order[:24]:
            cand_lat = float(c_lats[rank])
            if _segment_is_safe(
                safe_mask,
                grid,
                prev_lat,
                prev_fwd,
                cand_lat,
                fwd_m,
                config.segment_check_samples,
            ):
                chosen_lat = cand_lat
                break
        if chosen_lat is None:
            break

        prev_dx = chosen_lat - prev_lat
        prev_lat = chosen_lat
        selected_lats.append(chosen_lat)
        selected_fwds.append(fwd_m)

    if len(selected_lats) < 2:
        return _invalid_response("path_too_short:only_one_slice")

    raw_lats = np.asarray(selected_lats, dtype=np.float64)
    raw_fwds = np.asarray(selected_fwds, dtype=np.float64)

    # Light safety-checked smoothing
    smooth_lats = _smooth_lateral_path(
        raw_lats,
        raw_fwds,
        safe_mask,
        grid,
        passes=config.smoothing_passes,
        n_samples=config.segment_check_samples,
    )

    # Resample to compact uniform arc-length waypoints
    wp_lats, wp_fwds, wp_s = _resample_arc_length(smooth_lats, raw_fwds, step_m=config.waypoint_step_m)
    wp_kappas = _compute_signed_curvature(wp_lats, wp_fwds)
    path_length_m = float(wp_s[-1])

    waypoints: list[dict[str, Any]] = []
    wp_clearances: list[float] = []
    wp_probs: list[float] = []
    for i in range(wp_lats.size):
        lat_i = float(wp_lats[i])
        fwd_i = float(wp_fwds[i])
        clr_i = _sample_grid_bilinear_or_nearest(obs_clr, grid, lat_i, fwd_i)
        prob_i = _sample_grid_bilinear_or_nearest(bev_prob, grid, lat_i, fwd_i)
        wp_clearances.append(clr_i)
        wp_probs.append(prob_i)
        waypoints.append({
            "index": i,
            "s_m": round(float(wp_s[i]), 3),
            "lateral_m": round(lat_i, 4),
            "forward_m": round(fwd_i, 4),
            "forward_from_rear_axle_m": round(fwd_i + cam_fwd_from_rear_m, 4),
            "clearance_m": round(clr_i, 4),
            "edge_buffer_m": round(clr_i - half_width_m, 4),
            "p_sidewalk": round(prob_i, 4),
            "curvature_inv_m": round(float(wp_kappas[i]), 4),
        })

    min_clr = float(min(wp_clearances))
    mean_clr = float(np.mean(wp_clearances))
    min_prob = float(min(wp_probs))
    mean_prob = float(np.mean(wp_probs))
    max_abs_kappa = float(np.max(np.abs(wp_kappas)))
    mean_abs_kappa = float(np.mean(np.abs(wp_kappas)))
    max_lat_off = float(np.max(np.abs(wp_lats)))

    # Preview Pure Pursuit target & geometric curvature at nominal lookahead from rear axle
    preview_target = None
    preview_kappa = 0.0
    best_la_idx = int(np.argmin(np.abs((wp_fwds + cam_fwd_from_rear_m) - config.preview_lookahead_m)))
    t_lat = float(wp_lats[best_la_idx])
    t_fwd = float(wp_fwds[best_la_idx])
    t_fwd_rear = t_fwd + cam_fwd_from_rear_m
    ld_sq = t_lat * t_lat + t_fwd_rear * t_fwd_rear
    if ld_sq > 1e-6:
        preview_kappa = float(2.0 * t_lat / ld_sq)
        preview_target = {
            "waypoint_index": best_la_idx,
            "lateral_m": round(t_lat, 4),
            "forward_m": round(t_fwd, 4),
            "forward_from_rear_axle_m": round(t_fwd_rear, 4),
            "lookahead_dist_m": round(math.sqrt(ld_sq), 4),
            "pure_pursuit_curvature_inv_m": round(preview_kappa, 4),
        }

    # Explicit safety & validity gates (Decision 13 & 17)
    invalid_reason: str | None = None
    if path_length_m < config.min_path_length_m:
        invalid_reason = f"path_too_short ({path_length_m:.2f}m < {config.min_path_length_m:.2f}m)"
    elif min_clr < inflation_radius_m - 0.015:
        invalid_reason = f"clearance_below_minimum ({min_clr:.3f}m < {inflation_radius_m:.3f}m)"
    elif mean_prob < config.min_mean_p_sidewalk:
        invalid_reason = f"low_path_confidence ({mean_prob:.3f} < {config.min_mean_p_sidewalk:.2f})"
    elif max_abs_kappa > config.max_abs_curvature_inv_m:
        invalid_reason = f"excessive_curvature ({max_abs_kappa:.2f}/m > {config.max_abs_curvature_inv_m:.2f}/m)"

    swept_left, swept_right = _compute_swept_edges(wp_lats, wp_fwds, half_width_m=half_width_m)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    return {
        "planner_id": config.planner_id,
        "valid": invalid_reason is None,
        "invalid_reason": invalid_reason,
        "camera_forward_from_rear_axle_m": round(cam_fwd_from_rear_m, 4),
        "waypoints": waypoints,
        "swept_left_m": swept_left,
        "swept_right_m": swept_right,
        "preview_target": preview_target,
        "metrics": {
            "waypoint_count": len(waypoints),
            "path_length_m": round(path_length_m, 3),
            "start_forward_m": round(float(wp_fwds[0]), 3),
            "end_forward_m": round(float(wp_fwds[-1]), 3),
            "min_clearance_m": round(min_clr, 4),
            "mean_clearance_m": round(mean_clr, 4),
            "min_edge_buffer_m": round(min_clr - half_width_m, 4),
            "mean_p_sidewalk": round(mean_prob, 4),
            "min_p_sidewalk": round(min_prob, 4),
            "max_abs_curvature_inv_m": round(max_abs_kappa, 4),
            "mean_abs_curvature_inv_m": round(mean_abs_kappa, 4),
            "preview_curvature_inv_m": round(preview_kappa, 4),
            "max_lateral_offset_m": round(max_lat_off, 4),
            "planner_stage_ms": round(elapsed_ms, 3),
        },
        "config": asdict(config),
    }
