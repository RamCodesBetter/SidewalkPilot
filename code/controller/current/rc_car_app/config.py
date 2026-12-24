#!/usr/bin/python3
import datetime
import math
import os
import time
from dataclasses import dataclass, field

# --- SELF-DRIVING BUILD FLAGS ---
ENABLE_HALL_SENSOR = True
ENABLE_WEBCAM_VISION = True
USE_PI_CAMERA = True
PI_CAMERA_NUM = 0
PI_CAMERA_ROTATE_180 = True

AUTONOMOUS_CRUISE_PWM = 1.0
AUTONOMOUS_TURN_PWM = 1.0
# Autonomous stints shorter than this don't count toward AUT (avg uptime) or IPKM
# (interventions/km) -- a quick tap in/out isn't a real stint. They STILL count toward
# ADT (distance) and ICSE (last cause code).
AUTONOMY_MIN_SEGMENT_S = 6.0
AUTONOMOUS_WARN_PWM = 0.8
AUTONOMOUS_LIDAR_OVERRIDE_PWM = 0.5
CAMERA_STEER_GAIN = 0.75
CAMERA_TURN_BLEND = 0.35
# Temporal smoothing (EMA) for the model steering command. Damps the frame-to-frame
# "blockiness" of the v3.1 hybrid head, whose argmax can flip between steering buckets
# on ambiguous frames: steer = ALPHA*new + (1-ALPHA)*prev.
#   1.0  = off (raw, jittery)   ~0.5 = balanced   lower = smoother but laggier
# Tune in the field: raise it if the car corners late, lower it if still twitchy.
# 0.45 was chosen from the 2026-07-03 field log (~8 deg/frame raw jitter). At the
# current 50 Hz inference target, it reaches about 91% of a steering step in 80 ms.
STEERING_SMOOTH_ALPHA = 0.45
MAX_AUTONOMOUS_SPEED_MPH = 3.2
MAX_TARGET_HEADING_DEG = 60.0
PASSABLE_WIDTH_MIN_M = 0.40
LIDAR_FORWARD_ANGLE_MIN_DEG = -75
LIDAR_FORWARD_ANGLE_MAX_DEG = 75
LIDAR_HEADING_WINDOW_DEG = 12
LOW_CAMERA_CONFIDENCE = 0.25
HIGH_CAMERA_CONFIDENCE = 0.60
DRIVEWAY_CUT_MIN_FORWARD_CLEARANCE_M = 1.2
DRIVEWAY_CUT_DETECTION_SECONDS = 0.35
FORWARD_OBSTACLE_STOP_DISTANCE_M = 0.5
LIDAR_OVERRIDE_EMERGENCY_STOP_M = 1.05   # hard-stop backstop (raised for earlier reaction)

# --- LiDAR CENTER-CORRIDOR AEB ---
LIDAR_CORRIDOR_HALF_WIDTH_M = 0.762  # dashboard preview: half of a 5ft sidewalk
LIDAR_CENTER_HALF_WIDTH_M = LIDAR_CORRIDOR_HALF_WIDTH_M / 3.0
LIDAR_MIN_CONFIDENCE = 150           # ignore low-confidence points
LIDAR_WARN_M = 1.40                  # warning rung inside the governed center corridor
LIDAR_GOV_FULL_M = 1.65              # governor full throttle at/above this clearance
LIDAR_GOV_STOP_M = 1.25              # governor reaches its hold throttle at/below this
LIDAR_MIN_MOVE_PWM = 0.55            # physical motor dead-zone boundary (reference 0%)
LIDAR_GOV_MIN_REFERENCE = 0.60       # closest non-EMR governor target on the useful scale


def absolute_throttle_to_reference(absolute_pwm: float) -> float:
    """Map physical motor PWM to the useful 0..1 range without changing saved labels."""
    absolute = float(absolute_pwm)
    if not math.isfinite(absolute):
        return 0.0
    absolute = max(0.0, min(1.0, abs(absolute)))
    if absolute <= LIDAR_MIN_MOVE_PWM:
        return 0.0
    usable_span = 1.0 - LIDAR_MIN_MOVE_PWM
    return (absolute - LIDAR_MIN_MOVE_PWM) / usable_span


def reference_throttle_to_absolute(reference_throttle: float) -> float:
    """Map useful-range throttle to physical PWM without changing saved labels."""
    reference = float(reference_throttle)
    if not math.isfinite(reference):
        return 0.0
    reference = max(0.0, min(1.0, reference))
    if reference <= 0.0:
        return 0.0
    return LIDAR_MIN_MOVE_PWM + reference * (1.0 - LIDAR_MIN_MOVE_PWM)


