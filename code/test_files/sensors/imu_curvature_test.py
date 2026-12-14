#!/usr/bin/env python3
"""imu_curvature_test.py -- live current curvature detector from MG24 IMU + Hall speed.

Computes instantaneous turning curvature while you drive the RC car:
  - curvature (deg/m) = yaw_rate (deg/s) / speed (m/s)
  - curvature (1/m)   = yaw_rate (rad/s) / speed (m/s)   [same unit as Series 5 planner]
  - radius    (m)     = 1 / |curvature (1/m)|

Sign convention (matches runtime with STEERING_YAW_PID_YAW_SIGN = -1.0):
  + = RIGHT turn,  - = LEFT turn.

Modes:
  1. Default (Xbox manual driving): drives steering + motors with the exact same Xbox
     controls as `car` (left stick steer, RT gas, LT brake, LB/RB shift P/R/N/D,
     button 8 (Home) or Ctrl-C hard-stop quit) while printing live curvature at 20 Hz.
     Falls back to sensor-only if no Xbox controller is paired (or with --no-drive).
  2. --follow-car: leaves `car` running and tails the newest ~/logs/log_*.csv in a
     second terminal (no UART/GPIO conflict!).
  3. --speed <m/s>: bench-test IMU curvature without Hall sensor or driving.

Usage (from ~ on the Raspberry Pi 5):
  # Drive manually right inside this test (stop car service first):
  sudo systemctl stop sidewalkpilot-rpi-car.service
  python3 ~/rc_car_code/code/test_files/sensors/imu_curvature_test.py

  # Or keep `car` running and watch live curvature in another SSH terminal:
  python3 ~/rc_car_code/code/test_files/sensors/imu_curvature_test.py --follow-car

  # Optional: log samples to CSV:
  python3 ~/rc_car_code/code/test_files/sensors/imu_curvature_test.py --csv curvature_log.csv
"""

from __future__ import annotations

import argparse
import csv
import glob
import json
import math
import os
import sys
import threading
import time
from pathlib import Path
from typing import Optional, Tuple

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")

CONTROLLER_DIR = Path(__file__).resolve().parents[2] / "controller" / "current"
if str(CONTROLLER_DIR) not in sys.path:
    sys.path.insert(0, str(CONTROLLER_DIR))

from rc_car_app import config as C  # noqa: E402
from rc_car_app.yaw_pid import ImuReader  # noqa: E402

try:
    import pygame
except Exception:
    pygame = None

MANUAL_THROTTLE_DEADZONE = 0.02
MPH_TO_MPS = 0.44704


def pulses_to_mps(pulses: int, dt: float) -> float:
    """Convert Hall-sensor both-edge pulse count over `dt` seconds to speed in m/s."""
    if dt <= 0.0 or pulses <= 0:
        return 0.0
    revolutions_per_sec = (pulses / dt) / float(C.PULSES_PER_REVOLUTION)
    return revolutions_per_sec * (float(C.WHEEL_CIRCUMFERENCE_CM) / 100.0)


def compute_curvature(
    yaw_dps: float,
    speed_mps: float,
    min_speed_mps: float = 0.05,
) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    """Return (curv_deg_per_m, curv_inv_m, radius_m), or (None, None, None) below min_speed."""
    if not (math.isfinite(yaw_dps) and math.isfinite(speed_mps)):
        return None, None, None
    if speed_mps < min_speed_mps:
        return None, None, None
    curv_deg_per_m = yaw_dps / speed_mps
    curv_inv_m = math.radians(yaw_dps) / speed_mps
    radius_m = (1.0 / abs(curv_inv_m)) if abs(curv_inv_m) > 1e-4 else float("inf")
    return curv_deg_per_m, curv_inv_m, radius_m


def turn_direction(
    curv_deg_per_m: Optional[float],
    straight_thresh_deg_per_m: float = 2.0,
) -> str:
    """Classify current curvature using runtime sign convention (+ = RIGHT, - = LEFT)."""
    if curv_deg_per_m is None:
        return "STOP"
    if abs(curv_deg_per_m) < straight_thresh_deg_per_m:
        return "STRAIGHT"
    return "RIGHT" if curv_deg_per_m > 0.0 else "LEFT"


def normalize_trigger_axis(raw_value: float) -> float:
    raw = float(raw_value)
    if not math.isfinite(raw) or raw < -0.95:
        return 0.0
    if raw <= 1.0:
        return max(0.0, min(1.0, (raw + 1.0) / 2.0))
    return max(0.0, min(1.0, raw))


