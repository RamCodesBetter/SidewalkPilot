#!/usr/bin/env python3
"""Regression checks for clean IMU PIDF steering and the V1H3 TUNE layout."""

import importlib.util
import sys
import types
import unittest
from pathlib import Path


CONTROLLER_DIR = Path(__file__).resolve().parents[2] / "controller" / "current"
if str(CONTROLLER_DIR) not in sys.path:
    sys.path.insert(0, str(CONTROLLER_DIR))

try:
    import gpiozero  # noqa: F401
except ImportError:
    gpiozero = types.ModuleType("gpiozero")
    for class_name in ("PWMOutputDevice", "DigitalInputDevice", "DigitalOutputDevice", "Servo"):
        setattr(gpiozero, class_name, type(class_name, (), {}))
    sys.modules["gpiozero"] = gpiozero

for _mod_name in ("psutil", "pygame", "cv2", "serial"):
    if _mod_name not in sys.modules:
        try:
            __import__(_mod_name)
        except ImportError:
            sys.modules[_mod_name] = types.ModuleType(_mod_name)

from rc_car_app import config as C  # noqa: E402
from rc_car_app import hardware as H  # noqa: E402
from rc_car_app import runtime  # noqa: E402
from rc_car_app.yaw_pid import YawController  # noqa: E402