LIDAR_GOV_MIN_PWM = reference_throttle_to_absolute(LIDAR_GOV_MIN_REFERENCE)

# --- GPIO SETUP ---
HALL_SENSOR_GPIO_PIN = 24
# LiDAR is on USB 3.0 now (CP2102, /dev/ttyUSB0) — no GPIO motor-enable pin needed.
MOTOR_RIGHT_FWD_PIN = 19
MOTOR_RIGHT_BWD_PIN = 20
MOTOR_LEFT_FWD_PIN = 25
MOTOR_LEFT_BWD_PIN = 13

# --- PCA9685 SERVO SETTINGS ---
USE_PCA9685_SERVO = True
PCA9685_I2C_ADDRESS = 0x40
PCA9685_SERVO_CHANNEL = 0
PCA9685_FREQUENCY_HZ = 50
# The control/safety loop and servo PWM are separate timing contracts. They are
# both 50 Hz so every control decision can be reflected in the next servo pulse.
CONTROL_LOOP_HZ = 50
STEERING_SERVO_MIN_PULSE_US = 1000
STEERING_SERVO_MAX_PULSE_US = 2000
STEERING_SERVO_ACTUATION_RANGE_DEG = 180
# Equal-curvature 3-point steering map (2026-12-10 SysId + donut/straight log):
#   logical 0   (max left)  -> physical 28.0 deg   (~ -158 deg/s)
#   logical 90  (straight)  -> physical 108.0 deg  (mean_yaw -0.56 dps, mean_cor +0.59 deg)
#   logical 180 (max right) -> physical 176.0 deg  (~ +158 deg/s)
STEERING_SERVO_LEFT_LIMIT_DEG = 28.0
STEERING_SERVO_CENTER_DEG = 108.0
STEERING_SERVO_RIGHT_LIMIT_DEG = 176.0
# Servo angles within this many degrees of center snap to exactly center.
# Keep small so fine offsets (e.g. 88/89/91/92) are still commandable; the
# input deadzone already handles stick jitter near center.
STEERING_CENTER_SNAP_DEG = float(os.environ.get("RC_CAR_STEERING_CENTER_SNAP_DEG", "0.5"))

# --- IMU yaw-rate closed-loop PIDF + kS steering (MG24 on /dev/ttyAMA3) ---
# Default "straight" holds yaw=0 near center around (90 + kF +/- kS) and lets
# turns pass through open-loop. "off" = no IMU. Starting gains come from the
# 2026-12-10 SysId run (scaled from physical to logical deg through L/C/R).
# Because C=117.39 deg is baked into the L/C/R map, kF starts at 0.0 (fine trim).
STEERING_YAW_PID_MODE = "straight"
STEERING_YAW_PID_PORT = "/dev/ttyAMA3"
STEERING_YAW_PID_BAUD = 115200
STEERING_YAW_PID_AXIS = 2  # 0=X 1=Y 2=Z (yaw)
# IMU yaw sign so the controller's convention holds: + = LEFT. Measured on the car
# (2026-06-30): driving straight while drifting LEFT read NEGATIVE yaw, i.e. the raw
# gyro is inverted vs the controller's assumption -> flip it. If a future test shows
# the correction still pushes INTO the drift, set this back to +1.0.
STEERING_YAW_PID_YAW_SIGN = -1.0
STEERING_YAW_PID_KP = 0.55
STEERING_YAW_PID_KI = 0.250
STEERING_YAW_PID_KD = 0.0
STEERING_YAW_PID_KF = 0.0
# Rolling linkage backlash half-width in physical servo deg (measured from steady straight
# segments after left vs right turns: +/-2.1 logical deg ~= +/-2.0 physical deg).
STEERING_YAW_PID_KS_DEG = 2.0
STEERING_YAW_PID_SIDE_DWELL_SEC = 0.12  # turn must persist this long to flip backlash side
# Cooldown after releasing a turn before PID engages so leftover turn momentum decays
# naturally instead of causing a violent opposite-direction counter-whip.
STEERING_YAW_PID_RELEASE_DELAY_SEC = 0.25
# Speed-normalize the correction: the servo->yaw plant gain grows with speed, so a
# fixed kP is too hot fast / sluggish slow. The loop scales the correction by
# REF_SPEED/speed (clamped) so one gain holds across speeds.
STEERING_YAW_PID_REF_SPEED_MPS = 1.0
# Hard cap on the PID correction (deg off the feed-forward center). Bounds rail-slam
# and, with integral clamping, kills windup so behaviour is repeatable run to run.
STEERING_YAW_PID_MAX_CORRECTION_DEG = 20.0
STEERING_YAW_PID_STRAIGHT_BAND_DEG = 5.0    # |cmd-90| within this -> hold yaw=0; beyond -> passthrough
STEERING_YAW_PID_SERIES5_STRAIGHT_BAND_DEG = 1.5  # narrower band during Series 5 autonomy so gentle Pure Pursuit nudges pass through
STEERING_YAW_PID_MIN_SPEED_MPS = 0.05       # below this the PID disengages (handoff with gyro auto-zero)

