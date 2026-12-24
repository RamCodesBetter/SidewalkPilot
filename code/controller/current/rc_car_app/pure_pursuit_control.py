"""Step 4 of the Series 5 path-planning pipeline: Pure Pursuit steering & deterministic throttle.

Implements Decisions 14 and 15 from the Series 5 Decision Register, calibrated to the
locked 2026-12-10 SysId + PIDF steering contract in `code/controller/current/rc_car_app/`:
  - Intersects a look-ahead circle of radius L_d centered at the rear axle with Step 3's
    metric waypoint polyline (interpolating smoothly along segments).
  - Computes geometric Pure Pursuit curvature kappa = 2 * x_t / L_d^2 and bicycle
    steering angle delta = atan(wheelbase * kappa).
  - Maps Pure Pursuit curvature linearly onto logical steering [-1.0, +1.0] / [0, 180] deg
    (0=left, 90=straight, 180=right), matching the Pi 5 equal-curvature 3-point L/C/R
    servo calibration (L=28.0, C=108.0, R=176.0 deg; matched ~+/-2.14 rad/m = +/-122.6 deg/m).
  - Keeps the emitted command cleanly in logical [0, 180] deg so hardware.py applies the
    L/C/R map once downstream, while also exposing the predicted physical PCA9685 angle
    and Pi 5 YawController (PIDF + kS, +/-5 deg straight-hold band) interaction region.
  - Enforces curvature/wheel-angle clamp and steering-rate limits (deg/s at 50 Hz).
  - Computes deterministic normalized forward throttle in [0.0, 1.0] (with fixed_low and
    adaptive modes) and commands 0.0 (controlled stop) on invalid paths.
"""
from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass
import math
import time
from typing import Any

import numpy as np


@dataclass(frozen=True)
class ControllerConfig:
    """Parameters for Step 4 Pure Pursuit steering & normalized throttle (Decisions 14-15)."""

    controller_id: str = "step4_pure_pursuit_v2_sysid"

    # Vehicle kinematic geometry (wheelbase overridden from calibration JSON when passed).
    # Calibrated from 2026-12-10 SysId + donut log at L=28.0 / C=108.0 / R=176.0 deg:
    # matched equal-curvature lock ~ +/-2.140 rad/m (+/-122.6 deg/m, R_min = 0.467 m),
    # corresponding to equivalent Ackermann wheel lock delta_max = atan(0.230 * 2.140) = 26.2 deg.
    wheelbase_m: float = 0.230
    max_wheel_angle_deg: float = 26.2
    steering_map_mode: str = "equal_curvature"  # "equal_curvature" (SysId L/C/R) | "wheel_angle"
    logical_center_deg: float = 90.0
    logical_half_span_deg: float = 90.0
    max_logical_steering_rate_deg_per_s: float = 360.0  # 7.2 deg / 20 ms tick at 50 Hz

    # Locked downstream Pi 5 hardware & IMU YawController contract (rc_car_app/config.py @ 6ae3954).
    # Used for offline physical preview, straight-band diagnostics, and lagged bicycle sim.
    servo_left_limit_deg: float = 28.0
    servo_center_deg: float = 108.0
    servo_right_limit_deg: float = 176.0
    center_snap_deg: float = 0.5
    yaw_pid_mode: str = "straight"
    yaw_pid_straight_band_deg: float = 5.0
    yaw_pid_kp: float = 0.55
    yaw_pid_ki: float = 0.250
    yaw_pid_kd: float = 0.0
    yaw_pid_kf: float = 0.0
    yaw_pid_ks_physical_deg: float = 2.0
    yaw_pid_side_dwell_sec: float = 0.12
    yaw_pid_release_delay_sec: float = 0.25
    yaw_pid_ref_speed_mps: float = 1.0
    yaw_pid_max_correction_deg: float = 20.0
    yaw_pid_min_speed_mps: float = 0.05
    imu_median_window: int = 3
    imu_ema_alpha: float = 0.45
    sysid_tau_s: float = 0.231
    sysid_dead_time_s: float = 0.082
    sysid_commit: str = "6ae3954"

    # Look-ahead schedule (Decision 14: fixed initial default, speed-adaptive optional)
    lookahead_mode: str = "fixed"  # "fixed" | "speed_adaptive"
    fixed_lookahead_m: float = 1.00
    adaptive_lookahead_base_m: float = 0.65
    adaptive_lookahead_gain_s: float = 0.35
    min_lookahead_m: float = 0.55
    max_lookahead_m: float = 1.80

    # Deterministic normalized forward throttle (Decision 15)
    throttle_mode: str = "adaptive"  # "fixed_low" | "adaptive" | "max"
    fixed_low_throttle: float = 0.35
    max_cruise_throttle: float = 1.00
    min_moving_throttle: float = 0.25
    motor_min_move_pwm: float = 0.55  # matches rc_car_app.config.LIDAR_MIN_MOVE_PWM

    # Transparent linear slowdown ramps for adaptive throttle
    curv_full_speed_inv_m: float = 0.25
    curv_slow_inv_m: float = 1.80
    curv_min_factor: float = 0.35

    buffer_full_speed_m: float = 0.25
    buffer_slow_m: float = 0.06
    buffer_min_factor: float = 0.40

    length_full_speed_m: float = 2.20
    length_slow_m: float = 0.70
    length_min_factor: float = 0.40

    conf_full_speed: float = 0.96
    conf_slow: float = 0.85
    conf_min_factor: float = 0.50


