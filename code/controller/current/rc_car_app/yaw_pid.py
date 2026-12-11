"""yaw_pid.py — closed-loop PIDF steering from the MG24 IMU yaw rate.

Two pieces:
  * ImuReader      — background thread that reads the MG24 gyro CSV on a serial
                     port (default /dev/ttyAMA3), filters the yaw axis, exposes
                     the latest filtered yaw rate (deg/s).
  * YawController  — turns a commanded logical steering angle (0..180) into the
                     angle to ACTUALLY send, by closing a PIDF loop on yaw rate.

Modes (set STEERING_YAW_PID_MODE in config):
  "off"      -> passthrough: returns the commanded angle unchanged.
  "straight" -> only acts near center: holds yaw=0 around (center + kF) when
                commanding near 90; turns pass through untouched.

Sign convention: with the runtime yaw sign, measured yaw + = RIGHT rotation, - = LEFT.
Standard PID error = target - measured: a LEFT drift (measured negative) yields a
POSITIVE error -> INCREASE the servo (steer right) to counter it; a RIGHT drift yields
a negative error -> steer left. Negative feedback: the correction always OPPOSES the yaw.
"""

import collections
import math
import threading
import time

try:
    import serial  # pyserial
except ImportError:  # pragma: no cover - runtime import guard
    serial = None