# Reduce the stronger side below 1.0 if the car pulls while steering is centered.
LEFT_MOTOR_PWM_SCALE = 1.0
RIGHT_MOTOR_PWM_SCALE = 1.0

# --- HUB75 DASHBOARD TELEMETRY ---
ENABLE_HUB75_DASHBOARD_TELEMETRY = True
# Use only the Pi 5 <-> Zero 2 W USB Ethernet gadget for dashboard telemetry.
HUB75_DASHBOARD_TRANSPORT = os.environ.get("RC_CAR_DASHBOARD_TRANSPORT", "udp").strip().lower()
HUB75_DASHBOARD_HOST = os.environ.get("RC_CAR_DASHBOARD_HOST", "192.168.10.2").strip() or "192.168.10.2"
HUB75_DASHBOARD_UDP_PORT = int(os.environ.get("RC_CAR_DASHBOARD_UDP_PORT", "8765"))
HUB75_DASHBOARD_SERIAL_PORT = os.environ.get("RC_CAR_DASHBOARD_SERIAL_PORT", "/dev/ttyACM0")
HUB75_DASHBOARD_BAUD_RATE = 115200
DASHBOARD_TELEMETRY_HZ = 10
HUB75_DASHBOARD_SEND_INTERVAL_SEC = 1.0 / DASHBOARD_TELEMETRY_HZ
HUB75_DASHBOARD_IDLE_EXIT_SEC = 2.0
HUB75_DASHBOARD_SHUTDOWN_ON_EXIT = os.environ.get("RC_CAR_DASHBOARD_SHUTDOWN_ON_EXIT", "1").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
DASHBOARD_BRIGHTNESS_PERCENT_DEFAULT = 100

# --- AUTONOMOUS THROTTLE MODES (V1H1 Row 4, D-pad Left/Right on main page) ---
AUTONOMOUS_THROTTLE_MODES = ("LOW", "ADP", "MAX")
AUTONOMOUS_THROTTLE_MODE_DEFAULT = "LOW"
AUTONOMOUS_THROTTLE_LOW_REFERENCE = 0.35
AUTONOMOUS_THROTTLE_MAX_REFERENCE = 1.00

# --- MOTOR SETTINGS ---
ACCEL_RATE = 0.5
BRAKE_RATE = 8.0
COASTING_RATE = 0.6
AEB_BRAKE_RATE = 10.0
AEB_ACTIVATION_DELAY_SEC = 1.0

# --- SPEED SETTINGS ---
WHEEL_DIAMETER_CM = 7.0
PULSES_PER_REVOLUTION = 455.0
SPEED_SMOOTHING_ALPHA = 0.2
WHEEL_CIRCUMFERENCE_CM = math.pi * WHEEL_DIAMETER_CM
CM_PER_SEC_TO_MPH = 0.0223694

# --- PID SETTINGS ---
KP = 0.50
KI = 0.08
KD = 0.005

# --- LOGGING ---
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
LOG_DIR = os.environ.get("RC_CAR_LOG_DIR", os.path.expanduser("~/logs"))
os.makedirs(LOG_DIR, exist_ok=True)
PHOTO_DIR = os.environ.get("RC_CAR_PHOTO_DIR", os.path.join(PROJECT_ROOT, "media/photos"))
os.makedirs(PHOTO_DIR, exist_ok=True)
CSV_FILENAME = os.path.join(LOG_DIR, f"log_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.csv")
LOG_INTERVAL_SEC = 0.1          # log a CSV row every 100 ms