def _clamp(val: float, lo: float, hi: float) -> float:
    return lo if val < lo else hi if val > hi else val


def _linear_ramp(val: float, low_x: float, high_x: float, low_y: float, high_y: float) -> float:
    """Linearly map val in [low_x, high_x] -> [low_y, high_y], clamped outside."""
    if abs(high_x - low_x) <= 1e-9:
        return high_y if val >= high_x else low_y
    t = _clamp((val - low_x) / (high_x - low_x), 0.0, 1.0)
    return low_y + t * (high_y - low_y)


def logical_to_physical_steering_deg(
    logical_deg: float,
    left_limit_deg: float = 28.0,
    center_deg: float = 108.0,
    right_limit_deg: float = 176.0,
    logical_range_deg: float = 180.0,
) -> float:
    """Mirror rc_car_app.hardware.logical_to_physical_steering_deg (piecewise-linear L/C/R)."""
    half = 0.5 * float(logical_range_deg)
    val = _clamp(float(logical_deg), 0.0, float(logical_range_deg))
    if val <= half:
        frac = val / half if half > 0.0 else 0.0
        phys = float(left_limit_deg) + frac * (float(center_deg) - float(left_limit_deg))
    else:
        frac = (val - half) / half if half > 0.0 else 0.0
        phys = float(center_deg) + frac * (float(right_limit_deg) - float(center_deg))
    return _clamp(phys, 0.0, float(logical_range_deg))


def physical_to_logical_steering_deg(
    physical_deg: float,
    left_limit_deg: float = 28.0,
    center_deg: float = 108.0,
    right_limit_deg: float = 176.0,
    logical_range_deg: float = 180.0,
) -> float:
    """Inverse of logical_to_physical_steering_deg (mirrors rc_car_app.hardware)."""
    half = 0.5 * float(logical_range_deg)
    phys = float(physical_deg)
    l_lim, c_lim, r_lim = float(left_limit_deg), float(center_deg), float(right_limit_deg)
    if phys <= c_lim:
        span = c_lim - l_lim
        frac = (phys - l_lim) / span if abs(span) > 1e-9 else 1.0
        return _clamp(frac * half, 0.0, half)
    span = r_lim - c_lim
    frac = (phys - c_lim) / span if abs(span) > 1e-9 else 0.0
    return _clamp(half + frac * half, half, float(logical_range_deg))


def max_curvature_from_config(config: ControllerConfig) -> float:
    """Maximum achievable curvature kappa_max (rad/m) at logical 0 / 180."""
    return math.tan(math.radians(config.max_wheel_angle_deg)) / max(1e-6, config.wheelbase_m)