def load_dashboard_module():
    rgbmatrix = types.ModuleType("rgbmatrix")
    rgbmatrix.RGBMatrix = object
    rgbmatrix.RGBMatrixOptions = object
    serial = types.ModuleType("serial")
    sys.modules.setdefault("rgbmatrix", rgbmatrix)
    sys.modules.setdefault("serial", serial)

    spec = importlib.util.spec_from_file_location(
        "z2w_dashboard_pidf_test_module",
        CONTROLLER_DIR / "z2w_dashboard.py",
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


D = load_dashboard_module()


class YawPidfTuneTest(unittest.TestCase):
    def test_config_has_sysid_lcr_and_pidf_ks_defaults(self):
        self.assertEqual(C.STEERING_SERVO_LEFT_LIMIT_DEG, 46.0)
        self.assertEqual(C.STEERING_SERVO_CENTER_DEG, 108.0)
        self.assertEqual(C.STEERING_SERVO_RIGHT_LIMIT_DEG, 178.0)
        self.assertEqual(C.STEERING_YAW_PID_MODE, "straight")
        self.assertEqual(C.STEERING_YAW_PID_KP, 0.35)
        self.assertEqual(C.STEERING_YAW_PID_KI, 0.150)
        self.assertEqual(C.STEERING_YAW_PID_KD, 0.0)
        self.assertEqual(C.STEERING_YAW_PID_KF, 0.0)
        self.assertEqual(C.STEERING_YAW_PID_KS_DEG, 0.0)
        self.assertEqual(C.STEERING_YAW_PID_RELEASE_DELAY_SEC, 0.25)
        for removed in (
            "STEERING_SERVO_REFERENCE_LEFT_LIMIT_DEG",
            "STEERING_SERVO_REFERENCE_RIGHT_LIMIT_DEG",
            "STEERING_SERVO_CENTER_OFFSET",
            "STEERING_SERVO_CENTER_PRELOAD",
            "STEERING_YAW_PID_CURVATURE_COEFFS",
            "STEERING_YAW_PID_LFF_DEG",
            "STEERING_YAW_PID_RFF_DEG",
        ):
            self.assertFalse(hasattr(C, removed), f"legacy config {removed} should be removed")

    def test_three_point_lcr_map_and_inverse(self):
        self.assertAlmostEqual(H.logical_to_physical_steering_deg(0.0), 46.0, places=2)
        self.assertAlmostEqual(H.logical_to_physical_steering_deg(90.0), 108.0, places=2)
        self.assertAlmostEqual(H.logical_to_physical_steering_deg(180.0), 178.0, places=2)
        for phys in (46.0, 102.0, 108.0, 150.0, 178.0):
            logical = H.physical_to_logical_steering_deg(phys)
            self.assertAlmostEqual(H.logical_to_physical_steering_deg(logical), phys, places=2)

    def test_post_turn_release_delay_prevents_counter_whip(self):
        ctrl = YawController(
            mode="straight",
            kp=0.35,
            ki=0.150,
            kd=0.0,
            kf=0.0,
            release_delay_sec=0.25,
            straight_band_deg=5.0,
            min_speed_mps=0.05,
        )
        # During a hard left turn, PID resets and arms the 0.25s release cooldown.
        self.assertEqual(ctrl.compute(0.0, -115.0, 1.2, 0.02, allow=True), 0.0)
        # Immediately on release to 90 while yaw is still -115 deg/s: must hold 90.0 (no +20 whip!).
        for _ in range(12):  # 0.24s < 0.25s
            out = ctrl.compute(90.0, -115.0, 1.2, 0.02, allow=True)
            self.assertAlmostEqual(out, 90.0)
            self.assertFalse(ctrl.engaged)
        # After cooldown expires (at 0.26s), PID engages smoothly.
        ctrl.compute(90.0, -10.0, 1.2, 0.02, allow=True)  # finishes 0.26s
        out_live = ctrl.compute(90.0, -10.0, 1.2, 0.02, allow=True)
        self.assertTrue(ctrl.engaged)
        self.assertGreater(out_live, 90.0)

    def test_yaw_controller_ks_backlash_hits_measured_physical_angles(self):
        ks_phys = 6.0
        ks_left = H.physical_to_logical_steering_deg(C.STEERING_SERVO_CENTER_DEG + ks_phys) - 90.0
        ks_right = 90.0 - H.physical_to_logical_steering_deg(C.STEERING_SERVO_CENTER_DEG - ks_phys)
        ctrl = YawController(
            mode="straight",
            kp=0.35,
            ki=0.150,
            kd=0.0,
            kf=0.0,
            ks_after_left_deg=ks_left,
            ks_after_right_deg=ks_right,
            side_dwell_sec=0.12,
            straight_band_deg=5.0,
            min_speed_mps=0.05,
        )
        # Before any turn: center stays at exact C (108.0 phys).
        out0 = ctrl.compute(90.0, 0.0, 0.0, 0.02, allow=True)
        self.assertAlmostEqual(H.logical_to_physical_steering_deg(out0), 108.0, places=2)

        # Hold a left turn >= 0.12s, then release -> hits C + kS = 114.0 phys.
        for _ in range(7):
            ctrl.compute(40.0, -30.0, 1.0, 0.02, allow=True)
        out_after_l = ctrl.compute(90.0, 0.0, 0.0, 0.02, allow=True)
        self.assertAlmostEqual(H.logical_to_physical_steering_deg(out_after_l), 114.0, places=2)

        # A tiny 0.04s right spring-back flick must NOT flip the backlash side.
        for _ in range(2):
            ctrl.compute(105.0, 5.0, 1.0, 0.02, allow=True)
        out_still_l = ctrl.compute(90.0, 0.0, 0.0, 0.02, allow=True)
        self.assertAlmostEqual(H.logical_to_physical_steering_deg(out_still_l), 114.0, places=2)

        # Hold a real right turn >= 0.12s, then release -> hits C - kS = 102.0 phys.
        for _ in range(7):
            ctrl.compute(140.0, 30.0, 1.0, 0.02, allow=True)
        out_after_r = ctrl.compute(90.0, 0.0, 0.0, 0.02, allow=True)
        self.assertAlmostEqual(H.logical_to_physical_steering_deg(out_after_r), 102.0, places=2)

    def test_yaw_controller_pure_pidf_straight_and_turn_passthrough(self):
        ctrl = YawController(
            mode="straight",
            kp=1.0,
            ki=0.0,
            kd=0.0,
            kf=5.5,
            straight_band_deg=5.0,
            min_speed_mps=0.05,
        )
        # Stopped near center: pre-positions at center + kF without running PID.
        self.assertAlmostEqual(ctrl.compute(90.0, 10.0, 0.0, 0.02, allow=True), 95.5)
        self.assertTrue(ctrl.override_active)
        self.assertFalse(ctrl.engaged)

        # Moving near center with left drift (measured=-4.0 deg/s -> error=+4.0).
        out = ctrl.compute(90.0, -4.0, 1.0, 0.02, allow=True)
        self.assertAlmostEqual(out, 99.5)
        self.assertTrue(ctrl.override_active)
        self.assertTrue(ctrl.engaged)

        # Real left/right turns pass through untouched (full 0..180 preserved).
        self.assertEqual(ctrl.compute(0.0, -20.0, 1.0, 0.02, allow=True), 0.0)
        self.assertFalse(ctrl.override_active)
        self.assertEqual(ctrl.compute(180.0, 20.0, 1.0, 0.02, allow=True), 180.0)
        self.assertFalse(ctrl.override_active)

    def test_tune_page_rows_and_step_sizes(self):
        self.assertEqual(runtime.TUNE_ROWS, ("KP", "KI", "KD", "KF"))
        state = C.create_state()
        self.assertEqual((state["yaw_kp"], state["yaw_ki"], state["yaw_kd"], state["yaw_kf"]), (0.35, 0.150, 0.0, 0.0))

        state["tune_selected_row"] = 0
        runtime.adjust_tuning_value(state, None, 1)
        self.assertAlmostEqual(state["yaw_kp"], 0.40)

        state["tune_selected_row"] = 1
        runtime.adjust_tuning_value(state, None, 1)
        self.assertAlmostEqual(state["yaw_ki"], 0.155)

        state["tune_selected_row"] = 2
        runtime.adjust_tuning_value(state, None, 1)
        self.assertAlmostEqual(state["yaw_kd"], 0.005)

        state["tune_selected_row"] = 3
        runtime.adjust_tuning_value(state, None, -1)
        self.assertAlmostEqual(state["yaw_kf"], -0.5)
        runtime.adjust_tuning_value(state, None, 1)
        runtime.adjust_tuning_value(state, None, 1)
        self.assertAlmostEqual(state["yaw_kf"], 0.5)

    def test_dashboard_tuning_page_exact_pidf_cells(self):
        recorded = []
        renderer = D.DashboardRenderer.__new__(D.DashboardRenderer)
        renderer._draw_text_row = lambda row, cells, color, y_offset=0: recorded.append((row, list(cells), color))

        renderer._draw_tuning_page({
            "yaw_kp": 2.15,
            "yaw_ki": 0.205,
            "yaw_kd": 0.055,
            "yaw_kf": -12.5,
            "tune_selected_row": 3,
        })

        self.assertEqual(
            [cells for _, cells, _ in recorded],
            [
                ["k", "P", ":", " ", "0", "2.", "1", "5"],
                ["k", "I", ":", " ", "0.", "2", "0", "5"],
                ["k", "D", ":", " ", "0.", "0", "5", "5"],
                ["k", "F", ":", " ", "-", "1", "2.", "5"],
            ],
        )
        self.assertEqual(recorded[3][2], D.TEXT_WHITE)

        recorded.clear()
        renderer._draw_tuning_page({
            "yaw_kp": 0.0,
            "yaw_ki": 0.0,
            "yaw_kd": 0.0,
            "yaw_kf": 0.0,
            "tune_selected_row": 0,
        })
        self.assertEqual(
            [cells for _, cells, _ in recorded],
            [
                ["k", "P", ":", " ", "0", "0.", "0", "0"],
                ["k", "I", ":", " ", "0.", "0", "0", "0"],
                ["k", "D", ":", " ", "0.", "0", "0", "0"],
                ["k", "F", ":", " ", "+", "0", "0.", "0"],
            ],
        )
        self.assertEqual(recorded[0][2], D.TEXT_WHITE)


if __name__ == "__main__":
    unittest.main()