def manual_throttle_pwm(raw_value: float) -> float:
    reference = normalize_trigger_axis(raw_value)
    if reference <= MANUAL_THROTTLE_DEADZONE:
        return 0.0
    return C.reference_throttle_to_absolute(reference)


def apply_steering_deadzone(raw_value: float) -> float:
    numeric = float(raw_value)
    if not math.isfinite(numeric):
        return 0.0
    clamped = max(-1.0, min(1.0, numeric))
    deadzone = max(0.0, min(0.95, float(C.STEERING_DEADZONE)))
    magnitude = abs(clamped)
    if magnitude <= deadzone:
        return 0.0
    scaled = (magnitude - deadzone) / (1.0 - deadzone)
    return scaled if clamped > 0.0 else -scaled


def joystick_steer_to_servo_degrees(normalized_value: float) -> float:
    numeric = float(normalized_value)
    if not math.isfinite(numeric):
        numeric = 0.0
    clamped = max(-1.0, min(1.0, numeric))
    deg = ((clamped + 1.0) / 2.0) * float(C.STEERING_SERVO_ACTUATION_RANGE_DEG)
    center = float(C.STEERING_SERVO_ACTUATION_RANGE_DEG) / 2.0
    if abs(deg - center) < float(C.STEERING_CENTER_SNAP_DEG):
        return center
    return deg


def move_toward(current: float, target: float, rate: float, dt: float) -> float:
    step = max(0.0, rate) * max(0.0, dt)
    if current < target:
        return min(current + step, target)
    if current > target:
        return max(current - step, target)
    return target


def parse_car_log_row(row: list[str]) -> Optional[Tuple[str, float, float, float]]:
    """Extract (gear, servo_deg, yaw_dps, speed_mps) from a runtime CSV row."""
    if not row:
        return None
    payload_text = row[-1].strip()
    if payload_text.startswith("{"):
        try:
            payload = json.loads(payload_text)
            gear = str(payload.get("gear", "?"))[:1]
            servo_deg = float(payload.get("servo_deg", 90.0))
            yaw_dps = float(payload.get("yaw_rate_dps", 0.0))
            speed_mps = float(payload.get("speed_mph", 0.0)) * MPH_TO_MPS
            return gear, servo_deg, yaw_dps, speed_mps
        except Exception:
            return None
    return None


class PulseSpeedTracker:
    """Thread-safe Hall-sensor speed tracker matching runtime.py's pulse contract."""

    def __init__(self, alpha: float = 0.2):
        self.alpha = float(alpha)
        self._lock = threading.Lock()
        self._pulses = 0
        self._prev_pulses = 0
        self._prev_time = time.monotonic()
        self._smoothed_mps = 0.0

    def pulse_callback(self) -> None:
        with self._lock:
            self._pulses += 1

    def read_mps(self) -> float:
        now = time.monotonic()
        with self._lock:
            total = self._pulses
        dt = now - self._prev_time
        delta = total - self._prev_pulses
        self._prev_pulses = total
        self._prev_time = now
        raw_mps = pulses_to_mps(delta, dt)
        self._smoothed_mps = (self.alpha * raw_mps) + ((1.0 - self.alpha) * self._smoothed_mps)
        if delta == 0 and self._smoothed_mps < 0.01:
            self._smoothed_mps = 0.0
        return self._smoothed_mps


class HallOnlyReader:
    """Standalone GPIO Hall-sensor reader for --no-drive mode."""

    def __init__(self, pin: int, tracker: PulseSpeedTracker):
        self.pin = pin
        self.tracker = tracker
        self._device = None

    def start(self) -> bool:
        try:
            from gpiozero import Device, DigitalInputDevice
            try:
                from gpiozero.pins.lgpio import LGPIOFactory
                Device.pin_factory = LGPIOFactory()
            except Exception:
                pass
            self._device = DigitalInputDevice(self.pin, pull_up=True)
            self._device.when_activated = self.tracker.pulse_callback
            self._device.when_deactivated = self.tracker.pulse_callback
            return True
        except Exception as exc:
            print(f"Hall sensor unavailable on GPIO {self.pin}: {exc}")
            self._device = None
            return False

    def close(self) -> None:
        if self._device is not None:
            try:
                self._device.close()
            except Exception:
                pass
            self._device = None