def evaluate_pi_steering_handoff(
    logical_deg: float,
    effective_kappa_inv_m: float,
    config: ControllerConfig,
) -> dict[str, Any]:
    """Compute downstream Pi 5 physical servo angle & YawController region for offline preview."""
    center = config.logical_center_deg
    snapped = center if abs(logical_deg - center) < config.center_snap_deg else logical_deg
    phys_deg = logical_to_physical_steering_deg(
        snapped,
        left_limit_deg=config.servo_left_limit_deg,
        center_deg=config.servo_center_deg,
        right_limit_deg=config.servo_right_limit_deg,
        logical_range_deg=2.0 * config.logical_half_span_deg,
    )
    ks_after_left_logical = (
        physical_to_logical_steering_deg(
            config.servo_center_deg + config.yaw_pid_ks_physical_deg,
            config.servo_left_limit_deg,
            config.servo_center_deg,
            config.servo_right_limit_deg,
            2.0 * config.logical_half_span_deg,
        )
        - center
    )
    ks_after_right_logical = (
        center
        - physical_to_logical_steering_deg(
            config.servo_center_deg - config.yaw_pid_ks_physical_deg,
            config.servo_left_limit_deg,
            config.servo_center_deg,
            config.servo_right_limit_deg,
            2.0 * config.logical_half_span_deg,
        )
    )
    offset = abs(snapped - center)
    if config.yaw_pid_mode == "off":
        region = "open_loop_pid_off"
        in_straight_band = False
    elif offset <= config.yaw_pid_straight_band_deg + 1e-9:
        in_straight_band = True
        region = "straight_hold_pidf_ks" if offset < 1e-6 else "straight_band_nudge_held"
    else:
        in_straight_band = False
        region = "open_loop_lcr_turn"

    return {
        "snapped_logical_deg": round(snapped, 2),
        "physical_servo_deg": round(phys_deg, 2),
        "in_yaw_straight_band": in_straight_band,
        "yaw_pid_region": region,
        "target_yaw_rate_1mps_dps": round(math.degrees(effective_kappa_inv_m * 1.0), 1),
        "ks_after_left_logical_deg": round(ks_after_left_logical, 2),
        "ks_after_right_logical_deg": round(ks_after_right_logical, 2),
    }


def normalized_throttle_to_reference_pwm(norm_throttle: float, min_move_pwm: float = 0.55) -> float:
    """Mirror rc_car_app.config.reference_throttle_to_absolute for offline display."""
    t = float(norm_throttle)
    if not math.isfinite(t) or t <= 0.0:
        return 0.0
    t = min(1.0, t)
    return min_move_pwm + t * (1.0 - min_move_pwm)


def select_lookahead_distance(config: ControllerConfig, speed_mps: float = 0.0) -> float:
    """Return look-ahead radius L_d (m) according to fixed or speed-adaptive mode."""
    if config.lookahead_mode == "speed_adaptive":
        ld = config.adaptive_lookahead_base_m + config.adaptive_lookahead_gain_s * max(0.0, float(speed_mps))
        return _clamp(ld, config.min_lookahead_m, config.max_lookahead_m)
    return _clamp(config.fixed_lookahead_m, config.min_lookahead_m, config.max_lookahead_m)