CSV_HEADERS = [
    "Current Time",
    "Time Since Program Started (s)",
    "Autonomous Mode (On/Off)",
    "Cruise Control (Active/Inactive)",
    "Shift Up PRND (Event)",
    "Shift Down PRND (Event)",
    "Quit (Event)",
    "Increase CC (Event)",
    "Decrease CC (Event)",
    "Steer (Value)",
    "Brake (On/Off)",
    "Gas (Value)",
    "Maximum Speed Recall (MPH)",
    "Average Speed (MPH)",
    "Current Speed (MPH)",
    "Motor PWM Value",
    "Gear Mode",
    "Cruise Control Target Speed (MPH)",
    "LiDAR Front Distance (m)",
    "LiDAR Left Distance (m)",
    "LiDAR Right Distance (m)",
    "LiDAR Back Distance (m)",
    "LiDAR Determined Direction",
    "Target Heading (deg)",
    "Stop Reason",
    "CPU Usage (%)",
    "Memory Usage (%)",
    "Number of LiDAR Points in Scan",
    "Time Since Last Hall Sensor Pulse (s)",
    "CPU Temp (C)",
    "AEB Enabled (On/Off)",
    "AEB Triggered (On/Off)",
    "PID Output (Cruise Control)",
    "LiDAR Best Heading (deg)",
    "LiDAR Heading Confidence",
    "LiDAR Forward Clearance (m)",
    "Camera Steering Bias",
    "Camera Confidence",
    "Camera Left Edge Found",
    "Camera Right Edge Found",
    "Camera Corridor Width (px)",
    "Driveway Cut Suspected",
    "Steering Servo Deg",
    "Intervention (Event)",
    "Intervention Cause",
    "Autonomous Throttle Mode",
    "Series 5 Valid",
    "Series 5 Curvature (rad/m)",
    "Series 5 Edge Buffer (m)",
    "Series 5 Path Length (m)",
    "Dashboard JSON Payload",
]

GEARS = ["P", "R", "N", "D"]
# Manba One controller (2.4 GHz USB dongle / XInput `Xbox 360 Controller`):
#   Axes:    LS X=0, LS Y=1, LT(brake)=2, RS X=3, RS Y=4, RT(gas)=5
#   Buttons: A=0, B=1, X=2, Y=3, LB=4, RB=5, View(-)=6, Menu(+)=7, Home=8, LSB=9, RSB=10
#   Paddles: M1=(A->B), M2=(A->Y), M3=(A->X), M4=(B->Y) rapid macros (<100 ms; 125 ms loop window)
STEERING_AXIS = 0
STEERING_DEADZONE = 0.1
DASHBOARD_PAGE_AXIS = 4
DASHBOARD_PAGE_HORIZONTAL_AXIS = 3
THROTTLE_AXIS = 5
BRAKE_AXIS = 2
SHARED_TRIGGER_AXIS = False
DEBUG_CONTROLLER_INPUTS = False
DASHBOARD_PAGE_COUNT = 17
DASHBOARD_PAGE_AXIS_THRESHOLD = 0.65
DASHBOARD_PAGE_HOLD_SEC = 0.05
DASHBOARD_SCROLL_REPEAT_START_SEC = 0.6
DASHBOARD_SCROLL_REPEAT_INTERVAL_SEC = 0.22
DPAD_SCROLL_REPEAT_START_SEC = 0.6
DPAD_SCROLL_REPEAT_INTERVAL_SEC = 0.22
NAV_LETTER_REPEAT_START_SEC = 0.35
NAV_LETTER_REPEAT_INTERVAL_SEC = 0.08

CRUISE_TOGGLE_BUTTONS = (3,)
SHIFT_DOWN_BUTTON = 4
SHIFT_UP_BUTTON = 5
AUTONOMY_TOGGLE_BUTTON = 0
AEB_TOGGLE_BUTTON = 10
PHOTO_BUTTON = 1
AUTO_PHOTO_BUTTON = 7
MANBA_COMBO_WINDOW_SEC = 0.125
MANBA_PADDLE_COMBOS = {
    (0, 1): "M1",
    (0, 3): "M2",
    (0, 2): "M3",
    (1, 3): "M4",
}
# High-rate run capture: when auto-photo is ON it now captures continuously at this
# fps (instead of the old 2-4s random) for dense training-data runs. Each frame is
# labeled with the live logical steering + throttle (appended to a per-run CSV; the
# JSON is built when the run ends).
PHOTO_RUN_CAPTURE_FPS = 10.0