def write_hard_stop(hardware) -> None:
    """Command AT8236 hard brake on all motor pins."""
    for attr in ("motor_left_fwd", "motor_left_bwd", "motor_right_fwd", "motor_right_bwd"):
        try:
            getattr(hardware, attr).value = 1.0
        except Exception:
            pass


def apply_manual_drive(
    hardware,
    gear: str,
    servo_deg: float,
    throttle_pwm: float,
    brake_force: float,
    current_motor_pwm: float,
    dt: float,
) -> float:
    """Apply manual steering + motor PWM/brake matching runtime.py exactly."""
    try:
        hardware.steering_servo.value = max(0.0, min(float(C.STEERING_SERVO_ACTUATION_RANGE_DEG), servo_deg))
    except Exception:
        pass

    brake_active = brake_force > 0.1
    if gear in ("P", "N"):
        desired_pwm = 0.0
        brake_active = True if gear == "P" else brake_active
        effective_brake_force = 1.0 if gear == "P" else brake_force
    elif gear == "R":
        desired_pwm = 0.0 if brake_active else -throttle_pwm
        effective_brake_force = brake_force
    else:  # "D"
        desired_pwm = 0.0 if brake_active else throttle_pwm
        effective_brake_force = brake_force

    full_hard_brake = brake_active and effective_brake_force >= 0.95
    if full_hard_brake:
        next_pwm = 0.0
    else:
        if brake_active:
            rate = C.COASTING_RATE + ((C.BRAKE_RATE - C.COASTING_RATE) * effective_brake_force)
        elif abs(desired_pwm) > abs(current_motor_pwm):
            rate = C.ACCEL_RATE
        else:
            rate = C.COASTING_RATE
        next_pwm = move_toward(current_motor_pwm, desired_pwm, rate, dt)

    pwm_val = max(0.0, min(1.0, abs(next_pwm)))
    left_pwm = max(0.0, min(1.0, pwm_val * C.LEFT_MOTOR_PWM_SCALE))
    right_pwm = max(0.0, min(1.0, pwm_val * C.RIGHT_MOTOR_PWM_SCALE))

    hardware.motor_left_fwd.value = 0
    hardware.motor_left_bwd.value = 0
    hardware.motor_right_fwd.value = 0
    hardware.motor_right_bwd.value = 0

    if full_hard_brake:
        write_hard_stop(hardware)
    elif next_pwm > 0.001:
        hardware.motor_right_fwd.value = right_pwm
        hardware.motor_left_bwd.value = left_pwm
    elif next_pwm < -0.001:
        hardware.motor_right_bwd.value = right_pwm
        hardware.motor_left_fwd.value = left_pwm
    return next_pwm


def format_status_line(
    gear: str,
    servo_deg: Optional[float],
    yaw_dps: float,
    speed_mps: float,
    curv_deg: Optional[float],
    curv_inv: Optional[float],
    radius_m: Optional[float],
    direction: str,
    auto_zero_tag: str = "",
) -> str:
    srv_str = f"{servo_deg:5.1f}" if servo_deg is not None else "   --"
    if curv_deg is None:
        return (
            f"\r[{gear}] srv={srv_str} | yaw={yaw_dps:+6.1f} dps | spd={speed_mps:4.2f} m/s | "
            f"k=    -- deg/m (    -- 1/m) | R=   inf m | STOP{auto_zero_tag}     "
        )
    r_str = f"{radius_m:6.2f}" if radius_m is not None and math.isfinite(radius_m) and radius_m < 999.99 else "   inf"
    return (
        f"\r[{gear}] srv={srv_str} | yaw={yaw_dps:+6.1f} dps | spd={speed_mps:4.2f} m/s | "
        f"k={curv_deg:+6.1f} deg/m ({curv_inv:+6.3f} 1/m) | R={r_str} m | {direction:<8} "
    )