def find_lookahead_target(
    waypoints: list[dict[str, Any]],
    lookahead_m: float,
    cam_fwd_from_rear_m: float,
) -> dict[str, Any] | None:
    """Intersect circle of radius `lookahead_m` around rear axle (0, 0) with waypoint polyline.

    Prefers the farthest valid forward intersection along the polyline. Falls back cleanly
    to the final waypoint if the path is shorter than `lookahead_m`, or the first waypoint
    if the entire path starts beyond `lookahead_m`.
    """
    if not waypoints:
        return None

    pts_x = [float(wp["lateral_m"]) for wp in waypoints]
    pts_y_rear = [
        float(wp.get("forward_from_rear_axle_m", float(wp["forward_m"]) + cam_fwd_from_rear_m))
        for wp in waypoints
    ]
    r_target = max(0.10, float(lookahead_m))
    r_sq = r_target * r_target

    best_hit: tuple[int, float, float, float] | None = None  # (seg_idx, t, x, y_rear)

    for i in range(len(waypoints) - 1):
        x0, y0 = pts_x[i], pts_y_rear[i]
        x1, y1 = pts_x[i + 1], pts_y_rear[i + 1]
        dx = x1 - x0
        dy = y1 - y0
        a = dx * dx + dy * dy
        if a <= 1e-12:
            continue
        b = 2.0 * (x0 * dx + y0 * dy)
        c = x0 * x0 + y0 * y0 - r_sq
        disc = b * b - 4.0 * a * c
        if disc < 0.0:
            continue
        sqrt_disc = math.sqrt(max(0.0, disc))
        for t in ((-b + sqrt_disc) / (2.0 * a), (-b - sqrt_disc) / (2.0 * a)):
            if 0.0 <= t <= 1.0:
                hx = x0 + t * dx
                hy = y0 + t * dy
                if hy > 0.0:
                    if best_hit is None or i > best_hit[0] or (i == best_hit[0] and t > best_hit[1]):
                        best_hit = (i, t, hx, hy)

    if best_hit is not None:
        seg_idx, t, tx, ty_rear = best_hit
        mode = "circle_intersection"
    else:
        # Check whether the path ends before L_d or starts beyond L_d
        d_first = math.hypot(pts_x[0], pts_y_rear[0])
        if d_first >= r_target:
            seg_idx, t, tx, ty_rear = 0, 0.0, pts_x[0], pts_y_rear[0]
            mode = "first_waypoint_fallback"
        else:
            seg_idx = len(waypoints) - 1
            t, tx, ty_rear = 1.0, pts_x[-1], pts_y_rear[-1]
            mode = "end_waypoint_fallback"

    eff_ld = math.hypot(tx, ty_rear)
    return {
        "mode": mode,
        "segment_index": seg_idx,
        "segment_t": round(t, 4),
        "lateral_m": round(tx, 4),
        "forward_from_rear_axle_m": round(ty_rear, 4),
        "forward_cam_m": round(ty_rear - cam_fwd_from_rear_m, 4),
        "requested_lookahead_m": round(r_target, 4),
        "effective_lookahead_m": round(eff_ld, 4),
    }


def sample_ackermann_arc(
    curvature_inv_m: float,
    arc_length_m: float,
    cam_fwd_from_rear_m: float,
    n_points: int = 28,
) -> list[list[float]]:
    """Sample constant-curvature vehicle trajectory in camera-ground (lat_m, fwd_cam_m) coords."""
    s_max = max(0.05, float(arc_length_m))
    s_vals = np.linspace(0.0, s_max, max(2, n_points))
    kappa = float(curvature_inv_m)
    pts: list[list[float]] = []
    for s in s_vals:
        if abs(kappa) < 1e-5:
            lat = 0.0
            y_rear = float(s)
        else:
            R = 1.0 / kappa
            theta = float(s) * kappa
            # +kappa curves right (+lat): center at (+R, 0), rear axle starts at (0, 0) heading +y
            lat = R * (1.0 - math.cos(theta))
            y_rear = R * math.sin(theta)
        fwd_cam = y_rear - cam_fwd_from_rear_m
        if fwd_cam >= 0.0:
            pts.append([round(lat, 4), round(fwd_cam, 4)])
    return pts


