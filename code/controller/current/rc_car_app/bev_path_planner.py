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
import heapq
import math
import time
from typing import Any

import numpy as np

try:
    from .bev_projection import BEV_SAFE_FREE, BevGridSpec
except ImportError:
    from bev_projection import BEV_SAFE_FREE, BevGridSpec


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

    # 2D clearance-weighted corner DP fallback (Decision 13: for steep corners > 54 deg)
    dp_coarse_factor: int = 2         # 2x2 conservative pooling -> 4 cm grid
    dp_clearance_weight: float = 0.28
    dp_smoothing_passes: int = 24     # smooth raw 4 cm DP path directly -> single 0.20 m resample
    dp_trigger_coverage_ratio: float = 0.72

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


def _smooth_polyline_2d(
    lats: np.ndarray,
    fwds: np.ndarray,
    safe_mask: np.ndarray,
    grid: BevGridSpec,
    passes: int,
    n_samples: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Smooth a 2D (lat, fwd) polyline directly while strictly preserving BEV_SAFE_FREE membership."""
    out_l = lats.astype(np.float64).copy()
    out_f = fwds.astype(np.float64).copy()
    n = out_l.size
    if n < 3 or passes <= 0:
        return out_l, out_f
    h, w = safe_mask.shape
    inv_res = 1.0 / grid.resolution_m
    fwd_max = grid.forward_max_m
    lat_half = grid.lateral_half_m
    ts = np.linspace(0.0, 1.0, max(2, n_samples), dtype=np.float64)

    for _ in range(passes):
        cand_l = out_l.copy()
        cand_f = out_f.copy()
        cand_l[1:-1] = 0.25 * out_l[:-2] + 0.50 * out_l[1:-1] + 0.25 * out_l[2:]
        cand_f[1:-1] = 0.25 * out_f[:-2] + 0.50 * out_f[1:-1] + 0.25 * out_f[2:]
        l0, l1 = cand_l[:-1, None], cand_l[1:, None]
        f0, f1 = cand_f[:-1, None], cand_f[1:, None]
        seg_cols = np.rint(((l0 + (l1 - l0) * ts[None, :]) + lat_half) * inv_res - 0.5).astype(np.int32)
        seg_rows = np.rint((fwd_max - (f0 + (f1 - f0) * ts[None, :])) * inv_res - 0.5).astype(np.int32)
        in_b = (seg_rows >= 0) & (seg_rows < h) & (seg_cols >= 0) & (seg_cols < w)
        r_clip = np.clip(seg_rows, 0, h - 1)
        c_clip = np.clip(seg_cols, 0, w - 1)
        seg_safe = np.all(in_b & safe_mask[r_clip, c_clip], axis=1)
        if np.all(seg_safe):
            out_l, out_f = cand_l, cand_f
            continue
        bad_verts = np.zeros(n, dtype=bool)
        bad_segs = ~seg_safe
        bad_verts[:-1] |= bad_segs
        bad_verts[1:] |= bad_segs
        cand_l[bad_verts] = out_l[bad_verts]
        cand_f[bad_verts] = out_f[bad_verts]
        out_l, out_f = cand_l, cand_f
    return out_l, out_f


def _plan_corner_dp_2d(
    safe_mask: np.ndarray,
    obs_clr: np.ndarray,
    fov_clr: np.ndarray,
    bev_prob: np.ndarray,
    grid: BevGridSpec,
    start_lat: float,
    start_fwd: float,
    blind_zone_m: float,
    config: PlannerConfig,
) -> tuple[np.ndarray, np.ndarray] | None:
    """2D clearance-weighted Dijkstra inside BEV_SAFE_FREE for steep turns (> 54 deg)."""
    k = max(1, int(config.dp_coarse_factor))
    gh, gw = safe_mask.shape
    ch, cw = gh // k, gw // k
    s_trim = safe_mask[: ch * k, : cw * k].reshape(ch, k, cw, k)
    c_trim = obs_clr[: ch * k, : cw * k].reshape(ch, k, cw, k)
    f_trim = fov_clr[: ch * k, : cw * k].reshape(ch, k, cw, k)
    p_trim = bev_prob[: ch * k, : cw * k].reshape(ch, k, cw, k)

    # Conservative pooling: coarse cell is safe only if all k x k subcells are BEV_SAFE_FREE
    safe_c = np.all(s_trim, axis=(1, 3))
    if not np.any(safe_c):
        return None
    clr_c = np.min(c_trim, axis=(1, 3)).astype(np.float64)
    fov_c = np.min(f_trim, axis=(1, 3)).astype(np.float64)
    prob_c = np.min(p_trim, axis=(1, 3)).astype(np.float64)
    res_c = grid.resolution_m * k

    # Metric centers of coarse cells
    c_rows, c_cols = np.nonzero(safe_c)
    c_fwds = grid.forward_max_m - (c_rows + 0.5) * res_c
    c_lats = -grid.lateral_half_m + (c_cols + 0.5) * res_c
    d2_start = (c_lats - start_lat) ** 2 + (c_fwds - start_fwd) ** 2
    s_idx = int(np.argmin(d2_start))
    if float(math.sqrt(d2_start[s_idx])) > 0.30:
        return None
    sr, sc = int(c_rows[s_idx]), int(c_cols[s_idx])

    # Balance obstacle clearance and unseen-FOV clearance (past the bottom blind zone)
    # so corner paths stay centered in visible safe free space instead of hugging the image border.
    row_fwds = grid.forward_max_m - (np.arange(ch, dtype=np.float64) + 0.5) * res_c
    use_fov = (row_fwds > blind_zone_m + 0.16)[:, None]
    eff_clr = np.where(use_fov, np.minimum(clr_c, fov_c), clr_c)

    step_mult = (
        1.0
        + config.dp_clearance_weight / np.maximum(eff_clr, 0.06)
        + config.w_uncertainty * (1.0 - prob_c)
    )
    max_row_allowed = min(ch - 1, sr + 1)  # do not plan backward behind the car's nose
    max_radius_sq = config.max_plan_forward_m ** 2

    INF = 1e18
    dist = np.full((ch, cw), INF, dtype=np.float64)
    parent_r = np.full((ch, cw), -1, dtype=np.int16)
    parent_c = np.full((ch, cw), -1, dtype=np.int16)
    dist[sr, sc] = 0.0

    # 8-connected neighbors (row decreases = moving forward)
    diag_step = res_c * math.sqrt(2.0)
    neighbors = (
        (-1, 0, res_c),
        (-1, -1, diag_step),
        (-1, 1, diag_step),
        (0, -1, res_c),
        (0, 1, res_c),
        (1, -1, diag_step),
        (1, 1, diag_step),
        (1, 0, res_c),
    )

    heap: list[tuple[float, int, int]] = [(0.0, sr, sc)]
    best_goal = (sr, sc)
    best_goal_score = -1.0

    while heap:
        d_u, r, c = heapq.heappop(heap)
        if d_u > dist[r, c] + 1e-12:
            continue
        f_u = grid.forward_max_m - (r + 0.5) * res_c
        l_u = -grid.lateral_half_m + (c + 0.5) * res_c
        r_dist_sq = (l_u - start_lat) ** 2 + (f_u - start_fwd) ** 2
        if r_dist_sq > max_radius_sq:
            continue
        r_dist = math.sqrt(r_dist_sq)
        g_score = r_dist + 0.45 * min(float(eff_clr[r, c]), config.clearance_cap_m)
        if g_score > best_goal_score:
            best_goal_score = g_score
            best_goal = (r, c)

        for dr, dc, step_m in neighbors:
            nr, nc = r + dr, c + dc
            if nr < 0 or nr > max_row_allowed or nc < 0 or nc >= cw or not safe_c[nr, nc]:
                continue
            nd = d_u + step_m * float(step_mult[nr, nc])
            if nd < dist[nr, nc]:
                dist[nr, nc] = nd
                parent_r[nr, nc] = r
                parent_c[nr, nc] = c
                heapq.heappush(heap, (nd, nr, nc))

    if best_goal == (sr, sc):
        return None

    # Backtrack coarse path from goal -> start
    path_lats: list[float] = []
    path_fwds: list[float] = []
    cr, cc = best_goal
    while cr >= 0 and cc >= 0:
        path_fwds.append(grid.forward_max_m - (cr + 0.5) * res_c)
        path_lats.append(-grid.lateral_half_m + (cc + 0.5) * res_c)
        if cr == sr and cc == sc:
            break
        pr, pc = int(parent_r[cr, cc]), int(parent_c[cr, cc])
        cr, cc = pr, pc
    path_lats.reverse()
    path_fwds.reverse()
    if len(path_lats) < 2:
        return None
    # Anchor exact start coordinate to the vehicle start anchor
    path_lats[0] = start_lat
    path_fwds[0] = start_fwd
    return np.asarray(path_lats, dtype=np.float64), np.asarray(path_fwds, dtype=np.float64)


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
    *,
    live_minimal: bool = False,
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

    def _invalid_response(
        reason: str,
        raw_waypoints: list[dict[str, Any]] | None = None,
        planner_mode: str = "forward_slice",
    ) -> dict[str, Any]:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        wps = raw_waypoints or []
        return {
            "planner_id": config.planner_id,
            "planner_mode": planner_mode,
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
    inv_res = 1.0 / grid.resolution_m
    max_col_step = int(math.ceil(config.max_lateral_step_m * inv_res)) + 1
    for idx in range(start_idx + 1, slice_fwds.size):
        fwd_m = float(slice_fwds[idx])
        row = int(np.clip(round(grid.metric_to_cell(0.0, fwd_m)[0]), 0, gh - 1))
        prev_col = int(round((prev_lat + grid.lateral_half_m) * inv_res - 0.5))
        c_lo = max(0, prev_col - max_col_step)
        c_hi = min(gw, prev_col + max_col_step + 1)
        local_cols = np.flatnonzero(safe_mask[row, c_lo:c_hi])
        if local_cols.size == 0:
            break
        cols = local_cols + c_lo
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

        # Fast-path: check top-scoring candidate first before sorting the whole slice
        chosen_lat: float | None = None
        prev_fwd = selected_fwds[-1]
        best_rank = int(np.argmax(score))
        cand_best = float(c_lats[best_rank])
        if _segment_is_safe(
            safe_mask, grid, prev_lat, prev_fwd, cand_best, fwd_m, config.segment_check_samples
        ):
            chosen_lat = cand_best
        else:
            order = np.argsort(score)[::-1]
            for rank in order[1:24]:
                cand_lat = float(c_lats[rank])
                if _segment_is_safe(
                    safe_mask, grid, prev_lat, prev_fwd, cand_lat, fwd_m, config.segment_check_samples
                ):
                    chosen_lat = cand_lat
                    break
        if chosen_lat is None:
            break

        prev_dx = chosen_lat - prev_lat
        prev_lat = chosen_lat
        selected_lats.append(chosen_lat)
        selected_fwds.append(fwd_m)

    start_lat = selected_lats[0]
    start_fwd = selected_fwds[0]

    slice_len_m = 0.0
    if len(selected_lats) >= 2:
        slice_len_m = float(np.sum(np.hypot(np.diff(selected_lats), np.diff(selected_fwds))))

    # Decision 13 corner DP fallback: skip scanning all safe_mask cells when forward-slice
    # already meets both min length and coverage against the maximum possible planning horizon.
    planner_mode = "forward_slice"
    if (
        slice_len_m >= config.min_path_length_m
        and slice_len_m >= config.dp_trigger_coverage_ratio * config.max_plan_forward_m
    ):
        use_dp = False
    else:
        s_rows, s_cols = np.nonzero(safe_mask)
        if s_rows.size:
            s_fwds = grid.forward_max_m - (s_rows + 0.5) * grid.resolution_m
            s_lats = -grid.lateral_half_m + (s_cols + 0.5) * grid.resolution_m
            max_rad_m = math.sqrt(float(np.max((s_lats - start_lat) ** 2 + (s_fwds - start_fwd) ** 2)))
            max_safe_reach_m = min(config.max_plan_forward_m, max_rad_m)
        else:
            max_safe_reach_m = 0.0
        use_dp = (
            max_safe_reach_m >= config.min_path_length_m
            and (
                slice_len_m < config.min_path_length_m
                or slice_len_m < config.dp_trigger_coverage_ratio * max_safe_reach_m
            )
        )
    dp_path = None
    if use_dp:
        dp_path = _plan_corner_dp_2d(
            safe_mask, obs_clr, fov_clr, bev_prob, grid, start_lat, start_fwd, blind_zone_m, config
        )

    if dp_path is not None:
        dp_lats, dp_fwds = dp_path
        dp_len_m = float(np.sum(np.hypot(np.diff(dp_lats), np.diff(dp_fwds))))
        if dp_len_m > slice_len_m + 0.25:
            planner_mode = "corner_dp_2d"
            smooth_lats, smooth_fwds = _smooth_polyline_2d(
                dp_lats,
                dp_fwds,
                safe_mask,
                grid,
                passes=config.dp_smoothing_passes,
                n_samples=config.segment_check_samples,
            )
        else:
            dp_path = None

    if dp_path is None:
        if len(selected_lats) < 2:
            return _invalid_response("path_too_short:only_one_slice", planner_mode=planner_mode)
        raw_lats = np.asarray(selected_lats, dtype=np.float64)
        raw_fwds = np.asarray(selected_fwds, dtype=np.float64)
        smooth_lats = _smooth_lateral_path(
            raw_lats,
            raw_fwds,
            safe_mask,
            grid,
            passes=config.smoothing_passes,
            n_samples=config.segment_check_samples,
        )
        smooth_fwds = raw_fwds

    # Single resample to compact uniform arc-length waypoints (0.20 m)
    wp_lats, wp_fwds, wp_s = _resample_arc_length(smooth_lats, smooth_fwds, step_m=config.waypoint_step_m)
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

    # Preview Pure Pursuit target & geometric curvature at nominal lookahead radius from rear axle
    preview_target = None
    preview_kappa = 0.0
    rear_dists = np.hypot(wp_lats, wp_fwds + cam_fwd_from_rear_m)
    best_la_idx = int(np.argmin(np.abs(rear_dists - config.preview_lookahead_m)))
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

    swept_left, swept_right = ([], []) if live_minimal else _compute_swept_edges(
        wp_lats, wp_fwds, half_width_m=half_width_m
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    return {
        "planner_id": config.planner_id,
        "planner_mode": planner_mode,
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
        "config": {} if live_minimal else asdict(config),
    }