def run_follow_car(args) -> int:
    """Tail the newest ~/logs/log_*.csv written by the running `car` process."""
    log_dir = os.path.expanduser(args.log_dir)
    pattern = os.path.join(log_dir, "log_*.csv")

    def latest_log() -> Optional[str]:
        files = glob.glob(pattern)
        return max(files, key=os.path.getmtime) if files else None

    print(f"Following live `car` CSV telemetry in {log_dir} (no UART/GPIO conflict). Ctrl-C to stop.")
    csv_out = None
    csv_writer = None
    if args.csv:
        csv_out = open(args.csv, "w", newline="")
        csv_writer = csv.writer(csv_out)
        csv_writer.writerow(["time_s", "gear", "servo_deg", "yaw_dps", "speed_mps", "curv_deg_per_m", "curv_inv_m", "radius_m", "direction"])

    current_path = None
    fh = None
    start_t = time.monotonic()
    moving_curvs = []

    try:
        while True:
            newest = latest_log()
            if newest != current_path and newest is not None:
                if fh is not None:
                    fh.close()
                current_path = newest
                fh = open(current_path, "r", newline="")
                fh.seek(0, os.SEEK_END)
                print(f"\nTailing {current_path}\n")

            if fh is None:
                print("\rWaiting for ~/logs/log_*.csv from `car`...                              ", end="", flush=True)
                time.sleep(0.25)
                continue

            line = fh.readline()
            if not line:
                time.sleep(0.05)
                continue
            try:
                row = next(csv.reader([line]))
            except Exception:
                continue
            parsed = parse_car_log_row(row)
            if parsed is None:
                continue
            gear, servo_deg, yaw_dps, speed_mps = parsed
            curv_deg, curv_inv, radius_m = compute_curvature(yaw_dps, speed_mps, args.min_speed)
            direction = turn_direction(curv_deg, args.straight_thresh)
            if curv_deg is not None:
                moving_curvs.append(curv_deg)
            print(
                format_status_line(gear, servo_deg, yaw_dps, speed_mps, curv_deg, curv_inv, radius_m, direction),
                end="",
                flush=True,
            )
            if csv_writer is not None:
                csv_writer.writerow([
                    f"{time.monotonic() - start_t:.3f}",
                    gear,
                    f"{servo_deg:.2f}",
                    f"{yaw_dps:.3f}",
                    f"{speed_mps:.4f}",
                    "" if curv_deg is None else f"{curv_deg:.4f}",
                    "" if curv_inv is None else f"{curv_inv:.5f}",
                    "" if radius_m is None else (f"{radius_m:.3f}" if math.isfinite(radius_m) else "inf"),
                    direction,
                ])
    except KeyboardInterrupt:
        pass
    finally:
        if fh is not None:
            fh.close()
        if csv_out is not None:
            csv_out.close()

    print("\n")
    if moving_curvs:
        mean_k = sum(moving_curvs) / len(moving_curvs)
        print(
            f"Summary ({len(moving_curvs)} moving samples): "
            f"mean={mean_k:+.2f} deg/m ({math.radians(mean_k):+.4f} 1/m), "
            f"min={min(moving_curvs):+.2f}, max={max(moving_curvs):+.2f} deg/m"
        )
    else:
        print("No moving samples recorded above --min-speed.")
    if args.csv:
        print(f"Saved CSV -> {os.path.abspath(args.csv)}")
    return 0


def parse_args():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--follow-car", action="store_true", help="tail live ~/logs/log_*.csv while `car` is already running")
    ap.add_argument("--log-dir", default=C.LOG_DIR, help="directory containing `car` log_*.csv files for --follow-car")
    ap.add_argument("--no-drive", action="store_true", help="sensor-only mode (do not control servo or motors)")
    ap.add_argument("--port", default=C.STEERING_YAW_PID_PORT, help="IMU serial port (default: /dev/ttyAMA3)")
    ap.add_argument("--baud", type=int, default=C.STEERING_YAW_PID_BAUD, help="IMU baud rate (default: 115200)")
    ap.add_argument("--axis", type=int, default=C.STEERING_YAW_PID_AXIS, help="gyro yaw axis 0=X 1=Y 2=Z (default: 2)")
    ap.add_argument("--sign", type=float, default=C.STEERING_YAW_PID_YAW_SIGN, help="yaw sign multiplier (default: -1.0 -> +RIGHT/-LEFT)")
    ap.add_argument("--median", type=int, default=5, help="IMU median window (default: 5)")
    ap.add_argument("--ema", type=float, default=0.3, help="IMU EMA alpha (default: 0.3)")
    ap.add_argument("--hz", type=float, default=20.0, help="display/CSV update rate in Hz (default: 20)")
    ap.add_argument("--min-speed", type=float, default=C.STEERING_YAW_PID_MIN_SPEED_MPS, help="min speed m/s to compute curvature (default: 0.05)")
    ap.add_argument("--speed", type=float, default=None, help="override speed in m/s (bench mode; disables driving and Hall sensor)")
    ap.add_argument("--straight-thresh", type=float, default=2.0, help="|curv| below this deg/m prints STRAIGHT (default: 2.0)")
    ap.add_argument("--zero-sec", type=float, default=1.0, help="initial stationary gyro zeroing duration in s (default: 1.0)")
    ap.add_argument("--no-autozero", action="store_true", help="disable continuous stationary gyro bias zeroing")
    ap.add_argument("--csv", default=None, help="optional path to save timestamped curvature CSV")
    return ap.parse_args()