def compute_throttle_policy(
    plan: dict[str, Any],
    commanded_curvature_inv_m: float,
    config: ControllerConfig,
) -> dict[str, Any]:
    """Compute deterministic normalized forward throttle in [0.0, 1.0] (Decision 15)."""
    if not plan.get("valid", False):
        return {
            "mode": config.throttle_mode,
            "normalized_throttle": 0.0,
            "reference_motor_pwm": 0.0,
            "stop_requested": True,
            "stop_reason": plan.get("invalid_reason") or "invalid_path",
            "factors": {
                "curvature": 0.0,
                "clearance_buffer": 0.0,
                "path_length": 0.0,
                "confidence": 0.0,
                "combined": 0.0,
            },
        }

    mt = plan.get("metrics", {})
    abs_k = max(abs(float(commanded_curvature_inv_m)), abs(float(mt.get("max_abs_curvature_inv_m", 0.0))) * 0.7)
    edge_buf = float(mt.get("min_edge_buffer_m", 0.0))
    path_len = float(mt.get("path_length_m", 0.0))
    mean_prob = float(mt.get("mean_p_sidewalk", 0.0))

    f_curv = _linear_ramp(
        abs_k, config.curv_full_speed_inv_m, config.curv_slow_inv_m, 1.0, config.curv_min_factor
    )
    f_clr = _linear_ramp(
        edge_buf, config.buffer_slow_m, config.buffer_full_speed_m, config.buffer_min_factor, 1.0
    )
    f_len = _linear_ramp(
        path_len, config.length_slow_m, config.length_full_speed_m, config.length_min_factor, 1.0
    )
    f_conf = _linear_ramp(
        mean_prob, config.conf_slow, config.conf_full_speed, config.conf_min_factor, 1.0
    )
    combined = f_curv * f_clr * f_len * f_conf

    if config.throttle_mode == "fixed_low":
        norm_t = _clamp(config.fixed_low_throttle, 0.0, 1.0)
    elif config.throttle_mode == "max":
        norm_t = _clamp(config.max_cruise_throttle, 0.0, 1.0)
    else:
        raw_t = config.max_cruise_throttle * combined
        norm_t = _clamp(raw_t, config.min_moving_throttle, config.max_cruise_throttle)

    ref_pwm = normalized_throttle_to_reference_pwm(norm_t, config.motor_min_move_pwm)
    return {
        "mode": config.throttle_mode,
        "normalized_throttle": round(norm_t, 4),
        "reference_motor_pwm": round(ref_pwm, 4),
        "stop_requested": False,
        "stop_reason": None,
        "factors": {
            "curvature": round(f_curv, 4),
            "clearance_buffer": round(f_clr, 4),
            "path_length": round(f_len, 4),
            "confidence": round(f_conf, 4),
            "combined": round(combined, 4),
        },
    }


