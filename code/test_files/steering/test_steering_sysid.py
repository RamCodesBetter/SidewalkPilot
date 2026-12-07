#!/usr/bin/env python3
"""Unit tests for steering_sysid.py offline SysId analysis and report generation."""

import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

STEERING_DIR = Path(__file__).resolve().parent
if str(STEERING_DIR) not in sys.path:
    sys.path.insert(0, str(STEERING_DIR))

import steering_sysid as S  # noqa: E402


def synthetic_plant_run(
    center_c=104.0,
    backlash_ks=4.0,
    slope_left=0.50,
    slope_right=0.80,
    saturate_right_at=160.0,
    motor_curv_shift=0.0,
):
    """Generate a realistic synthetic SysId run with known center, backlash, asymmetry, and step lag."""
    quasi = []
    # Center hops from both approaches (C_L = C + kS, C_R = C - kS).
    for a in S.DEFAULT_CENTER_ANGLES:
        c_l = center_c + backlash_ks
        slope = slope_left if a < c_l else slope_right
        quasi.append({
            "id": f"q_{a:.0f}_from_L",
            "servo_deg": a,
            "refresh_deg": 0.0,
            "approach": "from_L",
            "speed_mps": 1.2,
            "curvature_deg_per_m": slope * (a - c_l),
        })
        c_r = center_c - backlash_ks
        slope = slope_left if a < c_r else slope_right
        quasi.append({
            "id": f"q_{a:.0f}_from_R",
            "servo_deg": a,
            "refresh_deg": 180.0,
            "approach": "from_R",
            "speed_mps": 1.2,
            "curvature_deg_per_m": slope * (a - c_r),
        })

    for a in S.DEFAULT_LEFT_SWEEP:
        quasi.append({
            "id": f"q_{a:.0f}_left",
            "servo_deg": a,
            "refresh_deg": 90.0,
            "approach": "from_C",
            "speed_mps": 1.1,
            "curvature_deg_per_m": slope_left * (a - center_c),
        })
    for a in S.DEFAULT_RIGHT_SWEEP:
        eff_a = min(a, saturate_right_at)
        quasi.append({
            "id": f"q_{a:.0f}_right",
            "servo_deg": a,
            "refresh_deg": 90.0,
            "approach": "from_C",
            "speed_mps": 1.1,
            "curvature_deg_per_m": slope_right * (eff_a - center_c),
        })

    # Speed check (slow vs fast)
    speed_check = [
        {"tag": "slow", "servo_deg": center_c, "throttle": 0.7, "speed_mps": 0.65, "curvature_deg_per_m": 0.5},
        {"tag": "fast", "servo_deg": center_c, "throttle": 1.0, "speed_mps": 1.40, "curvature_deg_per_m": 0.5 + motor_curv_shift},
    ]

    # Dynamic step trace: first-order lag tau = 0.14 s, dead_time = 0.04 s, gain = 0.65 (deg/s)/deg @ 1 m/s
    tau = 0.14
    dead_time = 0.04
    gain_ref = 0.65
    speed = 1.25
    step_time = 0.55
    steps = []
    for step_deg in (-15.0, +15.0):
        trace = []
        delta_yaw = step_deg * gain_ref * speed
        for i in range(70):  # 1.40 s at 50 Hz
            t = i * 0.02
            if t < step_time + dead_time:
                yaw = 0.0
            else:
                yaw = delta_yaw * (1.0 - math.exp(-(t - step_time - dead_time) / tau))
            trace.append({
                "t": round(t, 4),
                "servo_deg": center_c + (step_deg if t >= step_time else 0.0),
                "yaw_dps": yaw,
                "speed_mps": speed,
            })
        steps.append({
            "base_deg": center_c,
            "step_deg": step_deg,
            "step_time_s": step_time,
            "throttle": 1.0,
            "trace": trace,
        })

    return {
        "quasistatic": quasi,
        "speed_check": speed_check,
        "dynamic_steps": steps,
    }


class SteeringSysIdTest(unittest.TestCase):
    def test_recovers_center_backlash_and_equal_curvature_lr_limits(self):
        data = synthetic_plant_run(
            center_c=104.0,
            backlash_ks=4.0,
            slope_left=0.50,
            slope_right=0.80,
            saturate_right_at=160.0,
        )
        summary = S.analyze_sysid(data, symmetric_margin=1.0)

        self.assertAlmostEqual(summary["center_c_deg"], 104.0, delta=0.8)
        self.assertAlmostEqual(summary["backlash_ks_deg"], 4.0, delta=0.6)
        self.assertTrue(summary["right_saturated"])
        self.assertFalse(summary["left_saturated"])

        # Right saturates at 160 -> max right curv = 0.80 * (160 - 104) = 44.8 deg/m.
        # Left reaches 0 -> max left curv = 0.50 * (104 - 0) = 52.0 deg/m.
        # Shared symmetric max ~ 44.8 deg/m -> L ~ 14.4 deg, R ~ 160.0 deg.
        self.assertAlmostEqual(summary["shared_max_curv_deg_per_m"], 44.8, delta=1.5)
        self.assertAlmostEqual(summary["left_limit_l_deg"], 14.4, delta=2.5)
        self.assertAlmostEqual(summary["right_limit_r_deg"], 160.0, delta=1.5)

        # Dynamic step recovery + dashboard-step-aligned PIDF recommendations
        self.assertEqual(summary["pid_source"], "dynamic_step")
        self.assertAlmostEqual(summary["plant_gain_ref"], 0.65, delta=0.05)
        self.assertAlmostEqual(summary["plant_tau_s"], 0.14, delta=0.04)

        pidf = summary["recommended_pidf"]
        self.assertAlmostEqual(pidf["kF"], 14.0, delta=1.0)
        self.assertGreater(pidf["kP"], 0.0)
        self.assertGreater(pidf["kI"], 0.0)
        self.assertLessEqual(pidf["kI"], pidf["kP"] / 3.0)
        self.assertGreaterEqual(pidf["kD"], 0.0)
        # Verify recommendations align with V1H3 D-pad step increments.
        for key, step in (("kP", 0.05), ("kI", 0.005), ("kD", 0.005), ("kF", 0.5)):
            self.assertAlmostEqual(pidf[key] / step, round(pidf[key] / step), places=4)

    def test_motor_imbalance_diagnostic(self):
        clean = S.analyze_sysid(synthetic_plant_run(motor_curv_shift=0.5))
        self.assertFalse(clean["motor_diag"]["motor_imbalance_suspected"])

        skewed = S.analyze_sysid(synthetic_plant_run(motor_curv_shift=-9.0))
        self.assertTrue(skewed["motor_diag"]["motor_imbalance_suspected"])

    def test_offline_cli_analyze_and_report(self):
        data = synthetic_plant_run()
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "run.json"
            p.write_text(json.dumps(data))
            rc = S.main(["--analyze", str(p)])
            self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