# Jetson Orin Nano remote inference. The Raspberry Pi 5 sends each camera frame
# and the active model choice over Ethernet, then applies the returned steering
# value. A host is required; if the Jetson is unreachable, autonomy holds safely.
# The Raspberry Pi 5 Ethernet address is
# 10.42.0.1 (NetworkManager "shared" mode, connection 'jetson-eth-share'); the
# Jetson Orin Nano is pinned to 10.42.0.2 so the link survives reboots. It keeps
# internet access through gateway 10.42.0.1. This is separate from the
# Raspberry Pi 5-to-Zero 2 W dashboard USB link on 192.168.10.x.
JETSON_STEERING_HOST = "10.42.0.2"
JETSON_STEERING_PORT = 8770
# Pi 5 runs control/camera at 50 Hz (20 ms/frame), while Ethernet JPEG + Jon inference
# completes at ~30-35 Hz (capture-to-result ~50-67 ms, i.e., 2-3 camera frames). Keep
# the 50 Hz control/IMU/LiDAR loop intact and size freshness gates for real wire lag.
JETSON_RESULT_MAX_AGE_SEC = 0.16
JETSON_RESULT_MAX_FRAME_LAG = 5
SERIES5_JETSON_RESULT_MAX_AGE_SEC = 0.28
SERIES5_JETSON_RESULT_MAX_FRAME_LAG = 13
# Hold last valid Series 5 steer/throttle through brief 1-4 frame rain/glare mask blips
# (< 0.25 s) without slamming hard brake and resetting PWM to 0.00. Persistent invalid
# paths (>= 0.25 s) or an invalid path at autonomy start still hard-stop immediately.
SERIES5_INVALID_PATH_DEBOUNCE_SEC = 0.25
CONTROL_LOOP_STALL_WARN_SEC = 0.10

# Interruption clip recorder (dad+son suggestion #1). While autonomous, keep a rolling
# buffer of the exact JPEGs sent to Jon; the instant the driver takes over
# (autonomous -> manual) a background thread saves the last INTERRUPTION_CLIP_SECONDS
# to INTERRUPTION_CLIP_DIR as clip_<stamp>.mp4 -- the moments right before the takeover.
# At quit every clip is rsync'd to Jon:/nvme/interruption_clips/ for clip_bucket_analyzer.py.
# Records ONLY while autonomous, strictly the seconds BEFORE the takeover (no post-roll).
INTERRUPTION_CLIP_ENABLED = True
INTERRUPTION_CLIP_SECONDS = 2.0
INTERRUPTION_CLIP_DIR = "~/interruption_clips"

NAV_SELECT_BUTTON = 2
QUIT_BUTTON = 8


def create_state():
    return {
        "steer": 0.0,
        "steering_servo_deg": STEERING_SERVO_ACTUATION_RANGE_DEG / 2.0,
        "tune_selected_row": 0,
        # Live-tunable yaw PIDF gains (dashboard TUNE page). Start at config values (0).
        "yaw_kp": float(STEERING_YAW_PID_KP),
        "yaw_ki": float(STEERING_YAW_PID_KI),
        "yaw_kd": float(STEERING_YAW_PID_KD),
        "yaw_kf": float(STEERING_YAW_PID_KF),
        "yaw_pid_reset": False,
        "steering_effective_servo_deg": STEERING_SERVO_ACTUATION_RANGE_DEG / 2.0,
        "_jon_result_sequence": 0,
        "_jon_submitted_frame_sequence": 0,
        "throttle": 0.0,
        "brake": False,
        "brake_force": 0.0,
        "manual_brake_force": 0.0,
        "cc_active": False,
        "cc_target_speed": 0.0,
        "current_motor_pwm": 0.0,
        "gear_mode": "P",
        "direction_arrow": " ",
        "target_heading_deg": 0.0,
        "stop_reason": "",
        "event_shift_up": False,
        "event_shift_down": False,
        "event_quit_pressed": False,
        "event_cc_increase": False,
        "event_cc_decrease": False,
        "event_intervention": False,
        "intervention_cause": "",
        "lidar_front_dist": 12.0,
        "lidar_left_dist": 12.0,
        "lidar_right_dist": 12.0,
        "lidar_back_dist": 12.0,
        "lidar_stop_threshold_m": FORWARD_OBSTACLE_STOP_DISTANCE_M,
        "lidar_warn_threshold_m": 1.2,
        "lidar_best_heading_deg": 0.0,
        "lidar_heading_confidence": 0.0,
        "lidar_forward_clearance_m": 12.0,
        "lidar_override_active": False,
        "lidar_override_side": "",
        "lidar_lane_occupancy": "",
        "lidar_emergency_lane_occupancy": "",
        "lidar_lane_action": "normal",
        "lidar_throttle_cap": 1.0,
        "lidar_emergency_stop": False,
        "lidar_scan_fresh": False,
        "num_lidar_points": 0,
        "autonomous_mode": False,
        "autonomous_throttle_mode": AUTONOMOUS_THROTTLE_MODE_DEFAULT,
        "active_model_choice": "",
        "s5_valid": False,
        "s5_curvature_rad_m": 0.0,
        "s5_min_edge_buffer_m": 0.0,
        "s5_path_length_m": 0.0,
        "s5_mean_prob": 0.0,
        "s5_model_ms": 0.0,
        "s5_bev_ms": 0.0,
        "s5_plan_ms": 0.0,
        "s5_planner_mode": "",
        "s5_throttle_norm": 0.0,
        "camera_steering_bias": 0.0,
        "camera_confidence": 0.0,
        "camera_left_edge_found": False,
        "camera_right_edge_found": False,
        "camera_corridor_width_px": 0.0,
        "driveway_cut_suspected": False,
        "dashboard_brightness_percent": DASHBOARD_BRIGHTNESS_PERCENT_DEFAULT,
        "dashboard_page": 1,
        "dashboard_page_vertical": 1,
        "dashboard_page_horizontal": 1,
        "dashboard_page_axis_value": 0.0,
        "dashboard_page_horizontal_axis_value": 0.0,
        "dpad_y_value": 0,
        "dashboard_throttle_percent": 0,
        "dashboard_brake_percent": 0,
        "dashboard_payload_json": "",
        "auto_photo_enabled": False,
    }


