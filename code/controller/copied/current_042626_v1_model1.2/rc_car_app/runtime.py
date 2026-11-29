#!/usr/bin/python3
import datetime
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil
import pygame

from .config import (
    ACCEL_RATE,
    AEB_BRAKE_RATE,
    AUTONOMOUS_CRUISE_PWM,
    AUTONOMOUS_LIDAR_OVERRIDE_PWM,
    AUTONOMOUS_TURN_PWM,
    BRAKE_RATE,
    CM_PER_SEC_TO_MPH,
    COASTING_RATE,
    CSV_FILENAME,
    CSV_HEADERS,
    DEBUG_CONTROLLER_INPUTS,
    DASHBOARD_PAGE_AXIS,
    DASHBOARD_PAGE_AXIS_THRESHOLD,
    DASHBOARD_PAGE_COUNT,
    DASHBOARD_PAGE_HOLD_SEC,
    DASHBOARD_BRIGHTNESS_STEP_PERCENT,
    HAZARD_BUTTON,
    FORWARD_OBSTACLE_STOP_DISTANCE_M,
    GEARS,
    KD,
    KI,
    KP,
    LEFT_MOTOR_PWM_SCALE,
    LOW_CAMERA_CONFIDENCE,
    LOG_INTERVAL_SEC,
    LIDAR_OVERRIDE_EMERGENCY_STOP_M,
    LIDAR_OVERRIDE_SIDE_CLEARANCE_M,
    LIDAR_OVERRIDE_STEER_DEG,
    MAX_TARGET_HEADING_DEG,
    PHOTO_BUTTON,
    PHOTO_DIR,
    PULSES_PER_REVOLUTION,
    SPEED_SMOOTHING_ALPHA,
    STEERING_AXIS,
    STEERING_SERVO_ACTUATION_RANGE_DEG,
    THROTTLE_AXIS,
    TURN_SIGNAL_BLINK_INTERVAL_SEC,
    ENABLE_HUB75_DASHBOARD_TELEMETRY,
    HUB75_DASHBOARD_BAUD_RATE,
    HUB75_DASHBOARD_HOST,
    DASHBOARD_BRIGHTNESS_PERCENT_DEFAULT,
    HUB75_DASHBOARD_SEND_INTERVAL_SEC,
    HUB75_DASHBOARD_SERIAL_PORT,
    HUB75_DASHBOARD_TRANSPORT,
    HUB75_DASHBOARD_UDP_PORT,
    WHEEL_CIRCUMFERENCE_CM,
    create_state,
    Metrics,
    BRAKE_AXIS,
    CRUISE_TOGGLE_BUTTONS,
    SHIFT_DOWN_BUTTON,
    SHIFT_UP_BUTTON,
    AUTONOMY_TOGGLE_BUTTON,
    AEB_TOGGLE_BUTTON,
    QUIT_BUTTON,
    RIGHT_MOTOR_PWM_SCALE,
    SHARED_TRIGGER_AXIS,
    HUB75_DASHBOARD_IDLE_EXIT_SEC,
)
from .hardware import Hardware
from .lidar import (
    BAUD_RATE,
    MAX_LIDAR_RANGE_M,
    OBSTACLE_STOP_THRESHOLD_M,
    OBSTACLE_WARN_THRESHOLD_M,
    SERIAL_PORT,
    LidarParser,
    determine_turn_direction,
)
from .logging_utils import init_csv_logger, log_data_to_csv
from .hub75_dashboard import Hub75DashboardSender
from .vision import WebcamVisionProcessor

# An Event is a thread-safe flag. One thread can set it while another waits or checks is_set();
# unlike a data queue, it does not count how many times it was set.
shutdown_flag = threading.Event()
current_photo_run_dir: Path | None = None


def print_controls():
    print("Controls:")
    print(f"  Left stick X (axis {STEERING_AXIS}): steering")
    print(f"  Right trigger (axis {THROTTLE_AXIS}): throttle")
    print(f"  Left trigger (axis {BRAKE_AXIS}): brake")

    if SHARED_TRIGGER_AXIS:
        print("  Trigger mode: shared axis")

    print(f"  Buttons {CRUISE_TOGGLE_BUTTONS}: cruise control toggle")
    print(f"  Button {SHIFT_DOWN_BUTTON}: shift down")
    print(f"  Button {SHIFT_UP_BUTTON}: shift up")
    print(f"  Button {AUTONOMY_TOGGLE_BUTTON}: toggle autonomous mode")
    print(f"  Button {AEB_TOGGLE_BUTTON}: toggle AEB")
    print(f"  Button {PHOTO_BUTTON}: take photo")
    print(f"  Button {QUIT_BUTTON}: quit")
    print("  D-pad up/down: adjust cruise speed, or display brightness when cruise is off")
    print(f"  Right stick Y (axis {DASHBOARD_PAGE_AXIS}): hold up/down for dashboard pages")


def normalize_trigger_axis(raw_value):
    # Joystick devices can expose different resting values. Convert the raw axis convention
    # before using a trigger as a throttle demand.
    if raw_value < -0.95:
        return 0.0

    if raw_value <= 1.0:
        return max(0.0, min(1.0, (raw_value + 1.0) / 2.0))

    return max(0.0, min(1.0, raw_value))


def split_shared_trigger_axis(raw_value):
    throttle = max(0.0, raw_value)
    brake_force = max(0.0, -raw_value)
    return throttle, brake_force


def clamp_servo_degrees(value: float) -> float:
    return max(0.0, min(float(STEERING_SERVO_ACTUATION_RANGE_DEG), float(value)))


def steering_degrees_to_normalized(servo_degrees: float) -> float:
    # Convert actuator degrees to a signed turn signal for consumers that expect zero to mean
    # centered, not full left.
    center_degrees = float(STEERING_SERVO_ACTUATION_RANGE_DEG) / 2.0

    if center_degrees <= 0.0:
        return 0.0

    return max(-1.0, min(1.0, (float(servo_degrees) - center_degrees) / center_degrees))


def joystick_steer_to_servo_degrees(raw_value: float) -> float:
    clamped = max(-1.0, min(1.0, float(raw_value)))
    return ((clamped + 1.0) / 2.0) * float(STEERING_SERVO_ACTUATION_RANGE_DEG)


def center_steering(state):
    state["steer"] = 0.0
    state["steering_servo_deg"] = float(STEERING_SERVO_ACTUATION_RANGE_DEG) / 2.0


