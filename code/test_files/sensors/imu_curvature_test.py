#!/usr/bin/env python3
"""imu_curvature_test.py -- live current curvature detector from MG24 IMU + Hall speed.

Computes instantaneous turning curvature while you push or drive the car (no motors or
servo are driven by this script):
  - curvature (deg/m) = yaw_rate (deg/s) / speed (m/s)
  - curvature (1/m)   = yaw_rate (rad/s) / speed (m/s)   [same unit as Series 5 planner]
  - radius    (m)     = 1 / |curvature (1/m)|

Sign convention (matches runtime with STEERING_YAW_PID_YAW_SIGN = -1.0):
  + = RIGHT turn,  - = LEFT turn.

Usage (on the Raspberry Pi 5; stop the car service first so UART/GPIO aren't busy):
  sudo systemctl stop sidewalkpilot-rpi-car.service
  python3 code/test_files/sensors/imu_curvature_test.py
  # Bench test without Hall sensor (assume fixed speed):
  python3 code/test_files/sensors/imu_curvature_test.py --speed 1.0
  # Log samples to CSV:
  python3 code/test_files/sensors/imu_curvature_test.py --csv curvature_log.csv
"""

from __future__ import annotations

import argparse
import csv
import math
import os
import sys
import threading
import time
from pathlib import Path
from typing import Optional, Tuple

CONTROLLER_DIR = Path(__file__).resolve().parents[2] / "controller" / "current"
if str(CONTROLLER_DIR) not in sys.path:
    sys.path.insert(0, str(CONTROLLER_DIR))

from rc_car_app import config as C  # noqa: E402
from rc_car_app.yaw_pid import ImuReader  # noqa: E402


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


class HallSpeedReader:
    """Minimal GPIO Hall-sensor speed reader matching runtime.py's pulse contract."""

    def __init__(self, pin: int, alpha: float = 0.2):
        self.pin = pin
        self.alpha = float(alpha)
        self._lock = threading.Lock()
        self._pulses = 0
        self._prev_pulses = 0
        self._prev_time = time.monotonic()
        self._smoothed_mps = 0.0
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
            self._device.when_activated = self._on_pulse
            self._device.when_deactivated = self._on_pulse
            self._prev_time = time.monotonic()
            return True
        except Exception as exc:
            print(f"Hall sensor unavailable on GPIO {self.pin}: {exc}")
            self._device = None
            return False

    def _on_pulse(self) -> None:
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

    def close(self) -> None:
        if self._device is not None:
            try:
                self._device.close()
            except Exception:
                pass
            self._device = None


def parse_args():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--port", default=C.STEERING_YAW_PID_PORT, help="IMU serial port (default: /dev/ttyAMA3)")
    ap.add_argument("--baud", type=int, default=C.STEERING_YAW_PID_BAUD, help="IMU baud rate (default: 115200)")
    ap.add_argument("--axis", type=int, default=C.STEERING_YAW_PID_AXIS, help="gyro yaw axis 0=X 1=Y 2=Z (default: 2)")
    ap.add_argument("--sign", type=float, default=C.STEERING_YAW_PID_YAW_SIGN, help="yaw sign multiplier (default: -1.0 -> +RIGHT/-LEFT)")
    ap.add_argument("--median", type=int, default=5, help="IMU median window (default: 5)")
    ap.add_argument("--ema", type=float, default=0.3, help="IMU EMA alpha (default: 0.3)")
    ap.add_argument("--hz", type=float, default=20.0, help="display/sample rate in Hz (default: 20)")
    ap.add_argument("--min-speed", type=float, default=C.STEERING_YAW_PID_MIN_SPEED_MPS, help="min speed m/s to compute curvature (default: 0.05)")
    ap.add_argument("--speed", type=float, default=None, help="override speed in m/s (skips Hall sensor for bench tests)")
    ap.add_argument("--straight-thresh", type=float, default=2.0, help="|curv| below this deg/m prints STRAIGHT (default: 2.0)")
    ap.add_argument("--zero-sec", type=float, default=1.0, help="initial stationary gyro zeroing duration in s (default: 1.0)")
    ap.add_argument("--no-autozero", action="store_true", help="disable continuous stationary gyro bias zeroing")
    ap.add_argument("--csv", default=None, help="optional path to save timestamped curvature CSV")
    return ap.parse_args()