class Step4Controller:
    """Stateful 50 Hz Pure Pursuit steering & deterministic throttle controller."""

    def __init__(
        self,
        config: ControllerConfig = ControllerConfig(),
        calibration: dict[str, Any] | None = None,
    ):
        if calibration and "vehicle" in calibration:
            wb = float(calibration["vehicle"].get("wheelbase_m", config.wheelbase_m))
            if abs(wb - config.wheelbase_m) > 1e-6:
                cfg_dict = asdict(config)
                cfg_dict["wheelbase_m"] = wb
                config = ControllerConfig(**cfg_dict)
        self.config = config
        self.prev_logical_deg: float = config.logical_center_deg
        self._has_prev: bool = False

    def reset(self) -> None:
        self.prev_logical_deg = self.config.logical_center_deg
        self._has_prev = False

    def compute(
        self,
        plan: dict[str, Any],
        speed_mps: float = 0.0,
        dt_s: float = 0.02,
        apply_rate_limit: bool = True,
        lookahead_override_m: float | None = None,
    ) -> dict[str, Any]:
        """Compute Pure Pursuit logical steering and normalized throttle from a Step 3 plan."""
        t0 = time.perf_counter()
        cfg = self.config
        cam_off = float(plan.get("camera_forward_from_rear_axle_m", 0.1975))
        req_ld = (
            float(lookahead_override_m)
            if lookahead_override_m is not None
            else select_lookahead_distance(cfg, speed_mps=speed_mps)
        )

        if not plan.get("valid", False) or not plan.get("waypoints"):
            raw_logical = cfg.logical_center_deg
            final_logical = raw_logical
            if apply_rate_limit and self._has_prev and dt_s > 0.0:
                max_step = cfg.max_logical_steering_rate_deg_per_s * dt_s
                final_logical = _clamp(raw_logical, self.prev_logical_deg - max_step, self.prev_logical_deg + max_step)
            self.prev_logical_deg = final_logical
            self._has_prev = True
            throttle = compute_throttle_policy(plan, 0.0, cfg)
            handoff = evaluate_pi_steering_handoff(final_logical, 0.0, cfg)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return {
                "controller_id": cfg.controller_id,
                "valid": False,
                "stop_requested": True,
                "stop_reason": plan.get("invalid_reason") or "invalid_path",
                "target": None,
                "steering": {
                    "curvature_inv_m": 0.0,
                    "curvature_deg_per_m": 0.0,
                    "turning_radius_m": None,
                    "wheel_angle_deg": 0.0,
                    "wheel_angle_rad": 0.0,
                    "wheel_angle_clamped_deg": 0.0,
                    "wheel_angle_clamped_rad": 0.0,
                    "saturated": False,
                    "rate_limited": abs(final_logical - raw_logical) > 1e-6,
                    "normalized_steering": round((final_logical - cfg.logical_center_deg) / cfg.logical_half_span_deg, 4),
                    "raw_logical_deg": round(raw_logical, 2),
                    "logical_deg": round(final_logical, 2),
                    **handoff,
                },
                "throttle": throttle,
                "predicted_arc_m": [],
                "control_stage_ms": round(elapsed_ms, 3),
                "config": asdict(cfg),
            }

        target = find_lookahead_target(plan["waypoints"], req_ld, cam_fwd_from_rear_m=cam_off)
        assert target is not None
        tx = float(target["lateral_m"])
        eff_ld = max(0.10, float(target["effective_lookahead_m"]))
        kappa_max = max_curvature_from_config(cfg)
        kappa = (2.0 * tx) / (eff_ld * eff_ld)
        wheel_rad = math.atan(cfg.wheelbase_m * kappa)
        wheel_deg = math.degrees(wheel_rad)

        if cfg.steering_map_mode == "equal_curvature":
            kappa_clamped = _clamp(kappa, -kappa_max, kappa_max)
            saturated = abs(kappa) > kappa_max + 1e-6
            norm_raw = kappa_clamped / kappa_max if kappa_max > 1e-9 else 0.0
            wheel_clamped_rad = math.atan(cfg.wheelbase_m * kappa_clamped)
            wheel_clamped_deg = math.degrees(wheel_clamped_rad)
        else:
            wheel_clamped_deg = _clamp(wheel_deg, -cfg.max_wheel_angle_deg, cfg.max_wheel_angle_deg)
            wheel_clamped_rad = math.radians(wheel_clamped_deg)
            saturated = abs(wheel_deg) > cfg.max_wheel_angle_deg + 1e-6
            norm_raw = wheel_clamped_deg / cfg.max_wheel_angle_deg

        raw_logical = cfg.logical_center_deg + norm_raw * cfg.logical_half_span_deg
        raw_logical = _clamp(raw_logical, 0.0, 2.0 * cfg.logical_center_deg)

        final_logical = raw_logical
        if apply_rate_limit and self._has_prev and dt_s > 0.0:
            max_step = cfg.max_logical_steering_rate_deg_per_s * dt_s
            final_logical = _clamp(raw_logical, self.prev_logical_deg - max_step, self.prev_logical_deg + max_step)
        rate_limited = abs(final_logical - raw_logical) > 1e-6
        self.prev_logical_deg = final_logical
        self._has_prev = True

        norm_final = (final_logical - cfg.logical_center_deg) / cfg.logical_half_span_deg
        if cfg.steering_map_mode == "equal_curvature":
            effective_kappa = norm_final * kappa_max
            effective_wheel_rad = math.atan(cfg.wheelbase_m * effective_kappa)
            effective_wheel_deg = math.degrees(effective_wheel_rad)
        else:
            effective_wheel_deg = norm_final * cfg.max_wheel_angle_deg
            effective_wheel_rad = math.radians(effective_wheel_deg)
            effective_kappa = math.tan(effective_wheel_rad) / cfg.wheelbase_m
        turning_r = (1.0 / abs(effective_kappa)) if abs(effective_kappa) > 1e-4 else None

        handoff = evaluate_pi_steering_handoff(final_logical, effective_kappa, cfg)
        throttle = compute_throttle_policy(plan, effective_kappa, cfg)
        arc_pts = sample_ackermann_arc(
            effective_kappa,
            arc_length_m=min(eff_ld + 0.15, 2.5),
            cam_fwd_from_rear_m=cam_off,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        return {
            "controller_id": cfg.controller_id,
            "valid": True,
            "stop_requested": False,
            "stop_reason": None,
            "target": target,
            "steering": {
                "curvature_inv_m": round(effective_kappa, 4),
                "curvature_deg_per_m": round(math.degrees(effective_kappa), 2),
                "turning_radius_m": round(turning_r, 3) if turning_r is not None else None,
                "wheel_angle_deg": round(wheel_deg, 2),
                "wheel_angle_rad": round(wheel_rad, 4),
                "wheel_angle_clamped_deg": round(effective_wheel_deg, 2),
                "wheel_angle_clamped_rad": round(effective_wheel_rad, 4),
                "saturated": saturated,
                "rate_limited": rate_limited,
                "normalized_steering": round(norm_final, 4),
                "raw_logical_deg": round(raw_logical, 2),
                "logical_deg": round(final_logical, 2),
                **handoff,
            },
            "throttle": throttle,
            "predicted_arc_m": arc_pts,
            "control_stage_ms": round(elapsed_ms, 3),
            "config": asdict(cfg),
        }


def compute_control_single_frame(
    plan: dict[str, Any],
    calibration: dict[str, Any] | None = None,
    config: ControllerConfig = ControllerConfig(),
    speed_mps: float = 0.0,
    lookahead_override_m: float | None = None,
) -> dict[str, Any]:
    """Stateless convenience helper for single-frame offline evaluation."""
    ctrl = Step4Controller(config=config, calibration=calibration)
    return ctrl.compute(
        plan,
        speed_mps=speed_mps,
        dt_s=0.02,
        apply_rate_limit=False,
        lookahead_override_m=lookahead_override_m,
    )


def simulate_bicycle_closed_loop(
    world_path_xy: np.ndarray,
    start_x: float = 0.0,
    start_y: float = 0.0,
    start_yaw_rad: float = 0.0,
    speed_mps: float = 1.0,
    dt_s: float = 0.02,
    steps: int = 350,
    config: ControllerConfig = ControllerConfig(),
    steering_tau_s: float = 0.0,
    steering_dead_time_s: float = 0.0,
) -> dict[str, Any]:
    """Run a 50 Hz closed-loop kinematic bicycle check against a world (x_right, y_fwd) path.

    Supports optional measured SysId steering actuator lag (`steering_tau_s`, first-order)
    and transport delay (`steering_dead_time_s`) so Step 4 can be verified against both
    an ideal bicycle and the real measured car dynamics (tau=0.231 s, dead_time=0.082 s).

    Heading convention: yaw = 0 points along +y (forward), +yaw turns right toward +x.
    """
    ctrl = Step4Controller(config=config)
    x, y, yaw = float(start_x), float(start_y), float(start_yaw_rad)
    kappa_max = max_curvature_from_config(config)
    delay_ticks = max(0, int(round(max(0.0, float(steering_dead_time_s)) / dt_s)))
    cmd_queue: deque[float] = deque([0.0] * delay_ticks)
    actual_kappa = 0.0
    lag_alpha = (
        1.0 - math.exp(-dt_s / float(steering_tau_s))
        if float(steering_tau_s) > 1e-6
        else 1.0
    )

    traj = [[x, y, yaw]]
    cross_track_errors: list[float] = []
    logical_history: list[float] = []

    for _ in range(steps):
        # Transform world path into vehicle rear-axle frame (x_lat=right, y_fwd=ahead)
        dx = world_path_xy[:, 0] - x
        dy = world_path_xy[:, 1] - y
        c, s = math.cos(yaw), math.sin(yaw)
        # Forward axis = (sin(yaw), cos(yaw)), right axis = (cos(yaw), -sin(yaw))
        fwd_rear = dx * s + dy * c
        lat_rear = dx * c - dy * s

        # Nearest point index & true perpendicular cross-track distance to adjacent segment
        dists = np.hypot(dx, dy)
        nearest_idx = int(np.argmin(dists))
        cte = float(dists[nearest_idx])
        for seg_a in (nearest_idx - 1, nearest_idx):
            if 0 <= seg_a < len(world_path_xy) - 1:
                ax, ay = float(world_path_xy[seg_a, 0]), float(world_path_xy[seg_a, 1])
                bx, by = float(world_path_xy[seg_a + 1, 0]), float(world_path_xy[seg_a + 1, 1])
                vx, vy = bx - ax, by - ay
                v2 = vx * vx + vy * vy
                if v2 > 1e-12:
                    t_proj = _clamp(((x - ax) * vx + (y - ay) * vy) / v2, 0.0, 1.0)
                    cte = min(cte, math.hypot(x - (ax + t_proj * vx), y - (ay + t_proj * vy)))
        cross_track_errors.append(cte)
        if nearest_idx >= len(world_path_xy) - 2 and float(dists[-1]) < 0.25:
            break

        # Build local forward waypoint slice in rear-axle frame
        ahead_idx = np.flatnonzero(fwd_rear >= -0.05)
        ahead_idx = ahead_idx[ahead_idx >= max(0, nearest_idx - 1)]
        if ahead_idx.size < 2:
            break
        local_wps = [
            {
                "lateral_m": float(lat_rear[i]),
                "forward_m": float(fwd_rear[i]),
                "forward_from_rear_axle_m": float(fwd_rear[i]),
            }
            for i in ahead_idx[:40]
        ]
        fake_plan = {
            "valid": True,
            "camera_forward_from_rear_axle_m": 0.0,
            "waypoints": local_wps,
            "metrics": {
                "path_length_m": 3.0,
                "min_edge_buffer_m": 0.40,
                "mean_p_sidewalk": 0.99,
                "max_abs_curvature_inv_m": 0.4,
            },
        }
        cmd = ctrl.compute(fake_plan, speed_mps=speed_mps, dt_s=dt_s, apply_rate_limit=True)
        logical_deg = float(cmd["steering"]["logical_deg"])
        logical_history.append(logical_deg)
        norm_steer = (logical_deg - config.logical_center_deg) / config.logical_half_span_deg
        if config.steering_map_mode == "equal_curvature":
            target_kappa = norm_steer * kappa_max
        else:
            delta_rad = math.radians(norm_steer * config.max_wheel_angle_deg)
            target_kappa = math.tan(delta_rad) / config.wheelbase_m

        if delay_ticks > 0:
            cmd_queue.append(target_kappa)
            delayed_kappa = cmd_queue.popleft()
        else:
            delayed_kappa = target_kappa
        actual_kappa += lag_alpha * (delayed_kappa - actual_kappa)

        # Kinematic bicycle step (+kappa turns right -> +yaw)
        x += speed_mps * math.sin(yaw) * dt_s
        y += speed_mps * math.cos(yaw) * dt_s
        yaw += speed_mps * actual_kappa * dt_s
        traj.append([x, y, yaw])

    diffs_deg = np.abs(np.diff(logical_history)) if len(logical_history) >= 2 else np.array([0.0])
    return {
        "steps_run": len(traj) - 1,
        "reached_goal": bool(np.hypot(x - world_path_xy[-1, 0], y - world_path_xy[-1, 1]) < 0.35),
        "max_cross_track_m": round(float(max(cross_track_errors)) if cross_track_errors else 0.0, 4),
        "final_cross_track_m": round(float(cross_track_errors[-1]) if cross_track_errors else 0.0, 4),
        "max_logical_step_deg": round(float(np.max(diffs_deg)), 3),
        "steering_tau_s": round(float(steering_tau_s), 3),
        "steering_dead_time_s": round(float(steering_dead_time_s), 3),
        "trajectory": traj,
    }