@dataclass
class Metrics:
    pulse_count: int = 0
    last_pulse_time: float = field(default_factory=time.time)
    previous_pulse_count: int = 0
    previous_speed_calculation_time: float = field(default_factory=time.time)
    current_raw_mph: float = 0.0
    smoothed_speed_mph: float = 0.0
    max_speed_recall: float = 0.0
    total_distance_cm: float = 0.0
    # --- autonomy metrics (V2H2 dashboard page) ---
    # Segments shorter than AUTONOMY_MIN_SEGMENT_S are ignored for AUT + IPKM (a quick
    # tap-in/tap-out isn't a real autonomous stint) but STILL count for ADT + ICSE.
    auto_distance_cm: float = 0.0      # ADT: distance driven while autonomous (ALL segments)
    auto_time_s: float = 0.0           # AUT numerator: summed uptime of COUNTED (>=6s) segments
    auto_intervention_count: int = 0   # IPKM: disengagements from COUNTED (>=6s) segments only
    auto_segments: int = 0             # AUT denominator: number of COUNTED (>=6s) segments
    auto_segment_s: float = 0.0        # duration of the CURRENT autonomous segment (in progress)
    auto_prev_engaged: bool = False    # edge-detect autonomous_mode
    auto_last_cause_code: str = ""     # ICSE: last disengagement cause code (ALL segments)
    start_time: float = field(default_factory=time.time)
    pid_integral_error: float = 0.0
    pid_previous_error: float = 0.0
    pid_output: float = 0.0
    stop_warning_start_time: float = 0.0
    aeb_enabled: bool = True
    aeb_triggered: bool = False
    last_confident_heading_deg: float = 0.0
    driveway_cut_candidate_since: float = 0.0
    cruise_ignore_throttle_until_release: bool = False
    dashboard_page_axis_direction: int = 0
    dashboard_page_axis_hold_since: float = 0.0
    dashboard_page_axis_latched: bool = False
    dashboard_page_axis_last_repeat_time: float = 0.0
    dashboard_page_horizontal_axis_direction: int = 0
    dashboard_page_horizontal_axis_hold_since: float = 0.0
    dashboard_page_horizontal_axis_latched: bool = False
    dashboard_page_horizontal_axis_last_repeat_time: float = 0.0
    dpad_y_direction: int = 0
    dpad_y_hold_since: float = 0.0
    dpad_y_last_repeat_time: float = 0.0
    dpad_x_direction: int = 0
    dpad_x_hold_since: float = 0.0
    dpad_x_last_repeat_time: float = 0.0
    dashboard_page_transition: str = ""
    dashboard_cpu_temp_c: float = 0.0
    dashboard_cpu_temp_last_sample_time: float = 0.0
    dashboard_photos_run: int = 0
    dashboard_photos_all: int = 0
    auto_photo_next_time: float = 0.0
    servo_error_count: int = 0
    servo_error_last_log_time: float = 0.0
    servo_fault_until: float = 0.0