def _clamp(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


class ImuReader:
    """Background reader for the MG24 gyro stream `gx,gy,gz` (deg/s, bias-corrected
    by the firmware). Mirrors the LidarParser/GpsReader thread pattern."""

    def __init__(self, port="/dev/ttyAMA3", baud=115200, axis=2, sign=1.0, median=3, ema=0.45):
        self.port = port
        self.baud = baud
        self.axis = axis
        self.sign = float(sign)   # flips raw gyro so the controller sees + = LEFT
        self._median_n = max(1, int(median))
        self._ema_a = float(ema)
        self._med = collections.deque(maxlen=self._median_n)
        self._ema = 0.0
        self._yaw = 0.0
        self._bias = 0.0          # residual gyro zero-offset, learned while stopped
        self._ok = False
        self._last_rx = 0.0
        self.lock = threading.Lock()
        self.running = False
        self.thread = None

    def start(self):
        if serial is None:
            print("IMU disabled: pyserial unavailable.")
            return False
        if self.running:
            return True
        self.running = True
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        return True

    def stop(self):
        self.running = False
        if self.thread:
            self.thread.join(timeout=1.0)

    def _run(self):
        try:
            ser = serial.Serial(self.port, self.baud, timeout=0.2)
        except Exception as exc:
            print(f"IMU disabled: failed to open {self.port}: {exc}")
            self.running = False
            return
        try:
            ser.reset_input_buffer()
        except Exception:
            pass
        while self.running:
            try:
                line = ser.readline().decode("utf-8", "ignore").strip()
                if not line or line == "READY" or line.startswith("ERR"):
                    continue
                parts = line.split(",")
                if len(parts) != 3:
                    continue
                try:
                    raw = float(parts[self.axis]) * self.sign
                except (ValueError, IndexError):
                    continue
                if not math.isfinite(raw):
                    continue
                self._med.append(raw)
                s = sorted(self._med)
                m = s[len(s) // 2]
                self._ema = self._ema_a * m + (1.0 - self._ema_a) * self._ema
                with self.lock:
                    self._yaw = self._ema
                    self._ok = True
                    self._last_rx = time.time()
            except Exception:
                time.sleep(0.02)
        try:
            ser.close()
        except Exception:
            pass

    def get_yaw(self):
        """Latest filtered yaw rate (deg/s), residual-bias corrected. + = LEFT."""
        with self.lock:
            return self._yaw - self._bias

    def note_stationary(self):
        """Call each loop while the car is KNOWN to be stopped: the true yaw is 0,
        so slowly pull the bias toward the current reading. Cancels the residual
        gyro zero-offset (e.g. the -2.2 dps the firmware bias-cal left behind) WITHOUT
        a deadband, so small real turn rates still come through while driving."""
        with self.lock:
            self._bias = 0.98 * self._bias + 0.02 * self._yaw

    def is_fresh(self, max_age_sec=0.5):
        with self.lock:
            return self._ok and (time.time() - self._last_rx) < max_age_sec


class YawController:
    """PIDF + directional backlash kS on yaw rate. compute() returns the logical servo angle."""

    def __init__(self, mode="off", kp=0.0, ki=0.0, kd=0.0, kf=0.0,
                 ks_after_left_deg=0.0, ks_after_right_deg=0.0, side_dwell_sec=0.12,
                 release_delay_sec=0.0,
                 straight_band_deg=5.0, min_speed_mps=0.2,
                 center_deg=90.0, actuation_range_deg=180.0,
                 ref_speed_mps=1.0, max_correction_deg=20.0):
        self.mode = mode
        self.kp = float(kp)
        self.ki = float(ki)
        self.kd = float(kd)
        self.kf = float(kf)                                        # straight feed-forward offset (logical deg)
        self.ks_after_left = max(0.0, float(ks_after_left_deg))    # +shift after a left turn (takes up slack)
        self.ks_after_right = max(0.0, float(ks_after_right_deg))  # -shift after a right turn (takes up slack)
        self.side_dwell_sec = max(0.0, float(side_dwell_sec))      # anti-flick dwell before flipping side
        self.release_delay_sec = max(0.0, float(release_delay_sec))  # post-turn settle before PID engages
        self.ref_speed = max(0.1, float(ref_speed_mps))            # speed the gains are tuned at
        self.max_correction = max(1.0, float(max_correction_deg))  # clamp on the PID correction (deg)
        self._speed_norm_floor = 0.5                 # don't over-amplify gains at crawling speeds
        self._speed_norm_min = 0.4                   # clamp the speed-scale factor
        self._speed_norm_max = 1.2
        self.straight_band = float(straight_band_deg)
        self.min_speed = float(min_speed_mps)
        self.center = float(center_deg)
        self.range = float(actuation_range_deg)
        self._integral = 0.0
        self._prev_error = None
        self._last_side = 0           # -1 = last turned left, +1 = last turned right, 0 = none yet
        self._cand_side = 0
        self._cand_dwell = 0.0
        self._release_cooldown = 0.0  # seconds left to hold open-loop straight after a turn
        self.engaged = False          # True when closed-loop PID is actively correcting
        self.override_active = False  # True when straight-hold FF/kS or PIDF supplies the command
        self.last_target_yaw = 0.0
        self.last_correction = 0.0

    def reset(self):
        self._integral = 0.0
        self._prev_error = None
        self.engaged = False
        self.override_active = False
        self.last_correction = 0.0

    def compute(self, commanded_deg, measured_yaw_dps, speed_mps, dt, allow=True):
        """commanded_deg: model/joystick logical target (0..180).
        measured_yaw_dps: filtered yaw rate (+ = right). speed_mps: forward speed.
        allow: external gate (fresh IMU, forward gear, no LiDAR override).
        Returns the logical angle to send to the servo."""
        if self.mode == "off" or not allow:
            self.reset()
            return commanded_deg

        # Track which side we last genuinely steered toward (dwell-gated so stick spring-back
        # cannot accidentally flip the backlash compensation backwards).
        if commanded_deg > self.center + self.straight_band:
            side = 1    # right turn
        elif commanded_deg < self.center - self.straight_band:
            side = -1   # left turn
        else:
            side = 0
        if side == 0:
            self._cand_side = 0
            self._cand_dwell = 0.0
        else:
            if side == self._cand_side:
                self._cand_dwell += max(0.0, dt)
            else:
                self._cand_side = side
                self._cand_dwell = max(0.0, dt)
            if self._cand_dwell >= self.side_dwell_sec:
                self._last_side = side

        # Only hold straight near center; let real turns pass through untouched and arm
        # the post-turn settle cooldown so turn momentum decays before PID re-engages.
        if abs(commanded_deg - self.center) > self.straight_band:
            self.reset()
            self._release_cooldown = self.release_delay_sec
            return commanded_deg

        target_yaw = 0.0
        if self._last_side < 0:
            ks_shift = self.ks_after_left      # came from left -> push right past C to take up slop
        elif self._last_side > 0:
            ks_shift = -self.ks_after_right    # came from right -> pull left before C to take up slop
        else:
            ks_shift = 0.0
        ff_servo = _clamp(self.center + self.kf + ks_shift, 0.0, self.range)

        # Wait out post-turn settle cooldown: hold open-loop straight while the wheels
        # finish returning and leftover turn yaw rate dies out (prevents counter-whip).
        if self._release_cooldown > 0.0:
            self._release_cooldown = max(0.0, self._release_cooldown - max(0.0, dt))
            self.reset()
            self.override_active = True
            self.last_target_yaw = target_yaw
            return ff_servo

        # Below the engage speed: pre-position at (center + kF) without running PID
        # so gyro noise/bias at standstill never winds up the integral.
        if speed_mps < self.min_speed:
            self.reset()
            self.override_active = True
            self.last_target_yaw = target_yaw
            return ff_servo

        error = target_yaw - measured_yaw_dps          # + = yawing left -> raise servo (steer right)

        self._integral = self._integral + error * dt
        if self.ki > 0.0:
            i_limit = self.max_correction / self.ki
            self._integral = _clamp(self._integral, -i_limit, i_limit)

        if self._prev_error is None or dt <= 0.0:
            deriv = 0.0
        else:
            deriv = (error - self._prev_error) / dt
        self._prev_error = error

        speed_norm = _clamp(self.ref_speed / max(speed_mps, self._speed_norm_floor),
                            self._speed_norm_min, self._speed_norm_max)

        out = (self.kp * error + self.ki * self._integral + self.kd * deriv) * speed_norm
        out = _clamp(out, -self.max_correction, self.max_correction)
        self.engaged = True
        self.override_active = True
        self.last_target_yaw = target_yaw
        self.last_correction = out
        return _clamp(ff_servo + out, 0.0, self.range)