def format_lidar_dashboard_points(lidar_scan, max_points: int = 180) -> list[list[float]]:
    if not lidar_scan:
        return []

    valid_points = [
        point
        for point in lidar_scan
        if getattr(point, "is_valid", False)
        and getattr(point, "distance_mm", 0) > 0
        and getattr(point, "confidence", 0) >= 150
    ]

    if not valid_points:
        return []

    stride = max(1, len(valid_points) // max_points)
    dashboard_points = []

    for point in valid_points[::stride][:max_points]:
        dashboard_points.append(
            [
                round(float(getattr(point, "angle_deg", 0.0)), 1),
                round(float(getattr(point, "distance_mm", 0.0)) / 1000.0, 2),
            ]
        )

    return dashboard_points


def get_dashboard_drive_mode(state) -> str:
    if state.get("lidar_override_active"):
        return "LDR"

    if state["autonomous_mode"]:
        return "ATO"

    if state["cc_active"]:
        return "CC"

    return "MAN"


def get_speed_scaled_lidar_thresholds(speed_mph: float) -> tuple[float, float, float]:
    multiplier = 1.75 if float(speed_mph) > 3.0 else 1.0
    return (
        OBSTACLE_STOP_THRESHOLD_M * multiplier,
        OBSTACLE_WARN_THRESHOLD_M * multiplier,
        FORWARD_OBSTACLE_STOP_DISTANCE_M * multiplier,
    )


def pick_lidar_override_side(state, lidar_scan) -> str | None:
    left_clear = float(state.get("lidar_left_dist", 0.0)) >= LIDAR_OVERRIDE_SIDE_CLEARANCE_M
    right_clear = float(state.get("lidar_right_dist", 0.0)) >= LIDAR_OVERRIDE_SIDE_CLEARANCE_M

    if not left_clear and not right_clear:
        return None

    warn_distance = float(state.get("lidar_warn_threshold_m", OBSTACLE_WARN_THRESHOLD_M))
    left_obstacle_score = 0.0
    right_obstacle_score = 0.0

    for point in lidar_scan or []:
        if (
            not getattr(point, "is_valid", False)
            or getattr(point, "distance_mm", 0) <= 0
            or getattr(point, "confidence", 0) < 150
        ):
            continue

        angle = float(getattr(point, "angle_deg", 0.0))

        if angle > 180.0:
            angle -= 360.0

        if angle < -75.0 or angle > 75.0:
            continue

        distance_m = float(getattr(point, "distance_mm", 0.0)) / 1000.0

        if distance_m > warn_distance:
            continue

        score = max(0.0, warn_distance - distance_m) + 0.05

        if angle < -5.0:
            left_obstacle_score += score
        elif angle > 5.0:
            right_obstacle_score += score
        else:
            left_obstacle_score += score * 0.5
            right_obstacle_score += score * 0.5

    if left_obstacle_score > right_obstacle_score * 1.15:
        return "right" if right_clear else None

    if right_obstacle_score > left_obstacle_score * 1.15:
        return "left" if left_clear else None

    if right_clear and not left_clear:
        return "right"

    if left_clear and not right_clear:
        return "left"

    return (
        "right"
        if float(state.get("lidar_right_dist", 0.0)) >= float(state.get("lidar_left_dist", 0.0))
        else "left"
    )


def update_dashboard_page_selection(state, metrics) -> None:
    axis_value = float(state.get("dashboard_page_axis_value", 0.0))

    if axis_value >= DASHBOARD_PAGE_AXIS_THRESHOLD:
        direction = 1
    elif axis_value <= -DASHBOARD_PAGE_AXIS_THRESHOLD:
        direction = -1
    else:
        metrics.dashboard_page_axis_direction = 0
        metrics.dashboard_page_axis_hold_since = 0.0
        metrics.dashboard_page_axis_latched = False
        return

    # This clock is for elapsed intervals: subtract two readings to get seconds. Its origin is
    # unspecified, so do not interpret a reading as a date or compare it to a wall-clock
    # timestamp.
    now = time.monotonic()

    if direction != metrics.dashboard_page_axis_direction:
        metrics.dashboard_page_axis_direction = direction
        metrics.dashboard_page_axis_hold_since = now
        metrics.dashboard_page_axis_latched = False
        return

    if metrics.dashboard_page_axis_latched:
        return

    if now - metrics.dashboard_page_axis_hold_since < DASHBOARD_PAGE_HOLD_SEC:
        return

    current_page = max(1, min(DASHBOARD_PAGE_COUNT, int(state.get("dashboard_page", 1))))
    next_page = ((current_page - 1 + direction) % DASHBOARD_PAGE_COUNT) + 1
    metrics.dashboard_page_axis_latched = True
    state["dashboard_page"] = next_page
    metrics.dashboard_page_transition = "forward" if direction > 0 else "back"


def apply_hard_stop_state(state, reason: str):
    state["target_heading_deg"] = 0.0
    center_steering(state)
    state["throttle"] = 0.0
    state["brake"] = True
    state["brake_force"] = 1.0
    state["stop_reason"] = reason


def cancel_autonomous_mode(state, metrics, reason: str, center: bool = True):
    if reason:
        print(reason)

    state["autonomous_mode"] = False
    state["throttle"] = 0.0
    state["brake"] = False
    state["brake_force"] = 0.0
    state["manual_brake_force"] = 0.0
    state["current_motor_pwm"] = 0.0
    state["dashboard_throttle_percent"] = 0
    state["dashboard_brake_percent"] = 0

    if center:
        center_steering(state)

    metrics.driveway_cut_candidate_since = 0.0
    metrics.pid_integral_error = 0.0
    metrics.pid_previous_error = 0.0
    metrics.pid_output = 0.0


def move_toward(current: float, target: float, rate: float, dt: float) -> float:
    step = max(0.0, rate) * max(0.0, dt)

    if current < target:
        return min(current + step, target)

    if current > target:
        return max(current - step, target)

    return target


def print_controller_telemetry(event):
    if event.type == pygame.JOYAXISMOTION:
        print(f"[controller] axis {event.axis} -> {event.value:.3f}")
    elif event.type == pygame.JOYBUTTONDOWN:
        print(f"[controller] button {event.button} down")
    elif event.type == pygame.JOYBUTTONUP:
        print(f"[controller] button {event.button} up")
    elif event.type == pygame.JOYHATMOTION:
        print(f"[controller] hat -> {event.value}")


def try_toggle_cruise_control(state, metrics, dashboard_sender = None):
    if state["gear_mode"] != "D":
        print(f"Cruise Control not enabled: gear must be D, current gear is {state['gear_mode']}.")
        return

    if state["brake"]:
        print("Cruise Control not enabled: brake is active.")
        return

    if metrics.smoothed_speed_mph <= 0.1:
        print("Cruise Control not enabled: speed is too low or hall sensor is not reporting.")
        return

    state["cc_active"] = not state["cc_active"]

    if state["cc_active"]:
        state["cc_target_speed"] = metrics.smoothed_speed_mph
        metrics.cruise_ignore_throttle_until_release = state["throttle"] > 0.05
        print(f"Cruise Control ENABLED at {state['cc_target_speed']:.2f} mph.")
        queue_cc_enabled_notification(dashboard_sender, state["cc_target_speed"])
    else:
        metrics.cruise_ignore_throttle_until_release = False
        print("Cruise Control DISABLED.")
        queue_cc_disabled_notification(dashboard_sender)

    metrics.pid_integral_error = 0.0
    metrics.pid_previous_error = 0.0
    metrics.pid_output = 0.0


def format_cc_speed_cells(speed_mph: float) -> list[str]:
    clamped = max(0.0, min(9.9, float(speed_mph)))
    tenths = int(round(clamped * 10.0))

    if tenths > 99:
        tenths = 99

    return [f"{tenths // 10}.", str(tenths % 10)]


def queue_dashboard_notification(dashboard_sender, cells: list[str], duration_sec: float = 2.0):
    if dashboard_sender is None:
        return
    dashboard_sender.queue_notification(cells, duration_sec = duration_sec)


def queue_cc_enabled_notification(dashboard_sender, target_speed_mph: float):
    speed_cells = format_cc_speed_cells(target_speed_mph)
    queue_dashboard_notification(
        dashboard_sender, ["C", "C", ":", "O", "N", "@", speed_cells[0], speed_cells[1]]
    )


def queue_cc_adjust_notification(dashboard_sender, target_speed_mph: float):
    speed_cells = format_cc_speed_cells(target_speed_mph)
    queue_dashboard_notification(
        dashboard_sender, ["C", "C", ":", "", "", "", speed_cells[0], speed_cells[1]]
    )


def queue_cc_disabled_notification(dashboard_sender):
    queue_dashboard_notification(dashboard_sender, ["C", "C", ":", "", "", "O", "F", "F"])


def queue_aeb_toggle_notification(dashboard_sender, enabled: bool):
    if enabled:
        queue_dashboard_notification(dashboard_sender, ["A", "E", "B", ":", "", "", "O", "N"])
    else:
        queue_dashboard_notification(dashboard_sender, ["A", "E", "B", ":", "", "O", "F", "F"])


def format_brightness_cells(brightness_percent: int) -> list[str]:
    clamped = max(0, min(100, int(brightness_percent)))

    if clamped >= 100:
        return ["10", "0", "%"]

    return [str(clamped // 10), str(clamped % 10), "%"]


def queue_glow_notification(dashboard_sender, brightness_percent: int):
    glow_cells = format_brightness_cells(brightness_percent)
    queue_dashboard_notification(
        dashboard_sender, ["G", "L", "O", "W", ":", glow_cells[0], glow_cells[1], glow_cells[2]]
    )


def adjust_dashboard_brightness(state, dashboard_sender, delta_percent: int):
    current = int(state.get("dashboard_brightness_percent", DASHBOARD_BRIGHTNESS_PERCENT_DEFAULT))
    updated = max(0, min(100, current + int(delta_percent)))
    state["dashboard_brightness_percent"] = updated
    print(f"Dashboard brightness -> {updated}%")
    queue_glow_notification(dashboard_sender, updated)


def cancel_cruise_control(state, metrics, dashboard_sender = None, reason: str | None = None):
    if not state["cc_active"]:
        return

    state["cc_active"] = False
    metrics.cruise_ignore_throttle_until_release = False
    metrics.pid_integral_error = 0.0
    metrics.pid_previous_error = 0.0
    metrics.pid_output = 0.0

    if reason:
        print(reason)

    queue_cc_disabled_notification(dashboard_sender)


def handle_manual_throttle_override(state, metrics, dashboard_sender = None):
    if not state["cc_active"]:
        return

    if metrics.cruise_ignore_throttle_until_release:
        if state["throttle"] <= 0.05:
            metrics.cruise_ignore_throttle_until_release = False
        return

    if state["throttle"] > 0.05:
        cancel_cruise_control(
            state, metrics, dashboard_sender, "Cruise Control cancelled by throttle input."
        )


def set_turn_signal_mode(state, metrics, mode: str):
    previous_mode = state["turn_signal_mode"]
    state["turn_signal_mode"] = mode
    metrics.turn_signal_blink_on = mode != "off"
    metrics.turn_signal_last_toggle_time = time.time()

    if previous_mode != mode:
        print(f"Turn signal mode -> {mode}")

    update_turn_signal_outputs(state, metrics)


def toggle_turn_signal(state, metrics, mode: str):
    if state["turn_signal_mode"] == mode:
        set_turn_signal_mode(state, metrics, "off")
    else:
        set_turn_signal_mode(state, metrics, mode)


def update_turn_signal_outputs(state, metrics):
    mode = state["turn_signal_mode"]
    blink_on = metrics.turn_signal_blink_on and mode != "off"
    previous_left = state["turn_signal_left_visible"]
    previous_right = state["turn_signal_right_visible"]
    state["turn_signal_left_visible"] = blink_on and mode in ("left", "hazard")
    state["turn_signal_right_visible"] = blink_on and mode in ("right", "hazard")

    if (
        previous_left != state["turn_signal_left_visible"]
        or previous_right != state["turn_signal_right_visible"]
    ):
        print(
            "Turn signal visible -> "
            f"L={state['turn_signal_left_visible']} "
            f"R={state['turn_signal_right_visible']}"
        )


def update_turn_signal_blink(state, metrics):
    if state["turn_signal_mode"] == "off":
        state["turn_signal_left_visible"] = False
        state["turn_signal_right_visible"] = False
        return

    current_time = time.time()

    if current_time - metrics.turn_signal_last_toggle_time >= TURN_SIGNAL_BLINK_INTERVAL_SEC:
        metrics.turn_signal_blink_on = not metrics.turn_signal_blink_on
        metrics.turn_signal_last_toggle_time = current_time

    update_turn_signal_outputs(state, metrics)


def get_dashboard_alert(state) -> str:
    if state["direction_arrow"] == "STOP_WARNING":
        return "STOP"

    if state["direction_arrow"] == "BLOCKED":
        return "STOP"

    if state["direction_arrow"] == "WARN_WARNING":
        return "WARN"

    stop_reason = state["stop_reason"]

    if stop_reason in ("blocked_path", "driveway_cut"):
        return "STOP"

    if stop_reason == "recovering_warn":
        return "WARN"

    return ""


def is_stop_brake_condition(state) -> bool:
    if state.get("lidar_override_active"):
        return False
    return (
        state["direction_arrow"] in ("STOP_WARNING", "BLOCKED")
        or float(state.get("lidar_front_dist", MAX_LIDAR_RANGE_M))
        < float(state.get("lidar_stop_threshold_m", FORWARD_OBSTACLE_STOP_DISTANCE_M))
        or state.get("stop_reason") in ("blocked_path", "aeb_stop")
    )


def get_cpu_temp():
    try:
        result = subprocess.run(
            ["vcgencmd", "measure_temp"], capture_output = True, text = True, check = True
        )
        temp_str = result.stdout.strip()
        return float(temp_str.split("=")[1].split("'")[0])
    except Exception:
        return 0.0


def create_photo_run_dir() -> Path:
    base_dir = Path(PHOTO_DIR)
    base_dir.mkdir(parents = True, exist_ok = True)
    day_prefix = datetime.datetime.now().strftime("%Y_%m_%d")
    existing_indices = []

    for child in base_dir.iterdir():
        if not child.is_dir():
            continue

        prefix = f"{day_prefix}_run_"

        if not child.name.startswith(prefix):
            continue

        suffix = child.name[len(prefix) :]

        if suffix.isdigit():
            existing_indices.append(int(suffix))

    next_index = (max(existing_indices) + 1) if existing_indices else 1
    run_dir = base_dir / f"{day_prefix}_run_{next_index}"
    run_dir.mkdir(parents = True, exist_ok = False)
    return run_dir


def cleanup_photo_run_dir() -> None:
    global current_photo_run_dir

    if current_photo_run_dir is None or not current_photo_run_dir.exists():
        return

    has_files = any(child.is_file() for child in current_photo_run_dir.iterdir())

    if not has_files:
        current_photo_run_dir.rmdir()
        print(f"Removed empty photo run folder: {current_photo_run_dir}")

    current_photo_run_dir = None


def take_photo(webcam_vision = None):
    global current_photo_run_dir

    if current_photo_run_dir is None:
        current_photo_run_dir = create_photo_run_dir()

    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = str(current_photo_run_dir / f"photo_{timestamp}.jpg")

    if webcam_vision:
        success, message = webcam_vision.save_current_frame(filename)

        if success:
            print(f"Photo captured from live Pi camera stream: {message}")
            return True

        print(f"Pi camera stream photo capture unavailable: {message}")
    else:
        print("Pi camera stream photo capture unavailable: no active camera stream")

    return False


def calculate_speed(state, metrics, dt):
    # Use elapsed time as well as wheel pulses. Equal pulse counts over different time intervals
    # imply different speeds.
    current_time = time.time()
    time_since_last_raw_speed_calc = current_time - metrics.previous_speed_calculation_time

    if time_since_last_raw_speed_calc >= 0.1:
        pulses_in_interval = metrics.pulse_count - metrics.previous_pulse_count

        if pulses_in_interval > 0:
            pulses_per_second = pulses_in_interval / time_since_last_raw_speed_calc
            revs_per_second = pulses_per_second / PULSES_PER_REVOLUTION
            speed_cm_per_sec = revs_per_second * WHEEL_CIRCUMFERENCE_CM
            metrics.current_raw_mph = speed_cm_per_sec * CM_PER_SEC_TO_MPH
        else:
            metrics.current_raw_mph = 0.0

        metrics.previous_pulse_count = metrics.pulse_count
        metrics.previous_speed_calculation_time = current_time

    if abs(state["current_motor_pwm"]) < 0.01 and metrics.current_raw_mph < 0.2:
        metrics.smoothed_speed_mph = 0.0
    elif metrics.smoothed_speed_mph == 0.0:
        metrics.smoothed_speed_mph = metrics.current_raw_mph
    else:
        metrics.smoothed_speed_mph = (
            SPEED_SMOOTHING_ALPHA * metrics.current_raw_mph
            + (1.0 - SPEED_SMOOTHING_ALPHA) * metrics.smoothed_speed_mph
        )

    if metrics.smoothed_speed_mph > metrics.max_speed_recall:
        metrics.max_speed_recall = metrics.smoothed_speed_mph

    metrics.total_distance_cm += (metrics.smoothed_speed_mph / CM_PER_SEC_TO_MPH) * dt


def apply_autonomous_controls(state, metrics, hardware, webcam_vision, lidar_scan):
    # The requested steering and throttle are inputs to the control decision, not direct
    # statements about what the wheels actually did.
    camera_analysis = {
        "heading_bias": 0.0,
        "confidence": 0.0,
        "left_edge_found": False,
        "right_edge_found": False,
        "corridor_width_px": 0.0,
        "driveway_cut_hint": False,
        "method": "none",
    }
    model_frame_is_stale = True

    if webcam_vision:
        camera_analysis, last_frame_time = webcam_vision.get_analysis()
        model_frame_is_stale = time.time() - last_frame_time > 0.75

        if model_frame_is_stale:
            camera_analysis["heading_bias"] = 0.0
            camera_analysis["confidence"] = 0.0
            camera_analysis["left_edge_found"] = False
            camera_analysis["right_edge_found"] = False
            camera_analysis["corridor_width_px"] = 0.0
            camera_analysis["method"] = "stale_model_frame"

    state["camera_steering_bias"] = camera_analysis["heading_bias"]
    state["camera_confidence"] = camera_analysis["confidence"]
    state["camera_left_edge_found"] = camera_analysis["left_edge_found"]
    state["camera_right_edge_found"] = camera_analysis["right_edge_found"]
    state["camera_corridor_width_px"] = camera_analysis["corridor_width_px"]
    state["stop_reason"] = ""
    state["lidar_override_active"] = False
    state["lidar_override_side"] = ""

    state["lidar_best_heading_deg"] = 0.0
    state["lidar_heading_confidence"] = 0.0
    state["lidar_forward_clearance_m"] = state["lidar_front_dist"]

    lidar_front_dist = float(state.get("lidar_front_dist", MAX_LIDAR_RANGE_M))

    if state["direction_arrow"] == "BLOCKED" or lidar_front_dist < LIDAR_OVERRIDE_EMERGENCY_STOP_M:
        apply_hard_stop_state(state, "blocked_path")
        return 0.0, True

    if (
        state["direction_arrow"] in ("STOP_WARNING", "WARN_WARNING")
        or lidar_front_dist < state["lidar_warn_threshold_m"]
    ):
        override_side = pick_lidar_override_side(state, lidar_scan)

        if override_side is None:
            apply_hard_stop_state(state, "blocked_path")
            return 0.0, True

        steer_sign = 1.0 if override_side == "right" else -1.0
        lidar_steer_deg = (STEERING_SERVO_ACTUATION_RANGE_DEG / 2.0) + (
            steer_sign * LIDAR_OVERRIDE_STEER_DEG
        )
        state["steering_servo_deg"] = clamp_servo_degrees(lidar_steer_deg)
        state["steer"] = steering_degrees_to_normalized(state["steering_servo_deg"])
        state["target_heading_deg"] = state["steer"] * MAX_TARGET_HEADING_DEG
        state["lidar_override_active"] = True
        state["lidar_override_side"] = override_side
        state["stop_reason"] = "lidar_override"
        return AUTONOMOUS_LIDAR_OVERRIDE_PWM, False

    camera_confidence = camera_analysis["confidence"]

    if webcam_vision is None or model_frame_is_stale or camera_confidence < LOW_CAMERA_CONFIDENCE:
        state["driveway_cut_suspected"] = False
        apply_hard_stop_state(
            state,
            "model_unavailable" if webcam_vision is None else "model_low_confidence",
        )
        return 0.0, True

    servo_degrees = clamp_servo_degrees(
        camera_analysis.get("steering_angle_deg", STEERING_SERVO_ACTUATION_RANGE_DEG / 2.0)
    )
    normalized_steer = steering_degrees_to_normalized(servo_degrees)
    target_heading_deg = normalized_steer * MAX_TARGET_HEADING_DEG
    metrics.last_confident_heading_deg = target_heading_deg
    target_heading_deg = max(
        -MAX_TARGET_HEADING_DEG, min(MAX_TARGET_HEADING_DEG, target_heading_deg)
    )

    state["steering_servo_deg"] = servo_degrees
    state["target_heading_deg"] = target_heading_deg
    state["steer"] = normalized_steer

    if abs(target_heading_deg) > 15.0:
        return AUTONOMOUS_TURN_PWM, False

    return AUTONOMOUS_CRUISE_PWM, False


def update_gpio(state, metrics, hardware, webcam_vision, lidar_scan, dt, dashboard_sender = None):
    current_time = time.time()
    desired_pwm_from_input = 0.0
    effective_brake_from_input = state["brake"]
    effective_brake_force = max(0.0, min(1.0, float(state.get("brake_force", 0.0))))

    if state["autonomous_mode"]:
        desired_pwm_from_input, effective_brake_from_input = apply_autonomous_controls(
            state, metrics, hardware, webcam_vision, lidar_scan
        )
        desired_pwm_from_input = max(0.0, min(AUTONOMOUS_CRUISE_PWM, desired_pwm_from_input))
        state["throttle"] = desired_pwm_from_input
        state["brake"] = effective_brake_from_input
        state["brake_force"] = 1.0 if effective_brake_from_input else 0.0
        effective_brake_force = state["brake_force"]
        cancel_cruise_control(state, metrics, dashboard_sender)
        metrics.pid_integral_error = 0.0
        metrics.pid_previous_error = 0.0
        metrics.pid_output = 0.0
    else:
        state["camera_steering_bias"] = 0.0
        state["camera_confidence"] = 0.0
        state["camera_left_edge_found"] = False
        state["camera_right_edge_found"] = False
        state["camera_corridor_width_px"] = 0.0
        state["target_heading_deg"] = 0.0
        state["lidar_best_heading_deg"] = 0.0
        state["lidar_heading_confidence"] = 0.0
        state["lidar_forward_clearance_m"] = state["lidar_front_dist"]
        state["driveway_cut_suspected"] = False
        state["stop_reason"] = ""
        state["lidar_override_active"] = False
        state["lidar_override_side"] = ""

        if state["gear_mode"] == "P":
            desired_pwm_from_input = 0.0
            effective_brake_from_input = True
            effective_brake_force = 1.0
            state["current_motor_pwm"] = 0.0
            metrics.pid_integral_error = 0.0
            metrics.pid_previous_error = 0.0
            metrics.pid_output = 0.0
        elif state["gear_mode"] == "N":
            desired_pwm_from_input = 0.0
            effective_brake_from_input = False
            effective_brake_force = 0.0
            state["current_motor_pwm"] = 0.0
            metrics.pid_integral_error = 0.0
            metrics.pid_previous_error = 0.0
            metrics.pid_output = 0.0
        elif state["gear_mode"] == "R":
            desired_pwm_from_input = -state["throttle"] if not effective_brake_from_input else 0.0
            metrics.pid_integral_error = 0.0
            metrics.pid_previous_error = 0.0
            metrics.pid_output = 0.0
        elif state["gear_mode"] == "D":
            if effective_brake_from_input:
                desired_pwm_from_input = 0.0
                cancel_cruise_control(state, metrics, dashboard_sender)
            elif state["cc_active"]:
                error = state["cc_target_speed"] - metrics.smoothed_speed_mph
                p_term = KP * error
                metrics.pid_integral_error += error * dt
                metrics.pid_integral_error = max(-10.0, min(10.0, metrics.pid_integral_error))
                i_term = KI * metrics.pid_integral_error
                d_term = KD * ((error - metrics.pid_previous_error) / dt) if dt > 0 else 0.0
                metrics.pid_previous_error = error
                metrics.pid_output = p_term + i_term + d_term
                desired_pwm_from_input = max(0.0, min(1.0, metrics.pid_output))
            else:
                desired_pwm_from_input = state["throttle"]
                metrics.pid_integral_error = 0.0
                metrics.pid_previous_error = 0.0
                metrics.pid_output = 0.0

    servo_degrees = clamp_servo_degrees(
        state.get("steering_servo_deg", float(STEERING_SERVO_ACTUATION_RANGE_DEG) / 2.0)
    )
    center_degrees = float(STEERING_SERVO_ACTUATION_RANGE_DEG) / 2.0

    if abs(servo_degrees - center_degrees) < (float(STEERING_SERVO_ACTUATION_RANGE_DEG) * 0.015):
        servo_degrees = center_degrees

    try:
        if getattr(hardware.steering_servo, "value", None) != servo_degrees:
            hardware.steering_servo.value = servo_degrees
    except Exception:
        hardware.steering_servo.value = servo_degrees

    effective_brake = effective_brake_from_input
    desired_pwm_final = desired_pwm_from_input
    current_brake_rate = BRAKE_RATE

    aeb_stop_active = (
        metrics.aeb_enabled and state["gear_mode"] != "R" and is_stop_brake_condition(state)
    )

    if aeb_stop_active:
        metrics.stop_warning_start_time = current_time
        effective_brake = True
        effective_brake_force = 1.0
        desired_pwm_final = 0.0
        current_brake_rate = AEB_BRAKE_RATE
        metrics.aeb_triggered = True
        state["throttle"] = 0.0

        if not state["stop_reason"]:
            state["stop_reason"] = "aeb_stop"

        cancel_cruise_control(state, metrics, dashboard_sender)
    else:
        metrics.stop_warning_start_time = 0.0
        metrics.aeb_triggered = False

    if state["gear_mode"] == "R":
        effective_brake_force = max(0.0, min(1.0, float(state.get("manual_brake_force", 0.0))))
        effective_brake = effective_brake_force > 0.1
        desired_pwm_final = desired_pwm_from_input
        current_brake_rate = BRAKE_RATE

    state["brake"] = effective_brake
    state["brake_force"] = effective_brake_force if effective_brake else 0.0

    full_hard_brake = effective_brake and effective_brake_force >= 0.95

    if full_hard_brake:
        state["current_motor_pwm"] = 0.0
    else:
        if effective_brake:
            rate_of_change = COASTING_RATE + (
                (current_brake_rate - COASTING_RATE) * effective_brake_force
            )
        elif abs(desired_pwm_final) > abs(state["current_motor_pwm"]):
            rate_of_change = ACCEL_RATE
        else:
            rate_of_change = COASTING_RATE
        state["current_motor_pwm"] = move_toward(
            state["current_motor_pwm"],
            desired_pwm_final,
            rate_of_change,
            dt,
        )

    pwm_val = max(0.0, min(1.0, abs(state["current_motor_pwm"])))
    left_pwm = max(0.0, min(1.0, pwm_val * LEFT_MOTOR_PWM_SCALE))
    right_pwm = max(0.0, min(1.0, pwm_val * RIGHT_MOTOR_PWM_SCALE))
    hardware.motor_left_fwd.value = 0
    hardware.motor_left_bwd.value = 0
    hardware.motor_right_fwd.value = 0
    hardware.motor_right_bwd.value = 0

    if full_hard_brake:
        # AT8236 brake mode: IN1=1 and IN2=1 clamps both motor outputs low.
        hardware.motor_left_fwd.value = 1.0
        hardware.motor_left_bwd.value = 1.0
        hardware.motor_right_fwd.value = 1.0
        hardware.motor_right_bwd.value = 1.0
    elif state["current_motor_pwm"] > 0.001:
        hardware.motor_right_fwd.value = right_pwm
        hardware.motor_left_bwd.value = left_pwm
    elif state["current_motor_pwm"] < -0.001:
        hardware.motor_right_bwd.value = right_pwm
        hardware.motor_left_fwd.value = left_pwm

    state["dashboard_throttle_percent"] = int(round(pwm_val * 100.0)) if not effective_brake else 0
    state["dashboard_brake_percent"] = (
        int(round(max(0.0, min(1.0, effective_brake_force)) * 100.0)) if effective_brake else 0
    )

    calculate_speed(state, metrics, dt)


def run(model_choice = None):
    print("RC Car Controller Starting...")
    state = create_state()
    metrics = Metrics()
    csv_file = None
    lidar_parser = None
    webcam_vision = None
    dashboard_sender = None

    def pulse_detected():
        metrics.pulse_count += 1
        metrics.last_pulse_time = time.time()

    hardware = Hardware(pulse_detected)

    pygame.init()
    pygame.joystick.init()

    if pygame.joystick.get_count() == 0:
        print("!!! WARNING: No joystick detected. Please connect a controller. !!!")
        sys.exit(1)

    joystick = pygame.joystick.Joystick(0)
    joystick.init()
    print(f"Initialized joystick: {joystick.get_name()}")
    print_controls()

    if DEBUG_CONTROLLER_INPUTS:
        print(
            f"Controller axis debug enabled. steer={STEERING_AXIS}, throttle={THROTTLE_AXIS}, brake={BRAKE_AXIS}"
        )

    lidar_parser = LidarParser(SERIAL_PORT, BAUD_RATE)

    if not lidar_parser.connect():
        print("Failed to connect to LiDAR. Running without LiDAR data.")
        lidar_parser = None

    webcam_vision = WebcamVisionProcessor(model_choice = model_choice)

    if not webcam_vision.start():
        webcam_vision = None

    csv_file, csv_writer = init_csv_logger(CSV_FILENAME, CSV_HEADERS)

    if ENABLE_HUB75_DASHBOARD_TELEMETRY:
        dashboard_sender = Hub75DashboardSender(
            transport = HUB75_DASHBOARD_TRANSPORT,
            baud_rate = HUB75_DASHBOARD_BAUD_RATE,
            send_interval_sec = HUB75_DASHBOARD_SEND_INTERVAL_SEC,
            serial_port = HUB75_DASHBOARD_SERIAL_PORT,
            udp_host = HUB75_DASHBOARD_HOST,
            udp_port = HUB75_DASHBOARD_UDP_PORT,
        )

        if HUB75_DASHBOARD_TRANSPORT == "udp":
            print(
                "Hub75 dashboard telemetry transport: UDP "
                f"({HUB75_DASHBOARD_HOST}:{HUB75_DASHBOARD_UDP_PORT})."
            )
            try:
                resolved = socket.gethostbyname(HUB75_DASHBOARD_HOST)
                print(f"Hub75 dashboard host resolves to {resolved}.")
            except OSError as exc:
                print(f"Hub75 dashboard host '{HUB75_DASHBOARD_HOST}' not yet resolvable: {exc}")
        else:
            print(
                "Hub75 dashboard telemetry transport: serial "
                f"({HUB75_DASHBOARD_SERIAL_PORT} @ {HUB75_DASHBOARD_BAUD_RATE})."
            )

        print(
            "Hub75 dashboard linked shutdown enabled "
            f"(idle exit {HUB75_DASHBOARD_IDLE_EXIT_SEC:.1f}s)."
        )

    # Create a clock that can pace successive frames. Its tick rate is a loop timing tool, not a
    # change to the display hardware's refresh setting.
    clock = pygame.time.Clock()
    last_update_time = time.time()
    last_log_time = time.time()

    try:
        while not shutdown_flag.is_set():
            current_loop_time = time.time()
            dt = current_loop_time - last_update_time
            last_update_time = current_loop_time

            # Remove pending input events from Pygame's queue. These are transitions since the
            # last drain; they are different from asking a joystick for its current axis position.
            for event in pygame.event.get():
                if DEBUG_CONTROLLER_INPUTS and event.type in (
                    pygame.JOYAXISMOTION,
                    pygame.JOYBUTTONDOWN,
                    pygame.JOYBUTTONUP,
                    pygame.JOYHATMOTION,
                ):
                    print_controller_telemetry(event)

                if event.type == pygame.QUIT:
                    state["event_quit_pressed"] = True
                    shutdown_flag.set()
                elif event.type == pygame.JOYAXISMOTION:
                    if event.axis == STEERING_AXIS:
                        raw_steer_val = event.value

                        if state["autonomous_mode"] and abs(raw_steer_val) > 0.1:
                            cancel_autonomous_mode(
                                state,
                                metrics,
                                "Autonomous driving cancelled by steering input.",
                                center = False,
                            )

                        if not state["autonomous_mode"]:
                            state["steer"] = 0.0 if abs(raw_steer_val) < 0.1 else raw_steer_val
                            state["steering_servo_deg"] = joystick_steer_to_servo_degrees(
                                state["steer"]
                            )
                    elif SHARED_TRIGGER_AXIS and event.axis == THROTTLE_AXIS:
                        state["throttle"], state["brake_force"] = split_shared_trigger_axis(
                            event.value
                        )
                        state["manual_brake_force"] = state["brake_force"]
                        state["brake"] = state["brake_force"] > 0.1

                        if state["throttle"] > 0.05 and state["autonomous_mode"]:
                            cancel_autonomous_mode(
                                state, metrics, "Autonomous driving cancelled by gas pedal."
                            )

                        handle_manual_throttle_override(state, metrics, dashboard_sender)

                        if state["brake"] and state["autonomous_mode"]:
                            cancel_autonomous_mode(
                                state, metrics, "Autonomous driving cancelled by brake."
                            )
                    elif event.axis == THROTTLE_AXIS:
                        state["throttle"] = normalize_trigger_axis(event.value)

                        if state["throttle"] > 0.05 and state["autonomous_mode"]:
                            cancel_autonomous_mode(
                                state, metrics, "Autonomous driving cancelled by gas pedal."
                            )

                        handle_manual_throttle_override(state, metrics, dashboard_sender)
                    elif not SHARED_TRIGGER_AXIS and event.axis == BRAKE_AXIS:
                        state["brake_force"] = normalize_trigger_axis(event.value)
                        state["manual_brake_force"] = state["brake_force"]
                        state["brake"] = state["brake_force"] > 0.1

                        if state["brake"] and state["autonomous_mode"]:
                            cancel_autonomous_mode(
                                state, metrics, "Autonomous driving cancelled by brake."
                            )
                    elif event.axis == DASHBOARD_PAGE_AXIS:
                        state["dashboard_page_axis_value"] = event.value
                elif event.type == pygame.JOYBUTTONDOWN:
                    if event.button in CRUISE_TOGGLE_BUTTONS:
                        try_toggle_cruise_control(state, metrics, dashboard_sender)
                    elif event.button == HAZARD_BUTTON:
                        toggle_turn_signal(state, metrics, "hazard")
                    elif event.button == SHIFT_DOWN_BUTTON:
                        current_index = GEARS.index(state["gear_mode"])
                        state["gear_mode"] = GEARS[max(current_index - 1, 0)]
                        state["event_shift_down"] = True
                        state["brake"] = False
                        state["brake_force"] = 0.0
                        state["manual_brake_force"] = 0.0
                        cancel_cruise_control(state, metrics, dashboard_sender)
                    elif event.button == SHIFT_UP_BUTTON:
                        current_index = GEARS.index(state["gear_mode"])
                        state["gear_mode"] = GEARS[min(current_index + 1, len(GEARS) - 1)]
                        state["event_shift_up"] = True
                        state["brake"] = False
                        state["brake_force"] = 0.0
                        state["manual_brake_force"] = 0.0
                        cancel_cruise_control(state, metrics, dashboard_sender)
                    elif event.button == AUTONOMY_TOGGLE_BUTTON:
                        if not state["autonomous_mode"] and webcam_vision is None:
                            print(
                                "Autonomous Driving not enabled: steering autonomy model is unavailable."
                            )
                            continue

                        state["autonomous_mode"] = not state["autonomous_mode"]

                        if state["autonomous_mode"]:
                            print("Autonomous Driving ENABLED.")
                            state["gear_mode"] = "D"
                            cancel_cruise_control(state, metrics, dashboard_sender)
                            state["brake"] = False
                            state["brake_force"] = 0.0
                            state["manual_brake_force"] = 0.0
                            metrics.driveway_cut_candidate_since = 0.0
                        else:
                            print("Autonomous Driving DISABLED.")
                            state["throttle"] = 0.0
                            center_steering(state)
                            state["current_motor_pwm"] = 0.0
                            state["brake_force"] = 0.0
                            state["manual_brake_force"] = 0.0
                            metrics.driveway_cut_candidate_since = 0.0
                    elif event.button == AEB_TOGGLE_BUTTON:
                        metrics.aeb_enabled = not metrics.aeb_enabled
                        print(
                            f"Automatic Emergency Braking (AEB): {'ENABLED' if metrics.aeb_enabled else 'DISABLED'}"
                        )
                        queue_aeb_toggle_notification(dashboard_sender, metrics.aeb_enabled)
                    elif event.button == PHOTO_BUTTON:
                        take_photo(webcam_vision)
                    elif event.button == QUIT_BUTTON:
                        state["event_quit_pressed"] = True
                        shutdown_flag.set()
                elif event.type == pygame.JOYHATMOTION:
                    hat_x, hat_y = event.value

                    if hat_x == -1:
                        toggle_turn_signal(state, metrics, "left")
                    elif hat_x == 1:
                        toggle_turn_signal(state, metrics, "right")

                    if hat_y == 1 and state["cc_active"]:
                        state["cc_target_speed"] = round(state["cc_target_speed"] + 0.1, 1)
                        state["event_cc_increase"] = True
                        queue_cc_adjust_notification(dashboard_sender, state["cc_target_speed"])
                    elif hat_y == -1 and state["cc_active"]:
                        state["cc_target_speed"] = round(
                            max(0.0, state["cc_target_speed"] - 0.1), 1
                        )
                        state["event_cc_decrease"] = True
                        queue_cc_adjust_notification(dashboard_sender, state["cc_target_speed"])
                    elif hat_y == 1:
                        adjust_dashboard_brightness(
                            state, dashboard_sender, DASHBOARD_BRIGHTNESS_STEP_PERCENT
                        )
                    elif hat_y == -1:
                        adjust_dashboard_brightness(
                            state, dashboard_sender, -DASHBOARD_BRIGHTNESS_STEP_PERCENT
                        )

            latest_scan = []

            if lidar_parser:
                lidar_parser.read_data()
                latest_scan = lidar_parser.get_latest_scan()
                obstacle_stop_threshold_m, obstacle_warn_threshold_m, hard_stop_threshold_m = (
                    get_speed_scaled_lidar_thresholds(metrics.smoothed_speed_mph)
                )
                direction, min_front, min_left, min_right, min_back = determine_turn_direction(
                    latest_scan,
                    front_clear_threshold_m = 0.8,
                    side_clear_threshold_m = 0.8,
                    reverse_clear_threshold_m = 0.5,
                    critical_front_stop_threshold_m = 0.3,
                    obstacle_stop_threshold_m = obstacle_stop_threshold_m,
                    obstacle_warn_threshold_m = obstacle_warn_threshold_m,
                )
                state["direction_arrow"] = direction
                state["lidar_front_dist"] = min_front
                state["lidar_left_dist"] = min_left
                state["lidar_right_dist"] = min_right
                state["lidar_back_dist"] = min_back
                state["lidar_stop_threshold_m"] = hard_stop_threshold_m
                state["lidar_warn_threshold_m"] = obstacle_warn_threshold_m
                state["num_lidar_points"] = len(latest_scan)
            else:
                state["direction_arrow"] = " "
                state["lidar_front_dist"] = MAX_LIDAR_RANGE_M
                state["lidar_left_dist"] = MAX_LIDAR_RANGE_M
                state["lidar_right_dist"] = MAX_LIDAR_RANGE_M
                state["lidar_back_dist"] = MAX_LIDAR_RANGE_M
                state["lidar_stop_threshold_m"] = FORWARD_OBSTACLE_STOP_DISTANCE_M
                state["lidar_warn_threshold_m"] = OBSTACLE_WARN_THRESHOLD_M
                state["num_lidar_points"] = 0

            update_gpio(state, metrics, hardware, webcam_vision, latest_scan, dt, dashboard_sender)
            update_turn_signal_blink(state, metrics)
            update_dashboard_page_selection(state, metrics)

            if current_loop_time - metrics.dashboard_cpu_temp_last_sample_time >= 1.0:
                metrics.dashboard_cpu_temp_c = get_cpu_temp()
                metrics.dashboard_cpu_temp_last_sample_time = current_loop_time

            camera_pixels = []

            if state["dashboard_page"] == 5 and webcam_vision is not None:
                camera_pixels = webcam_vision.get_dashboard_camera_pixels()

            if dashboard_sender is not None:
                dashboard_sent = dashboard_sender.send(
                    metrics.smoothed_speed_mph,
                    state["gear_mode"],
                    state["turn_signal_left_visible"],
                    state["turn_signal_right_visible"],
                    get_dashboard_alert(state),
                    state["dashboard_brightness_percent"],
                    dashboard_page = state["dashboard_page"],
                    dashboard_page_transition = metrics.dashboard_page_transition,
                    servo_deg = state["steering_servo_deg"],
                    throttle_percent = state["dashboard_throttle_percent"],
                    brake_percent = state["dashboard_brake_percent"],
                    drive_mode = get_dashboard_drive_mode(state),
                    lidar_points = format_lidar_dashboard_points(latest_scan),
                    model_choice = model_choice or "",
                    camera_confidence_percent = int(
                        round(max(0.0, min(1.0, state["camera_confidence"])) * 100.0)
                    ),
                    cpu_temp_c = metrics.dashboard_cpu_temp_c,
                    camera_pixels = camera_pixels,
                )
                if dashboard_sent:
                    metrics.dashboard_page_transition = ""

            if current_loop_time - last_log_time >= LOG_INTERVAL_SEC:
                log_data_to_csv(
                    csv_file,
                    csv_writer,
                    state,
                    metrics,
                    psutil.cpu_percent(interval = None),
                    psutil.virtual_memory().percent,
                    metrics.dashboard_cpu_temp_c,
                )
                last_log_time = current_loop_time

            clock.tick(60)

    except KeyboardInterrupt:
        state["event_quit_pressed"] = True
    finally:
        shutdown_flag.set()

        if state["event_quit_pressed"] and csv_writer:
            log_data_to_csv(
                csv_file,
                csv_writer,
                state,
                metrics,
                psutil.cpu_percent(interval = None),
                psutil.virtual_memory().percent,
                get_cpu_temp(),
            )

        if lidar_parser:
            lidar_parser.disconnect()

        if webcam_vision:
            webcam_vision.stop()

        if dashboard_sender:
            dashboard_sender.send_shutdown()
            dashboard_sender.close()

        hardware.cleanup()

        if csv_file:
            csv_file.close()

        cleanup_photo_run_dir()
        pygame.quit()
