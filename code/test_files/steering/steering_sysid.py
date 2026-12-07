#!/usr/bin/env python3
"""steering_sysid.py — FRC SysId-inspired steering characterization for SidewalkPilot.

Uses the MG24 IMU yaw rate and Hall wheel speed to measure:
  1. Quasistatic sweep (left + right + both center approaches):
       - True straight center C (and kF = C - 90)
       - Linkage backlash / hysteresis kS (left-return vs right-return gap)
       - Separate left/right steering gains (curvature deg/m per servo deg)
       - Symmetric 3-point servo map (L, C, R) so max-left == max-right turn radius
  2. Speed-check diagnostic (slow vs fast throttle at straight):
       - Separates front steering offset from rear drive-motor imbalance
  3. Dynamic step response (left & right +15/-15 deg steps at 50 Hz):
       - Steering + chassis gain and lag time constant tau
       - Conservative starting PIDF values (kP, kI, kD, kF) for V1H3 TUNE

Run on the Raspberry Pi 5 (stop the main car service first):
    sudo systemctl stop sidewalkpilot-rpi-car.service
    python3 code/test_files/steering/steering_sysid.py

Resume an interrupted session:
    python3 code/test_files/steering/steering_sysid.py --resume --out sysid_run.json

Analyze a saved run offline (Mac/PC/Pi, no hardware needed):
    python3 code/test_files/steering/steering_sysid.py --analyze sysid_run.json
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

CONTROLLER_DIR = Path(__file__).resolve().parents[2] / "controller" / "current"
if str(CONTROLLER_DIR) not in sys.path:
    sys.path.insert(0, str(CONTROLLER_DIR))

DEFAULT_CENTER_ANGLES = (80.0, 90.0, 100.0, 110.0, 120.0)
DEFAULT_LEFT_SWEEP = (60.0, 40.0, 20.0, 0.0)
DEFAULT_RIGHT_SWEEP = (140.0, 160.0, 180.0)
DEFAULT_ALL_ANGLES = (0.0, 20.0, 40.0, 60.0, 75.0, 90.0, 105.0, 120.0, 140.0, 160.0, 180.0)


# ---------------------------------------------------------------------------
# Pure-Python SysId math & regression (runs offline with zero hardware deps)
# ---------------------------------------------------------------------------

def linear_ols(xs: Sequence[float], ys: Sequence[float]) -> Dict[str, float]:
    """Fit y = slope * x + intercept via ordinary least squares; return slope, intercept, r2, rmse."""
    n = len(xs)
    if n < 2 or len(ys) != n:
        return {"slope": float("nan"), "intercept": float("nan"), "r2": float("nan"), "rmse": float("nan"), "n": n}
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx < 1e-12:
        return {"slope": float("nan"), "intercept": my, "r2": 0.0, "rmse": float("nan"), "n": n}
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    slope = sxy / sxx
    intercept = my - slope * mx
    ss_res = sum((y - (slope * x + intercept)) ** 2 for x, y in zip(xs, ys))
    ss_tot = sum((y - my) ** 2 for y in ys)
    r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 1e-12 else 1.0
    rmse = math.sqrt(ss_res / n)
    return {"slope": slope, "intercept": intercept, "r2": r2, "rmse": rmse, "n": n}


def _zero_crossing_from_points(points: Sequence[Tuple[float, float]]) -> Tuple[Optional[float], Dict[str, float]]:
    """Find servo angle where curvature crosses 0. Uses local linear interpolation if a bracket exists,
    and also returns an OLS linear fit across the supplied points for diagnostics/fallback."""
    clean = sorted((float(a), float(k)) for a, k in points if math.isfinite(a) and math.isfinite(k))
    fit = linear_ols([p[0] for p in clean], [p[1] for p in clean])
    for (a1, k1), (a2, k2) in zip(clean, clean[1:]):
        if (k1 <= 0.0 <= k2) or (k2 <= 0.0 <= k1):
            if abs(k2 - k1) < 1e-12:
                return a1, fit
            return a1 + (0.0 - k1) * (a2 - a1) / (k2 - k1), fit
    if math.isfinite(fit["slope"]) and abs(fit["slope"]) > 1e-6:
        root = -fit["intercept"] / fit["slope"]
        if 0.0 <= root <= 180.0:
            return root, fit
    return None, fit


def _invert_piecewise_monotone(points: Sequence[Tuple[float, float]], target_y: float) -> Optional[float]:
    """Given (x, y) sorted by x, interpolate x where y == target_y."""
    pts = sorted((float(x), float(y)) for x, y in points if math.isfinite(x) and math.isfinite(y))
    if len(pts) < 2:
        return None
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        if (y1 <= target_y <= y2) or (y2 <= target_y <= y1):
            if abs(y2 - y1) < 1e-12:
                return x1
            return x1 + (target_y - y1) * (x2 - x1) / (y2 - y1)
    return None


def _round_to_step(value: float, step: float, lo: float, hi: float) -> float:
    clamped = max(lo, min(hi, float(value)))
    return round(round(clamped / step) * step, 4)


def _trim_saturated_endpoints(
    branch_pts: Sequence[Tuple[float, float]],
    side: str,
    rel_slope_threshold: float = 0.25,
) -> Tuple[List[Tuple[float, float]], bool]:
    """Detect mechanical stop saturation at the outer extreme of a left or right branch.

    Returns (usable_points_including_center_to_last_active, saturated_flag).
    """
    pts = sorted((float(a), float(k)) for a, k in branch_pts if math.isfinite(a) and math.isfinite(k))
    if len(pts) < 3:
        return pts, False
    # Order from center outward so index -1 is always the outermost stop.
    ordered = list(reversed(pts)) if side == "left" else list(pts)
    slopes = []
    for (a1, k1), (a2, k2) in zip(ordered, ordered[1:]):
        da = a2 - a1
        if abs(da) > 1e-6:
            slopes.append((k2 - k1) / da)
    if not slopes:
        return pts, False
    # Reference slope = median of positive slopes (since curvature increases with servo angle).
    pos_slopes = sorted(s for s in slopes if s > 0.0)
    if not pos_slopes:
        return pts, False
    ref_slope = pos_slopes[len(pos_slopes) // 2]
    saturated = False
    while len(ordered) >= 3:
        a1, k1 = ordered[-2]
        a2, k2 = ordered[-1]
        seg_slope = (k2 - k1) / (a2 - a1) if abs(a2 - a1) > 1e-6 else 0.0
        if seg_slope < ref_slope * rel_slope_threshold:
            ordered.pop()
            saturated = True
        else:
            break
    return sorted(ordered), saturated


def analyze_step_trace(trace: Sequence[Dict[str, float]], step_time_s: float, step_deg: float, ref_speed_mps: float = 1.0) -> Dict[str, Any]:
    """Analyze a single 50 Hz dynamic step trace to estimate gain G_ref, dead time t_d, and time constant tau."""
    pre = [s for s in trace if s["t"] < step_time_s - 0.02 and s.get("speed_mps", 0.0) > 0.08]
    post = [s for s in trace if s["t"] >= step_time_s and s.get("speed_mps", 0.0) > 0.08]
    if len(pre) < 3 or len(post) < 5 or abs(step_deg) < 1e-3:
        return {"valid": False, "reason": "insufficient_samples"}

    pre_yaw = sum(s["yaw_dps"] for s in pre[-10:]) / len(pre[-10:])
    # Steady-state window = last 35% of the post-step samples.
    tail_n = max(3, int(len(post) * 0.35))
    tail = post[-tail_n:]
    post_yaw = sum(s["yaw_dps"] for s in tail) / len(tail)
    post_speed = sum(s["speed_mps"] for s in tail) / len(tail)
    delta_yaw = post_yaw - pre_yaw
    if abs(delta_yaw) < 2.0 or post_speed < 0.08:
        return {"valid": False, "reason": "tiny_response_or_speed"}

    # Normalize plant gain to ref_speed_mps: (deg/s yaw change per deg servo) at v = ref_speed_mps.
    raw_gain = delta_yaw / step_deg
    gain_at_ref = raw_gain * (ref_speed_mps / post_speed)

    target_10 = pre_yaw + 0.10 * delta_yaw
    target_63 = pre_yaw + 0.632 * delta_yaw
    sign = 1.0 if delta_yaw > 0 else -1.0

    t_10 = None
    t_63 = None
    for s in post:
        if t_10 is None and (s["yaw_dps"] - target_10) * sign >= 0.0:
            t_10 = max(0.0, s["t"] - step_time_s)
        if t_63 is None and (s["yaw_dps"] - target_63) * sign >= 0.0:
            t_63 = max(0.0, s["t"] - step_time_s)
            break

    dead_time = t_10 if t_10 is not None else 0.02
    tau = max(0.04, (t_63 - dead_time) if (t_63 is not None and t_63 > dead_time) else (t_63 or 0.15))
    return {
        "valid": True,
        "step_deg": float(step_deg),
        "pre_yaw_dps": pre_yaw,
        "post_yaw_dps": post_yaw,
        "delta_yaw_dps": delta_yaw,
        "post_speed_mps": post_speed,
        "gain_at_ref": gain_at_ref,
        "dead_time_s": dead_time,
        "tau_s": tau,
    }


def analyze_sysid(data: Dict[str, Any], symmetric_margin: float = 0.95, ref_speed_mps: float = 1.0) -> Dict[str, Any]:
    """Run full FRC-SysId-style analysis on recorded quasistatic, speed-check, and dynamic step data."""
    quasi = [
        row for row in data.get("quasistatic", [])
        if row.get("speed_mps", 0.0) > 0.08 and math.isfinite(row.get("curvature_deg_per_m", float("nan")))
    ]
    if len(quasi) < 4:
        raise ValueError(f"Need at least 4 valid quasistatic hops, found {len(quasi)}.")

    # --- 1. Backlash & true straight center C ---
    left_app = [(r["servo_deg"], r["curvature_deg_per_m"]) for r in quasi if r.get("approach") == "from_L"]
    right_app = [(r["servo_deg"], r["curvature_deg_per_m"]) for r in quasi if r.get("approach") == "from_R"]
    all_pts = [(r["servo_deg"], r["curvature_deg_per_m"]) for r in quasi]

    c_left, fit_cl = _zero_crossing_from_points(left_app) if len(left_app) >= 2 else (None, {})
    c_right, fit_cr = _zero_crossing_from_points(right_app) if len(right_app) >= 2 else (None, {})

    if c_left is not None and c_right is not None:
        center_c = 0.5 * (c_left + c_right)
        backlash_ks = 0.5 * abs(c_left - c_right)
    else:
        c_any, _ = _zero_crossing_from_points(all_pts)
        center_c = c_any if c_any is not None else 90.0
        backlash_ks = 0.0

    # --- 2. Separate left & right turn branches (anchored at (C, 0)) ---
    # Group duplicate servo angles by mean curvature for each side's monotone curve.
    by_angle: Dict[float, List[float]] = {}
    for r in quasi:
        by_angle.setdefault(round(float(r["servo_deg"]), 2), []).append(float(r["curvature_deg_per_m"]))
    averaged = sorted((ang, sum(ks) / len(ks)) for ang, ks in by_angle.items())

    left_raw = [(a, k) for a, k in averaged if a < center_c - 1.0] + [(center_c, 0.0)]
    right_raw = [(center_c, 0.0)] + [(a, k) for a, k in averaged if a > center_c + 1.0]

    left_usable, left_saturated = _trim_saturated_endpoints(left_raw, side="left")
    right_usable, right_saturated = _trim_saturated_endpoints(right_raw, side="right")

    left_fit = linear_ols([a - center_c for a, _ in left_usable], [k for _, k in left_usable])
    right_fit = linear_ols([a - center_c for a, _ in right_usable], [k for _, k in right_usable])

    # Maximum achievable clean curvature on each side (negative for left, positive for right).
    max_left_curv = abs(min((k for _, k in left_usable), default=0.0))
    max_right_curv = abs(max((k for _, k in right_usable), default=0.0))
    shared_max_curv = min(max_left_curv, max_right_curv) * max(0.5, min(1.0, float(symmetric_margin)))

    left_limit = _invert_piecewise_monotone(left_usable, -shared_max_curv)
    right_limit = _invert_piecewise_monotone(right_usable, +shared_max_curv)
    if left_limit is None and math.isfinite(left_fit["slope"]) and left_fit["slope"] > 1e-6:
        left_limit = max(0.0, center_c - shared_max_curv / left_fit["slope"])
    if right_limit is None and math.isfinite(right_fit["slope"]) and right_fit["slope"] > 1e-6:
        right_limit = min(180.0, center_c + shared_max_curv / right_fit["slope"])
    left_limit = max(0.0, min(center_c, left_limit if left_limit is not None else 0.0))
    right_limit = min(180.0, max(center_c, right_limit if right_limit is not None else 180.0))

    # --- 3. Speed-check diagnostic (motor imbalance vs pure steering trim) ---
    speed_check = data.get("speed_check", [])
    motor_diag: Dict[str, Any] = {"tested": False}
    if len(speed_check) >= 2:
        sc_valid = sorted(
            (r for r in speed_check if r.get("speed_mps", 0.0) > 0.08 and math.isfinite(r.get("curvature_deg_per_m", float("nan")))),
            key=lambda r: r["speed_mps"],
        )
        if len(sc_valid) >= 2:
            slow, fast = sc_valid[0], sc_valid[-1]
            curv_diff = fast["curvature_deg_per_m"] - slow["curvature_deg_per_m"]
            motor_diag = {
                "tested": True,
                "slow_speed_mps": slow["speed_mps"],
                "fast_speed_mps": fast["speed_mps"],
                "slow_curv": slow["curvature_deg_per_m"],
                "fast_curv": fast["curvature_deg_per_m"],
                "curv_diff_deg_per_m": curv_diff,
                "motor_imbalance_suspected": abs(curv_diff) > 4.0,
            }

    # --- 4. Dynamic step response -> physics-based starting PIDF ---
    step_analyses = []
    for st in data.get("dynamic_steps", []):
        res = analyze_step_trace(
            st.get("trace", []),
            step_time_s=float(st.get("step_time_s", 0.6)),
            step_deg=float(st.get("step_deg", 15.0)),
            ref_speed_mps=ref_speed_mps,
        )
        if res.get("valid"):
            step_analyses.append(res)

    # Plant gain G_ref [(deg/s)/deg at v=ref_speed_mps]: prefer dynamic step, fall back to quasistatic slope.
    valid_slopes = [s for s in (left_fit.get("slope"), right_fit.get("slope")) if s is not None and math.isfinite(s) and s > 0.05]
    quasi_gain_ref = (sum(valid_slopes) / len(valid_slopes)) * ref_speed_mps if valid_slopes else 0.6

    if step_analyses:
        pos_gains = [abs(s["gain_at_ref"]) for s in step_analyses if abs(s["gain_at_ref"]) > 0.05]
        g_ref = sum(pos_gains) / len(pos_gains) if pos_gains else quasi_gain_ref
        tau_s = sum(s["tau_s"] for s in step_analyses) / len(step_analyses)
        dead_time_s = sum(s["dead_time_s"] for s in step_analyses) / len(step_analyses)
        pid_source = "dynamic_step"
    else:
        g_ref = quasi_gain_ref
        tau_s = 0.15
        dead_time_s = 0.04
        pid_source = "quasistatic_fallback"

    # Conservative IMC-style first-order-plus-dead-time tuning for YawController:
    # closed-loop time constant lambda = max(2.0 * tau, 3.0 * dead_time, 0.25s) -> smooth, no weaving.
    lam = max(2.0 * tau_s, 3.0 * dead_time_s, 0.25)
    raw_kp = tau_s / (max(0.1, g_ref) * (lam + dead_time_s))
    # Gentle integral time Ti = max(15 * tau, 5.0s) so backlash clears without deceleration lurch.
    ti = max(15.0 * tau_s, 5.0)
    raw_ki = raw_kp / ti
    # Light derivative damping only proportional to dead-time lag.
    raw_kd = raw_kp * min(0.15, 0.35 * dead_time_s)

    rec_kp = _round_to_step(raw_kp, 0.05, 0.05, 5.0)
    rec_ki = _round_to_step(raw_ki, 0.005, 0.0, 0.25)
    rec_kd = _round_to_step(raw_kd, 0.005, 0.0, 0.2)
    rec_kf = _round_to_step(center_c - 90.0, 0.5, -90.0, 90.0)

    return {
        "center_c_deg": center_c,
        "center_from_left_deg": c_left,
        "center_from_right_deg": c_right,
        "backlash_ks_deg": backlash_ks,
        "left_limit_l_deg": left_limit,
        "right_limit_r_deg": right_limit,
        "shared_max_curv_deg_per_m": shared_max_curv,
        "max_left_curv_deg_per_m": max_left_curv,
        "max_right_curv_deg_per_m": max_right_curv,
        "left_saturated": left_saturated,
        "right_saturated": right_saturated,
        "left_fit": left_fit,
        "right_fit": right_fit,
        "center_left_fit": fit_cl,
        "center_right_fit": fit_cr,
        "motor_diag": motor_diag,
        "step_analyses": step_analyses,
        "plant_gain_ref": g_ref,
        "plant_tau_s": tau_s,
        "plant_dead_time_s": dead_time_s,
        "pid_source": pid_source,
        "recommended_pidf": {
            "kP": rec_kp,
            "kI": rec_ki,
            "kD": rec_kd,
            "kF": rec_kf,
        },
    }


def format_report(summary: Dict[str, Any]) -> str:
    """Format a human-readable FRC-SysId-style summary report."""
    lines = ["", "=== SidewalkPilot Steering SysId Summary ==="]
    c = summary["center_c_deg"]
    cl = summary["center_from_left_deg"]
    cr = summary["center_from_right_deg"]
    ks = summary["backlash_ks_deg"]
    l_deg = summary["left_limit_l_deg"]
    r_deg = summary["right_limit_r_deg"]
    kmax = summary["shared_max_curv_deg_per_m"]
    lf = summary["left_fit"]
    rf = summary["right_fit"]
    pidf = summary["recommended_pidf"]

    lines.append(f"True straight center C : {c:6.2f} deg   (kF = {c - 90.0:+.2f} deg)")
    if cl is not None and cr is not None:
        lines.append(f"Backlash (kS)          : +/-{ks:.2f} deg  (from-left {cl:.2f} deg, from-right {cr:.2f} deg)")
    else:
        lines.append("Backlash (kS)          : not measured from both directions")
    lines.append(
        f"Equal-turn 3-point map : L = {l_deg:6.2f} deg | C = {c:6.2f} deg | R = {r_deg:6.2f} deg"
        f"   (matched +/-{kmax:.1f} deg/m)"
    )
    lines.append(
        f"Left vs Right gain     : m_L = {lf['slope']:.3f} (R^2={lf['r2']:.3f}), "
        f"m_R = {rf['slope']:.3f} (R^2={rf['r2']:.3f})  [deg/m per deg]"
    )
    if summary["left_saturated"] or summary["right_saturated"]:
        sat_sides = [s for s, flag in (("LEFT", summary["left_saturated"]), ("RIGHT", summary["right_saturated"])) if flag]
        lines.append(f"Mechanical stop note   : Saturation trimmed on {' & '.join(sat_sides)} outer endpoint(s).")

    md = summary["motor_diag"]
    if md.get("tested"):
        status = "WARNING (check LEFT/RIGHT_MOTOR_PWM_SCALE)" if md["motor_imbalance_suspected"] else "OK (drift is steering, not motor)"
        lines.append(
            f"Motor balance check    : {status} "
            f"[slow {md['slow_speed_mps']:.2f} m/s -> {md['slow_curv']:+.1f} deg/m, "
            f"fast {md['fast_speed_mps']:.2f} m/s -> {md['fast_curv']:+.1f} deg/m]"
        )

    lines.append(
        f"Dynamic plant ({summary['pid_source']}): "
        f"gain={summary['plant_gain_ref']:.3f} (deg/s)/deg @ 1 m/s, "
        f"tau={summary['plant_tau_s']:.3f} s, dead_time={summary['plant_dead_time_s']:.3f} s"
    )
    lines.append(
        f"Starting V1H3 PIDF     : "
        f"kP = {pidf['kP']:.2f}   kI = {pidf['kI']:.3f}   kD = {pidf['kD']:.3f}   kF = {pidf['kF']:+.1f}"
    )
    lines.append("============================================")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Hardware test runner (Raspberry Pi 5)
# ---------------------------------------------------------------------------

def build_quasistatic_plan(full_both_ways: bool = False) -> List[Dict[str, Any]]:
    """Return ordered list of quasistatic hops: {id, servo_deg, refresh_deg, approach}."""
    hops: List[Dict[str, Any]] = []
    if full_both_ways:
        for a in DEFAULT_ALL_ANGLES:
            hops.append({"id": f"q_{a:.0f}_from_L", "servo_deg": a, "refresh_deg": 0.0, "approach": "from_L"})
        for a in reversed(DEFAULT_ALL_ANGLES):
            hops.append({"id": f"q_{a:.0f}_from_R", "servo_deg": a, "refresh_deg": 180.0, "approach": "from_R"})
        return hops

    # Default smart 15-hop SysId plan:
    #   - 8 center hops (75, 90, 105, 120 from both 0 and 180) -> exact C and backlash kS
    #   - 4 left turns (60, 40, 20, 0 from 90) -> left gain & max left curvature
    #   - 3 right turns (140, 160, 180 from 90) -> right gain & max right curvature
    for a in DEFAULT_CENTER_ANGLES:
        hops.append({"id": f"q_{a:.0f}_from_L", "servo_deg": a, "refresh_deg": 0.0, "approach": "from_L"})
    for a in reversed(DEFAULT_CENTER_ANGLES):
        hops.append({"id": f"q_{a:.0f}_from_R", "servo_deg": a, "refresh_deg": 180.0, "approach": "from_R"})
    for a in DEFAULT_LEFT_SWEEP:
        hops.append({"id": f"q_{a:.0f}_left", "servo_deg": a, "refresh_deg": 90.0, "approach": "from_C"})
    for a in DEFAULT_RIGHT_SWEEP:
        hops.append({"id": f"q_{a:.0f}_right", "servo_deg": a, "refresh_deg": 90.0, "approach": "from_C"})
    return hops


def _save_run(out_path: Path, data: Dict[str, Any]) -> None:
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(out_path)


def run_hardware_sysid(args: argparse.Namespace) -> int:
    try:
        from gpiozero import Device, DigitalInputDevice, PWMOutputDevice
        try:
            from gpiozero.pins.lgpio import LGPIOFactory
            Device.pin_factory = LGPIOFactory()
        except Exception:
            pass
    except ImportError:
        print("gpiozero not installed — run this on the Raspberry Pi 5 (or use --analyze <file.json> offline).")
        return 1

    from rc_car_app import config as C
    from rc_car_app.hardware import PCA9685SteeringServo
    from rc_car_app.yaw_pid import ImuReader

    dist_per_pulse_m = (math.pi * (C.WHEEL_DIAMETER_CM / 100.0)) / C.PULSES_PER_REVOLUTION
    out_path = Path(args.out).expanduser()

    if args.resume and out_path.exists():
        data = json.loads(out_path.read_text())
        print(f"Resumed existing SysId file: {out_path}")
    else:
        data = {
            "meta": {
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "throttle": args.throttle,
                "slow_throttle": args.slow_throttle,
                "yaw_sign": C.STEERING_YAW_PID_YAW_SIGN,
            },
            "quasistatic": [],
            "speed_check": [],
            "dynamic_steps": [],
        }

    servo = PCA9685SteeringServo(
        channel=C.PCA9685_SERVO_CHANNEL,
        address=C.PCA9685_I2C_ADDRESS,
        frequency_hz=C.PCA9685_FREQUENCY_HZ,
        min_pulse_us=C.STEERING_SERVO_MIN_PULSE_US,
        max_pulse_us=C.STEERING_SERVO_MAX_PULSE_US,
        actuation_range_deg=C.STEERING_SERVO_ACTUATION_RANGE_DEG,
    )
    lf = PWMOutputDevice(C.MOTOR_LEFT_FWD_PIN)
    lb = PWMOutputDevice(C.MOTOR_LEFT_BWD_PIN)
    rf = PWMOutputDevice(C.MOTOR_RIGHT_FWD_PIN)
    rb = PWMOutputDevice(C.MOTOR_RIGHT_BWD_PIN)

    pulse_count = {"n": 0}
    hall = DigitalInputDevice(C.HALL_SENSOR_GPIO_PIN, pull_up=True)
    hall.when_activated = lambda: pulse_count.__setitem__("n", pulse_count["n"] + 1)
    hall.when_deactivated = lambda: pulse_count.__setitem__("n", pulse_count["n"] + 1)

    imu = ImuReader(
        port=C.STEERING_YAW_PID_PORT,
        baud=C.STEERING_YAW_PID_BAUD,
        axis=C.STEERING_YAW_PID_AXIS,
        sign=C.STEERING_YAW_PID_YAW_SIGN,
    )

    def motors_stop():
        for d in (lf, lb, rf, rb):
            d.value = 0.0

    def motors_forward(duty: float):
        # Forward = right FWD + left BWD (left motor is mirror-mounted, matches runtime.py).
        lf.value = 0.0
        rb.value = 0.0
        rf.value = duty
        lb.value = duty

    def motors_brake():
        # AT8236 hard brake: all 4 inputs HIGH.
        for d in (lf, lb, rf, rb):
            d.value = 1.0

    def wait_for_go(prompt_label: str) -> str:
        """Ask operator before every burst. Enter=go, s=skip, q=quit & analyze."""
        if args.dry_run:
            return "go"
        while True:
            ans = input(f"\n[{prompt_label}] Aim car into clear space -> Enter=GO, s=skip, q=finish: ").strip().lower()
            if ans in ("", "g", "go"):
                return "go"
            if ans in ("s", "skip"):
                return "skip"
            if ans in ("q", "quit"):
                return "quit"

    def run_steady_burst(servo_deg: float, refresh_deg: float, throttle: float) -> Tuple[float, float, float]:
        motors_stop()
        servo.value = max(0.0, min(180.0, refresh_deg))
        time.sleep(args.seat)
        servo.value = max(0.0, min(180.0, servo_deg))
        time.sleep(args.seat)

        if not args.dry_run:
            motors_forward(throttle)
        time.sleep(args.settle)

        p0 = pulse_count["n"]
        t0 = time.monotonic()
        yaws: List[float] = []
        while time.monotonic() - t0 < args.window:
            yaws.append(imu.get_yaw())
            time.sleep(0.02)
        elapsed = max(0.05, time.monotonic() - t0)
        pulses = pulse_count["n"] - p0

        if not args.dry_run:
            motors_brake()
            time.sleep(0.3)
        motors_stop()

        avg_yaw = sum(yaws) / len(yaws) if yaws else 0.0
        speed_mps = (pulses * dist_per_pulse_m) / elapsed
        curv = (avg_yaw / speed_mps) if speed_mps > 0.08 else float("nan")
        return avg_yaw, speed_mps, curv

    def run_dynamic_step(base_deg: float, step_deg: float, throttle: float) -> Dict[str, Any]:
        motors_stop()
        servo.value = max(0.0, min(180.0, base_deg))
        time.sleep(args.seat)
        target_deg = max(0.0, min(180.0, base_deg + step_deg))
        step_time = args.step_pre
        total_time = args.step_pre + args.step_post
        trace: List[Dict[str, float]] = []

        if not args.dry_run:
            motors_forward(throttle)
        t_start = time.monotonic()
        prev_t = t_start
        prev_p = pulse_count["n"]
        stepped = False
        while True:
            now = time.monotonic()
            t_rel = now - t_start
            if t_rel >= total_time:
                break
            if not stepped and t_rel >= step_time:
                servo.value = target_deg
                stepped = True
            dt = max(1e-3, now - prev_t)
            cur_p = pulse_count["n"]
            spd = ((cur_p - prev_p) * dist_per_pulse_m) / dt
            prev_t = now
            prev_p = cur_p
            trace.append({
                "t": round(t_rel, 4),
                "servo_deg": target_deg if stepped else base_deg,
                "yaw_dps": round(imu.get_yaw(), 3),
                "speed_mps": round(spd, 3),
            })
            time.sleep(0.02)

        if not args.dry_run:
            motors_brake()
            time.sleep(0.3)
        motors_stop()
        return {
            "base_deg": base_deg,
            "step_deg": step_deg,
            "step_time_s": step_time,
            "throttle": throttle,
            "trace": trace,
        }

    try:
        motors_stop()
        servo.value = 90.0
        if not imu.start():
            print("Failed to open IMU serial port. Aborting.")
            return 1

        print(f"Waiting for MG24 IMU on {C.STEERING_YAW_PID_PORT}...")
        t_wait = time.monotonic()
        while not imu.is_fresh() and time.monotonic() - t_wait < 3.0:
            time.sleep(0.05)
        if not imu.is_fresh():
            print("No fresh IMU frames received — check UART wiring/service. Aborting.")
            return 1

        print("Learning stationary gyro zero-bias (keep car still for 1.5s)...")
        t_bias = time.monotonic()
        while time.monotonic() - t_bias < 1.5:
            imu.note_stationary()
            time.sleep(0.02)
        print(f"IMU OK (live stationary yaw = {imu.get_yaw():+.2f} deg/s).")

        # --- Phase 1: Quasistatic Sweep ---
        plan = build_quasistatic_plan(full_both_ways=args.full_both_ways)
        done_ids = {r.get("id") for r in data["quasistatic"]}
        print(f"\n=== Phase 1: Quasistatic Sweep ({len(plan)} hops total, {len(done_ids)} already done) ===")
        quit_early = False
        for idx, hop in enumerate(plan, start=1):
            if hop["id"] in done_ids:
                continue
            label = f"Phase 1 ({idx}/{len(plan)}): servo={hop['servo_deg']:.0f} [{hop['approach']} from {hop['refresh_deg']:.0f}]"
            while True:
                action = wait_for_go(label)
                if action == "skip":
                    break
                if action == "quit":
                    quit_early = True
                    break
                yaw, spd, curv = run_steady_burst(hop["servo_deg"], hop["refresh_deg"], args.throttle)
                print(f"  -> yaw={yaw:+6.1f} deg/s  speed={spd:4.2f} m/s  curvature={curv:+7.1f} deg/m")
                if not args.dry_run:
                    keep = input("     Keep this hop? [Enter=yes, r=redo]: ").strip().lower()
                    if keep == "r":
                        continue
                row = {
                    **hop,
                    "yaw_dps": round(yaw, 3),
                    "speed_mps": round(spd, 3),
                    "curvature_deg_per_m": round(curv, 3) if math.isfinite(curv) else None,
                }
                data["quasistatic"].append(row)
                _save_run(out_path, data)
                break
            if quit_early:
                break

        # Estimate current center C for Phases 2 & 3.
        est_c = 90.0
        try:
            interim = analyze_sysid(data)
            est_c = interim["center_c_deg"]
            print(f"\nPreliminary straight center C = {est_c:.1f} deg.")
        except Exception:
            pass

        # --- Phase 2: Speed-Check Diagnostic ---
        if not quit_early and not args.skip_speed_check and len(data["speed_check"]) < 2:
            print(f"\n=== Phase 2: Speed-Check Motor Balance (2 hops at C={est_c:.1f} deg) ===")
            for tag, duty in (("slow", args.slow_throttle), ("fast", args.throttle)):
                if any(r.get("tag") == tag for r in data["speed_check"]):
                    continue
                action = wait_for_go(f"Phase 2 ({tag}): servo={est_c:.1f}, throttle={duty:.2f}")
                if action == "quit":
                    quit_early = True
                    break
                if action == "skip":
                    continue
                yaw, spd, curv = run_steady_burst(est_c, 90.0, duty)
                print(f"  -> [{tag}] yaw={yaw:+6.1f} deg/s  speed={spd:4.2f} m/s  curvature={curv:+7.1f} deg/m")
                data["speed_check"].append({
                    "tag": tag,
                    "servo_deg": round(est_c, 2),
                    "throttle": duty,
                    "yaw_dps": round(yaw, 3),
                    "speed_mps": round(spd, 3),
                    "curvature_deg_per_m": round(curv, 3) if math.isfinite(curv) else None,
                })
                _save_run(out_path, data)

        # --- Phase 3: Dynamic Step Response ---
        if not quit_early and not args.skip_steps and len(data["dynamic_steps"]) < 2:
            print(f"\n=== Phase 3: Dynamic Step Response (2 hops: -{args.step_deg:.0f} and +{args.step_deg:.0f} deg) ===")
            for step_sign in (-1.0, +1.0):
                step_val = step_sign * abs(args.step_deg)
                if any(abs(r.get("step_deg", 0.0) - step_val) < 0.5 for r in data["dynamic_steps"]):
                    continue
                action = wait_for_go(f"Phase 3 step {step_val:+.0f} deg from C={est_c:.1f}")
                if action == "quit":
                    break
                if action == "skip":
                    continue
                step_rec = run_dynamic_step(est_c, step_val, args.throttle)
                st_res = analyze_step_trace(step_rec["trace"], step_rec["step_time_s"], step_rec["step_deg"])
                if st_res.get("valid"):
                    print(
                        f"  -> delta_yaw={st_res['delta_yaw_dps']:+.1f} deg/s  "
                        f"tau={st_res['tau_s']:.3f} s  gain_ref={st_res['gain_at_ref']:.3f}"
                    )
                else:
                    print(f"  -> step note: {st_res.get('reason')}")
                data["dynamic_steps"].append(step_rec)
                _save_run(out_path, data)

        _save_run(out_path, data)
        print(f"\nSaved raw SysId data to {out_path}")
        try:
            summary = analyze_sysid(data, symmetric_margin=args.margin)
            print(format_report(summary))
        except Exception as exc:
            print(f"Could not complete full analysis yet ({exc}). Re-run with --resume to finish.")
        return 0
    except KeyboardInterrupt:
        print("\nInterrupted — hard braking and saving progress.")
        _save_run(out_path, data)
        return 130
    finally:
        motors_stop()
        try:
            servo.value = 90.0
            time.sleep(0.1)
            servo.close()
        except Exception:
            pass
        imu.stop()
        for dev in (lf, lb, rf, rb, hall):
            try:
                dev.close()
            except Exception:
                pass


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="FRC SysId-inspired steering characterization for SidewalkPilot.")
    p.add_argument("--analyze", type=str, default="", help="Analyze a saved SysId JSON file offline (no hardware).")
    p.add_argument("--out", type=str, default="steering_sysid_run.json", help="Output JSON file path.")
    p.add_argument("--resume", action="store_true", help="Resume an existing --out JSON file.")
    p.add_argument("--full-both-ways", action="store_true", help="Measure all 11 angles from both left and right approaches.")
    p.add_argument("--throttle", type=float, default=1.0, help="Primary forward motor duty (default 1.0).")
    p.add_argument("--slow-throttle", type=float, default=0.70, help="Slow duty for motor-balance check (default 0.70).")
    p.add_argument("--seat", type=float, default=0.8, help="Seconds to seat servo at refresh and target before driving.")
    p.add_argument("--settle", type=float, default=0.45, help="Seconds after launch before averaging yaw/speed.")
    p.add_argument("--window", type=float, default=0.90, help="Seconds to average yaw and speed per hop.")
    p.add_argument("--step-deg", type=float, default=15.0, help="Dynamic step size in degrees (default 15).")
    p.add_argument("--step-pre", type=float, default=0.55, help="Straight lead-in seconds before dynamic step.")
    p.add_argument("--step-post", type=float, default=0.85, help="Post-step logging seconds.")
    p.add_argument("--margin", type=float, default=0.95, help="Fraction of shared max curvature for L/R limits (default 0.95).")
    p.add_argument("--skip-speed-check", action="store_true", help="Skip Phase 2 speed-check motor diagnostic.")
    p.add_argument("--skip-steps", action="store_true", help="Skip Phase 3 dynamic step response.")
    p.add_argument("--dry-run", action="store_true", help="Sweep servo + read IMU with motors OFF.")
    return p.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    if args.analyze:
        path = Path(args.analyze).expanduser()
        data = json.loads(path.read_text())
        summary = analyze_sysid(data, symmetric_margin=args.margin)
        print(format_report(summary))
        return 0
    return run_hardware_sysid(args)


if __name__ == "__main__":
    raise SystemExit(main())