def main() -> int:
    args = parse_args()

    if args.follow_car:
        return run_follow_car(args)

    drive_enabled = (not args.no_drive) and (args.speed is None)
    joystick = None
    if drive_enabled:
        if pygame is None:
            print("pygame unavailable -> falling back to sensor-only mode (--no-drive).")
            drive_enabled = False
        else:
            pygame.init()
            pygame.joystick.init()
            if pygame.joystick.get_count() == 0:
                print("No Xbox controller detected -> running sensor-only mode (pair controller to drive).")
                drive_enabled = False
            else:
                joystick = pygame.joystick.Joystick(0)
                joystick.init()
                print(f"Xbox driving ENABLED: {joystick.get_name()}")
                print(
                    f"  Left stick (axis {C.STEERING_AXIS}): steer | "
                    f"RT (axis {C.THROTTLE_AXIS}): gas | LT (axis {C.BRAKE_AXIS}): brake | "
                    f"LB/RB (btn {C.SHIFT_DOWN_BUTTON}/{C.SHIFT_UP_BUTTON}): P/R/N/D | "
                    f"btn {C.QUIT_BUTTON} or Ctrl-C: quit"
                )

    imu = ImuReader(
        port=args.port,
        baud=args.baud,
        axis=args.axis,
        sign=args.sign,
        median=args.median,
        ema=args.ema,
    )
    if not imu.start():
        if pygame is not None:
            pygame.quit()
        return 1

    speed_tracker = PulseSpeedTracker(alpha=C.SPEED_SMOOTHING_ALPHA)
    hardware = None
    hall_only = None

    if drive_enabled:
        from rc_car_app.hardware import Hardware
        hardware = Hardware(speed_tracker.pulse_callback)
    elif args.speed is None:
        hall_only = HallOnlyReader(C.HALL_SENSOR_GPIO_PIN, speed_tracker)
        if not hall_only.start():
            print("Tip: pass --speed 1.0 for bench mode, or --follow-car while `car` is running.")
            imu.stop()
            return 1

    print(
        f"Waiting for MG24 IMU on {args.port} @ {args.baud} "
        f"(axis={args.axis}, sign={args.sign:+.1f})..."
    )
    deadline = time.monotonic() + 5.0
    while not imu.is_fresh() and time.monotonic() < deadline:
        time.sleep(0.05)
    if not imu.is_fresh():
        print("No IMU data received within 5s. Stop sidewalkpilot-rpi-car.service or use --follow-car.")
        if hardware is not None:
            hardware.cleanup()
        if hall_only is not None:
            hall_only.close()
        imu.stop()
        if pygame is not None:
            pygame.quit()
        return 1

    if args.zero_sec > 0.0 and not args.no_autozero:
        print(f"Hold car still for {args.zero_sec:.1f}s to zero residual gyro bias...")
        t_zero_end = time.monotonic() + args.zero_sec
        while time.monotonic() < t_zero_end:
            imu.note_stationary()
            time.sleep(0.02)

    csv_file = None
    csv_writer = None
    if args.csv:
        csv_file = open(args.csv, "w", newline="")
        csv_writer = csv.writer(csv_file)
        csv_writer.writerow([
            "time_s",
            "gear",
            "servo_deg",
            "yaw_dps",
            "speed_mps",
            "curv_deg_per_m",
            "curv_inv_m",
            "radius_m",
            "direction",
        ])

    gears = list(C.GEARS)
    gear_idx = 0  # start in P
    servo_deg = float(C.STEERING_SERVO_ACTUATION_RANGE_DEG) / 2.0
    throttle_pwm = 0.0
    brake_force = 0.0
    current_motor_pwm = 0.0

    loop_hz = float(C.CONTROL_LOOP_HZ) if drive_enabled else max(1.0, float(args.hz))
    loop_period = 1.0 / loop_hz
    display_period = 1.0 / max(1.0, float(args.hz))
    start_t = time.monotonic()
    prev_t = start_t
    last_display_t = 0.0
    moving_curvs = []
    quit_requested = False

    print("Live IMU curvature (+ = RIGHT, - = LEFT). Starts in [P] — shift up to [D] to drive. Ctrl-C to stop.\n")

    try:
        while not quit_requested:
            now = time.monotonic()
            dt = max(1e-4, now - prev_t)
            prev_t = now
            elapsed = now - start_t

            if drive_enabled and pygame is not None:
                for event in pygame.event.get():
                    if event.type == pygame.JOYAXISMOTION:
                        if event.axis == C.STEERING_AXIS:
                            servo_deg = joystick_steer_to_servo_degrees(apply_steering_deadzone(event.value))
                        elif event.axis == C.THROTTLE_AXIS:
                            throttle_pwm = manual_throttle_pwm(event.value)
                        elif event.axis == C.BRAKE_AXIS:
                            brake_force = normalize_trigger_axis(event.value)
                    elif event.type == pygame.JOYBUTTONDOWN:
                        if event.button == C.SHIFT_UP_BUTTON:
                            gear_idx = min(len(gears) - 1, gear_idx + 1)
                        elif event.button == C.SHIFT_DOWN_BUTTON:
                            gear_idx = max(0, gear_idx - 1)
                        elif event.button == C.QUIT_BUTTON:
                            quit_requested = True

                if quit_requested:
                    write_hard_stop(hardware)
                    break

                current_motor_pwm = apply_manual_drive(
                    hardware,
                    gears[gear_idx],
                    servo_deg,
                    throttle_pwm,
                    brake_force,
                    current_motor_pwm,
                    dt,
                )

            speed_mps = float(args.speed) if args.speed is not None else speed_tracker.read_mps()
            if not args.no_autozero and args.speed is None and speed_mps < args.min_speed:
                imu.note_stationary()

            if now - last_display_t >= display_period:
                last_display_t = now
                if not imu.is_fresh():
                    print("\r[STALE IMU] waiting for gyro stream...                                            ", end="", flush=True)
                else:
                    yaw_dps = imu.get_yaw()
                    curv_deg, curv_inv, radius_m = compute_curvature(yaw_dps, speed_mps, args.min_speed)
                    direction = turn_direction(curv_deg, args.straight_thresh)
                    if curv_deg is not None:
                        moving_curvs.append(curv_deg)
                    gear_label = gears[gear_idx] if drive_enabled else "-"
                    shown_servo = servo_deg if drive_enabled else None
                    auto_tag = " (auto-zero)" if (not args.no_autozero and args.speed is None) else ""
                    print(
                        format_status_line(
                            gear_label,
                            shown_servo,
                            yaw_dps,
                            speed_mps,
                            curv_deg,
                            curv_inv,
                            radius_m,
                            direction,
                            auto_tag,
                        ),
                        end="",
                        flush=True,
                    )
                    if csv_writer is not None:
                        csv_writer.writerow([
                            f"{elapsed:.3f}",
                            gear_label,
                            "" if shown_servo is None else f"{shown_servo:.2f}",
                            f"{yaw_dps:.3f}",
                            f"{speed_mps:.4f}",
                            "" if curv_deg is None else f"{curv_deg:.4f}",
                            "" if curv_inv is None else f"{curv_inv:.5f}",
                            "" if radius_m is None else (f"{radius_m:.3f}" if math.isfinite(radius_m) else "inf"),
                            direction,
                        ])

            sleep_s = loop_period - (time.monotonic() - now)
            if sleep_s > 0.0:
                time.sleep(sleep_s)
    except KeyboardInterrupt:
        pass
    finally:
        if hardware is not None:
            write_hard_stop(hardware)
            time.sleep(0.05)
            hardware.cleanup()
        if hall_only is not None:
            hall_only.close()
        if csv_file is not None:
            csv_file.close()
        imu.stop()
        if pygame is not None and drive_enabled:
            pygame.quit()

    print("\n")
    if moving_curvs:
        mean_k = sum(moving_curvs) / len(moving_curvs)
        print(
            f"Summary ({len(moving_curvs)} moving samples): "
            f"mean={mean_k:+.2f} deg/m ({math.radians(mean_k):+.4f} 1/m), "
            f"min={min(moving_curvs):+.2f}, max={max(moving_curvs):+.2f} deg/m"
        )
    else:
        print("No moving samples recorded above --min-speed.")
    if args.csv:
        print(f"Saved CSV -> {os.path.abspath(args.csv)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
