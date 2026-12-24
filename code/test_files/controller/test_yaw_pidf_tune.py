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
        self.assertEqual(C.STEERING_SERVO_LEFT_LIMIT_DEG, 28.0)
        self.assertEqual(C.STEERING_SERVO_CENTER_DEG, 108.0)
        self.assertEqual(C.STEERING_SERVO_RIGHT_LIMIT_DEG, 176.0)
        self.assertEqual(C.STEERING_YAW_PID_MODE, "straight")
        self.assertEqual(C.STEERING_YAW_PID_KP, 0.55)
        self.assertEqual(C.STEERING_YAW_PID_KI, 0.250)
        self.assertEqual(C.STEERING_YAW_PID_KD, 0.0)
        self.assertEqual(C.STEERING_YAW_PID_KF, 0.0)
        self.assertEqual(C.STEERING_YAW_PID_KS_DEG, 2.0)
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
        self.assertAlmostEqual(H.logical_to_physical_steering_deg(0.0), 28.0, places=2)
        self.assertAlmostEqual(H.logical_to_physical_steering_deg(90.0), 108.0, places=2)
        self.assertAlmostEqual(H.logical_to_physical_steering_deg(180.0), 176.0, places=2)
        for phys in (28.0, 106.0, 108.0, 110.0, 176.0):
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
        self.assertEqual((state["yaw_kp"], state["yaw_ki"], state["yaw_kd"], state["yaw_kf"]), (0.55, 0.250, 0.0, 0.0))

        state["tune_selected_row"] = 0
        runtime.adjust_tuning_value(state, None, 1)
        self.assertAlmostEqual(state["yaw_kp"], 0.60)

        state["tune_selected_row"] = 1
        runtime.adjust_tuning_value(state, None, 1)
        self.assertAlmostEqual(state["yaw_ki"], 0.255)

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

    def test_manba_one_controller_mapping_and_fixed_100_brightness(self):
        self.assertEqual(C.STEERING_AXIS, 0)
        self.assertEqual(C.BRAKE_AXIS, 2)
        self.assertEqual(C.DASHBOARD_PAGE_HORIZONTAL_AXIS, 3)
        self.assertEqual(C.DASHBOARD_PAGE_AXIS, 4)
        self.assertEqual(C.THROTTLE_AXIS, 5)
        self.assertEqual(C.AUTONOMY_TOGGLE_BUTTON, 0)
        self.assertEqual(C.PHOTO_BUTTON, 1)
        self.assertEqual(C.NAV_SELECT_BUTTON, 2)
        self.assertEqual(C.CRUISE_TOGGLE_BUTTONS, (3,))
        self.assertEqual(C.SHIFT_DOWN_BUTTON, 4)
        self.assertEqual(C.SHIFT_UP_BUTTON, 5)
        self.assertFalse(hasattr(C, "HAZARD_BUTTON"))
        self.assertFalse(hasattr(runtime, "toggle_turn_signal"))
        self.assertEqual(C.AUTO_PHOTO_BUTTON, 7)
        self.assertEqual(C.QUIT_BUTTON, 8)
        self.assertEqual(C.AEB_TOGGLE_BUTTON, 10)
        self.assertEqual(C.DASHBOARD_BRIGHTNESS_PERCENT_DEFAULT, 100)
        self.assertFalse(hasattr(C, "DASHBOARD_BRIGHTNESS_STEP_PERCENT"))
        self.assertFalse(hasattr(runtime, "adjust_dashboard_brightness"))
        self.assertEqual(D.LED_BRIGHTNESS_PERCENT, 100)
        self.assertFalse(hasattr(D.DashboardRenderer, "set_brightness"))

    def test_manba_paddle_combo_detector_m1_through_m4(self):
        det = runtime.ManbaPaddleComboDetector()
        # M1..M4 fast combos (<125ms) emit paddle only and suppress single A/B/X/Y
        self.assertEqual(det.feed(0, 1.000), [])
        self.assertEqual(det.feed(1, 1.076), [("paddle", "M1")])
        self.assertEqual(det.feed(0, 2.000), [])
        self.assertEqual(det.feed(3, 2.095), [("paddle", "M2")])
        self.assertEqual(det.feed(0, 3.000), [])
        self.assertEqual(det.feed(2, 3.085), [("paddle", "M3")])
        self.assertEqual(det.feed(1, 4.000), [])
        self.assertEqual(det.feed(3, 4.070), [("paddle", "M4")])
        # Normal single A press flushes after window elapses
        self.assertEqual(det.feed(0, 5.000), [])
        self.assertEqual(det.flush(5.100), [])
        self.assertEqual(det.flush(5.130), [("button", 0)])
        # Non-starter button fires immediately with zero delay
        self.assertEqual(det.feed(8, 6.000), [("button", 8)])

    def test_v2h2_icse_cause_codes_sgr_sml_no_hld(self):
        self.assertNotIn("holding", runtime._CAUSE_CODES)
        self.assertEqual(runtime._cause_code("holding"), "OTH")
        self.assertEqual(runtime._cause_code("gear"), "SGR")
        self.assertEqual(runtime._cause_code("model"), "SML")
        self.assertEqual(
            runtime._cause_code(runtime._disengagement_cause("Autonomous driving cancelled by gear shift.")),
            "SGR",
        )
        self.assertEqual(
            runtime._cause_code(runtime._disengagement_cause("Navigation cancelled by gear shift.")),
            "SGR",
        )
        self.assertEqual(
            runtime._cause_code(runtime._disengagement_cause("Autonomous driving cancelled by model change.")),
            "SML",
        )

    def test_autonomous_throttle_mode_clamps_without_looping_and_applies_to_all_series(self):
        state = C.create_state()
        self.assertEqual(state["autonomous_throttle_mode"], "LOW")
        self.assertEqual(runtime.step_autonomous_throttle_mode(state, -1), "LOW")
        self.assertEqual(runtime.step_autonomous_throttle_mode(state, +1), "ADP")
        self.assertEqual(runtime.step_autonomous_throttle_mode(state, +1), "MAX")
        self.assertEqual(runtime.step_autonomous_throttle_mode(state, +1), "MAX")
        self.assertEqual(runtime.step_autonomous_throttle_mode(state, -1), "ADP")
        self.assertEqual(runtime.step_autonomous_throttle_mode(state, -1), "LOW")

        low_pwm = C.reference_throttle_to_absolute(0.35)
        adp_pwm = C.reference_throttle_to_absolute(0.80)
        # Series 5: LOW=0.35, ADP=adaptive norm, MAX=1.00 (all capped by LiDAR)
        self.assertAlmostEqual(runtime.resolve_autonomous_throttle_pwm("LOW", True, 0.80, 1.0), low_pwm, places=4)
        self.assertAlmostEqual(runtime.resolve_autonomous_throttle_pwm("ADP", True, 0.80, 1.0), adp_pwm, places=4)
        self.assertAlmostEqual(runtime.resolve_autonomous_throttle_pwm("MAX", True, 0.80, 1.0), 1.0, places=4)
        self.assertAlmostEqual(runtime.resolve_autonomous_throttle_pwm("MAX", True, 0.80, 0.65), 0.65, places=4)
        # Series 1-4: ADP defaults to LOW (0.35)
        self.assertAlmostEqual(runtime.resolve_autonomous_throttle_pwm("LOW", False, 0.90, 1.0), low_pwm, places=4)
        self.assertAlmostEqual(runtime.resolve_autonomous_throttle_pwm("ADP", False, 0.90, 1.0), low_pwm, places=4)
        self.assertAlmostEqual(runtime.resolve_autonomous_throttle_pwm("MAX", False, 0.90, 1.0), 1.0, places=4)

    def test_series5_model_detection_and_imu_option_a_straight_band(self):
        from rc_car_app import vision as V
        for ver in ("5.D", "5.Db", "5.Ds", "5.Dt", "5.Dq"):
            self.assertIn(ver, V.STEERING_MODEL_VERSIONS)
            self.assertTrue(runtime.model_is_series_5(ver))
        self.assertFalse(runtime.model_is_series_5("3.4"))
        self.assertEqual(C.STEERING_YAW_PID_STRAIGHT_BAND_DEG, 5.0)
        self.assertEqual(C.STEERING_YAW_PID_SERIES5_STRAIGHT_BAND_DEG, 1.5)
        self.assertEqual(C.JETSON_RESULT_MAX_AGE_SEC, 0.16)
        self.assertEqual(C.JETSON_RESULT_MAX_FRAME_LAG, 5)
        self.assertEqual(C.SERIES5_JETSON_RESULT_MAX_AGE_SEC, 0.28)
        self.assertEqual(C.SERIES5_JETSON_RESULT_MAX_FRAME_LAG, 13)

    def test_jetson_stale_frame_lag_vs_unreachable_diagnostic(self):
        import contextlib
        import io

        class _FakeVision:
            camera_fps = 50.0
            def __init__(self, seq):
                self.seq = seq
            def grab_latest_frame_sample(self, after_sequence=0):
                return (self.seq, 100.0, None)

        class _FakeJetson:
            def __init__(self, sample):
                self._sample = sample
                self.jon_cpu_temp_c = 40.0
                self.jon_gpu_temp_c = 40.0
                self.infer_fps = 31.0
                self.infer_ms = 8.8
            def submit(self, *args, **kwargs):
                pass
            def get_latest_sample(self, model_version="", max_age_sec=0.0):
                return self._sample
            def get_latency_summary(self):
                return {"sample_count": 0}

        class _FakeMetrics:
            aeb_enabled = False
            auto_last_cause_code = ""
            last_confident_heading_deg = 0.0

        clear_policy = {
            "front_m": 12.0,
            "code": "",
            "stop": False,
            "reason": "",
            "throttle": 1.0,
            "lane_occupancy": "",
            "emergency_lane_occupancy": "",
            "lane_action": "disabled",
        }

        def _base_state():
            return {
                "lidar_front_dist": 12.0,
                "lidar_scan_fresh": True,
                "steer_smoothed_deg": 90.0,
                "autonomous_throttle_mode": "LOW",
                "_autodbg_next": 0.0,
                "_perf_next": 9e18,
            }

        # Case 1: lag = 6 > 5 -> stale frame lag (not unreachable)
        st_lag = _base_state()
        buf_lag = io.StringIO()
        with contextlib.redirect_stdout(buf_lag):
            pwm_lag, brake_lag = runtime.apply_autonomous_controls(
                st_lag,
                _FakeMetrics(),
                None,
                _FakeVision(seq=20),
                [],
                jetson_client=_FakeJetson({
                    "result": (92.0, 0.4),
                    "sequence": 1,
                    "source_frame_sequence": 14,
                    "capture_to_result_ms": 55.0,
                }),
                active_model_choice="3.4",
                lidar_policy=clear_policy,
            )
        self.assertEqual(pwm_lag, 0.0)
        self.assertTrue(brake_lag)
        self.assertEqual(st_lag["model_frame_lag"], 6)
        self.assertEqual(st_lag["camera_confidence"], 0.0)
        self.assertEqual(st_lag["stop_reason"], "model_low_confidence")
        self.assertIn("method=jetson_stale_frame_lag:6f", buf_lag.getvalue())

        # Case 2: lag = 3 <= 5 -> accepted cleanly at 50 Hz camera / ~31 Hz Jon
        st_ok = _base_state()
        buf_ok = io.StringIO()
        with contextlib.redirect_stdout(buf_ok):
            pwm_ok, brake_ok = runtime.apply_autonomous_controls(
                st_ok,
                _FakeMetrics(),
                None,
                _FakeVision(seq=20),
                [],
                jetson_client=_FakeJetson({
                    "result": (92.0, 0.4),
                    "sequence": 2,
                    "source_frame_sequence": 17,
                    "capture_to_result_ms": 55.0,
                }),
                active_model_choice="3.4",
                lidar_policy=clear_policy,
            )
        self.assertGreater(pwm_ok, 0.0)
        self.assertFalse(brake_ok)
        self.assertEqual(st_ok["model_frame_lag"], 3)
        self.assertEqual(st_ok["camera_confidence"], 1.0)
        self.assertEqual(st_ok["stop_reason"], "")
        self.assertIn("method=jetson:3.4", buf_ok.getvalue())

        # Case 3: sample is None -> genuine unreachable
        st_none = _base_state()
        buf_none = io.StringIO()
        with contextlib.redirect_stdout(buf_none):
            pwm_none, brake_none = runtime.apply_autonomous_controls(
                st_none,
                _FakeMetrics(),
                None,
                _FakeVision(seq=20),
                [],
                jetson_client=_FakeJetson(None),
                active_model_choice="3.4",
                lidar_policy=clear_policy,
            )
        self.assertEqual(pwm_none, 0.0)
        self.assertTrue(brake_none)
        self.assertEqual(st_none["camera_confidence"], 0.0)
        self.assertEqual(st_none["stop_reason"], "model_low_confidence")
        self.assertIn("method=jetson_unreachable", buf_none.getvalue())

    def test_series5_invalid_path_debounce_and_reason_codes(self):
        import contextlib
        import io
        import time as _time

        class _FakeVision:
            camera_fps = 50.0
            def grab_latest_frame_sample(self, after_sequence=0):
                return (20, 100.0, None)

        class _FakeJetson:
            def __init__(self):
                self.sample = None
                self.jon_cpu_temp_c = 45.0
                self.jon_gpu_temp_c = 45.0
                self.infer_fps = 18.5
                self.infer_ms = 42.0
            def submit(self, *args, **kwargs):
                pass
            def get_latest_sample(self, model_version="", max_age_sec=0.0):
                return self.sample
            def get_latency_summary(self):
                return {"sample_count": 0}

        class _FakeMetrics:
            aeb_enabled = False
            auto_last_cause_code = ""
            last_confident_heading_deg = 0.0

        clear_policy = {
            "front_m": 12.0, "code": "", "stop": False, "reason": "",
            "throttle": 1.0, "lane_occupancy": "", "emergency_lane_occupancy": "",
            "lane_action": "disabled",
        }
        state = {
            "lidar_front_dist": 12.0,
            "lidar_scan_fresh": True,
            "steer_smoothed_deg": 90.0,
            "autonomous_throttle_mode": "LOW",
            "_autodbg_next": 0.0,
            "_perf_next": 9e18,
        }
        runtime.reset_model_steering_state(state)
        jon = _FakeJetson()

        # 1) Invalid right from autonomy start -> immediate hard stop with reason code
        jon.sample = {
            "result": (90.0, 0.0), "sequence": 1, "source_frame_sequence": 18,
            "capture_to_result_ms": 70.0,
            "extra": (0.0, 0.0, 0.0, 0.0, 0.0, 29.0, 3.0, 0.0, 11.0),  # 11 = no_start_corridor
        }
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            pwm, brk = runtime.apply_autonomous_controls(
                state, _FakeMetrics(), None, _FakeVision(), [],
                jetson_client=jon, active_model_choice="5.Dq", lidar_policy=clear_policy,
            )
        self.assertEqual(pwm, 0.0)
        self.assertTrue(brk)
        self.assertEqual(state["stop_reason"], "series5_invalid_path")
        self.assertIn("method=jetson:5.Dq:invalid(no_start_corridor)", buf.getvalue())

        # 2) Valid path established -> car drives with real steering
        jon.sample = {
            "result": (104.0, 0.8), "sequence": 2, "source_frame_sequence": 18,
            "capture_to_result_ms": 70.0,
            "extra": (1.0, 0.2, 0.18, 3.2, 0.96, 29.0, 3.0, 5.5, 1.0),
        }
        pwm, brk = runtime.apply_autonomous_controls(
            state, _FakeMetrics(), None, _FakeVision(), [],
            jetson_client=jon, active_model_choice="5.Dq", lidar_policy=clear_policy,
        )
        self.assertGreater(pwm, 0.55)
        self.assertFalse(brk)
        self.assertAlmostEqual(state["steering_servo_deg"], 104.0, places=3)

        # 3) Brief invalid rain-glare blip (< 0.25s) -> holds last valid steer/throttle, NO hard brake
        state["_autodbg_next"] = 0.0
        jon.sample = {
            "result": (90.0, 0.0), "sequence": 3, "source_frame_sequence": 18,
            "capture_to_result_ms": 70.0,
            "extra": (0.0, 0.0, 0.0, 0.0, 0.0, 29.0, 3.0, 0.0, 14.0),  # 14 = low_conf
        }
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            pwm_hold, brk_hold = runtime.apply_autonomous_controls(
                state, _FakeMetrics(), None, _FakeVision(), [],
                jetson_client=jon, active_model_choice="5.Dq", lidar_policy=clear_policy,
            )
        self.assertGreater(pwm_hold, 0.55)
        self.assertFalse(brk_hold)
        self.assertAlmostEqual(state["steering_servo_deg"], 104.0, places=3)
        self.assertIn("method=jetson:5.Dq:hold(low_conf)", buf.getvalue())

        # 4) Persistent invalid (>= 0.25s) -> immediate hard brake with reason code
        state["_s5_invalid_since"] = _time.monotonic() - (C.SERIES5_INVALID_PATH_DEBOUNCE_SEC + 0.05)
        state["_autodbg_next"] = 0.0
        jon.sample = {
            "result": (90.0, 0.0), "sequence": 4, "source_frame_sequence": 18,
            "capture_to_result_ms": 70.0,
            "extra": (0.0, 0.0, 0.0, 0.0, 0.0, 29.0, 3.0, 0.0, 10.0),  # 10 = no_safe_space
        }
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            pwm_stop, brk_stop = runtime.apply_autonomous_controls(
                state, _FakeMetrics(), None, _FakeVision(), [],
                jetson_client=jon, active_model_choice="5.Dq", lidar_policy=clear_policy,
            )
        self.assertEqual(pwm_stop, 0.0)
        self.assertTrue(brk_stop)
        self.assertEqual(state["stop_reason"], "series5_invalid_path")
        self.assertIn("method=jetson:5.Dq:invalid(no_safe_space)", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