def main() -> int:
    args = parse_args()

    imu = ImuReader(
        port=args.port,
        baud=args.baud,
        axis=args.axis,
        sign=args.sign,
        median=args.median,
        ema=args.ema,
    )
    if not imu.start():
        return 1

    hall = None
    if args.speed is None:
        hall = HallSpeedReader(C.HALL_SENSOR_GPIO_PIN, alpha=C.SPEED_SMOOTHING_ALPHA)
        if not hall.start():
            print("Tip: pass --speed 1.0 to test IMU curvature math without the Hall sensor.")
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
        print("No IMU data received within 5s. Check UART wiring and stop sidewalkpilot-rpi-car.service.")
        if hall is not None:
            hall.close()
        imu.stop()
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
            "yaw_dps",
            "speed_mps",
            "curv_deg_per_m",
            "curv_inv_m",
            "radius_m",
            "direction",
        ])

    period = 1.0 / max(1.0, float(args.hz))
    start_t = time.monotonic()
    moving_curvs = []
    print("Live IMU curvature (+ = RIGHT, - = LEFT). Ctrl-C to stop.\n")

    try:
        while True:
            loop_t = time.monotonic()
            elapsed = loop_t - start_t
            speed_mps = float(args.speed) if args.speed is not None else hall.read_mps()
            if not args.no_autozero and args.speed is None and speed_mps < args.min_speed:
                imu.note_stationary()

            if not imu.is_fresh():
                print("\r[STALE IMU] waiting for gyro stream...                                        ", end="", flush=True)
                time.sleep(period)
                continue

            yaw_dps = imu.get_yaw()
            curv_deg, curv_inv, radius_m = compute_curvature(yaw_dps, speed_mps, args.min_speed)
            direction = turn_direction(curv_deg, args.straight_thresh)

            if curv_deg is None:
                auto_tag = " (auto-zero)" if (not args.no_autozero and args.speed is None) else ""
                print(
                    f"\ryaw={yaw_dps:+6.1f} dps | spd={speed_mps:4.2f} m/s | "
                    f"k=    -- deg/m (    -- 1/m) | R=   inf m | STOP{auto_tag}     ",
                    end="",
                    flush=True,
                )
            else:
                moving_curvs.append(curv_deg)
                r_str = f"{radius_m:6.2f}" if math.isfinite(radius_m) and radius_m < 999.99 else "   inf"
                print(
                    f"\ryaw={yaw_dps:+6.1f} dps | spd={speed_mps:4.2f} m/s | "
                    f"k={curv_deg:+6.1f} deg/m ({curv_inv:+6.3f} 1/m) | R={r_str} m | {direction:<8} ",
                    end="",
                    flush=True,
                )

            if csv_writer is not None:
                csv_writer.writerow([
                    f"{elapsed:.3f}",
                    f"{yaw_dps:.3f}",
                    f"{speed_mps:.4f}",
                    "" if curv_deg is None else f"{curv_deg:.4f}",
                    "" if curv_inv is None else f"{curv_inv:.5f}",
                    "" if radius_m is None else (f"{radius_m:.3f}" if math.isfinite(radius_m) else "inf"),
                    direction,
                ])

            sleep_s = period - (time.monotonic() - loop_t)
            if sleep_s > 0.0:
                time.sleep(sleep_s)
    except KeyboardInterrupt:
        pass
    finally:
        if csv_file is not None:
            csv_file.close()
        if hall is not None:
            hall.close()
        imu.stop()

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
