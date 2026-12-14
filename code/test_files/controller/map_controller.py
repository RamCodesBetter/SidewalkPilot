#!/usr/bin/env python3
"""Interactive headless-safe pygame controller button/axis mapper for SidewalkPilot.

Works over SSH on Raspberry Pi 5 (no GUI window required) and on Mac/Linux.

Modes:
  1. Guided mode (default): prompts you button-by-button through every control
     (A, B, X, Y, LB, RB, View, Menu, Home, LSB, RSB, sticks, triggers, D-pad),
     records the exact pygame Button / Axis / Hat IDs, and outputs:
       - A tab-separated (TSV) table that pastes cleanly into Google Sheets / Excel
       - The matching `rc_car_app/config.py` constants block
  2. Live mode (`--live`): press any button, move any stick/trigger, or tap the
     D-pad and see its exact pygame ID immediately (noise-filtered).

Usage on Raspberry Pi 5:
  python3 ~/rc_car_code/code/test_files/controller/map_controller.py
  python3 ~/rc_car_code/code/test_files/controller/map_controller.py --live
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import select
import sys
import time
from typing import Any

# Allow joystick events cleanly without an X11/Wayland GUI window (SSH-safe).
os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS", "1")
os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

import pygame  # noqa: E402


# (label, kind, usage, implemented, config_key)
GUIDED_CONTROLS: list[tuple[str, str, str, str, str | None]] = [
    ("A", "button", "Autonomous Driving (Toggle)", "Yes", "AUTONOMY_TOGGLE_BUTTON"),
    ("B", "button", "Capture Photo", "Yes", "PHOTO_BUTTON"),
    ("X", "button", "Navigation Page / Advance / Start-Cancel", "Yes", "NAV_SELECT_BUTTON"),
    ("Y", "button", "Cruise Control (Toggle)", "Yes", "CRUISE_TOGGLE_BUTTONS"),
    ("LB", "button", "Shift Down PRND", "Yes", "SHIFT_DOWN_BUTTON"),
    ("RB", "button", "Shift Up PRND", "Yes", "SHIFT_UP_BUTTON"),
    ("View (-)", "button", "Hazard Lights", "Yes", "HAZARD_BUTTON"),
    ("Menu (+)", "button", "Auto Capture Run Photos (10 FPS)", "Yes", "AUTO_PHOTO_BUTTON"),
    ("Home (Screen)", "button", "Onboard OLED Screen Menu (Hold 3s) — Enter to skip if no event", "N/A", None),
    ("LSB (Left Stick Click)", "button", "Quit (Replaces Xbox Share)", "Yes", "QUIT_BUTTON"),
    ("RSB (Right Stick Click)", "button", "Enable/Disable AEB", "Yes", "AEB_TOGGLE_BUTTON"),
    ("LS X (Push Left/Right)", "axis", "Steer", "Yes", "STEERING_AXIS"),
    ("LS Y (Push Up/Down)", "axis", "", "N/A", None),
    ("RS X (Push Left/Right)", "axis", "Move Left/Right Pages", "Yes", "DASHBOARD_PAGE_HORIZONTAL_AXIS"),
    ("RS Y (Push Up/Down)", "axis", "Move Up/Down Pages", "Yes", "DASHBOARD_PAGE_AXIS"),
    ("RT (Squeeze Right Trigger)", "axis", "Accelerator", "Yes", "THROTTLE_AXIS"),
    ("LT (Squeeze Left Trigger)", "axis", "Brake", "Yes", "BRAKE_AXIS"),
    ("DPAD Left", "hat", "Left Indicator / Nav Cursor / PIDF Tune -", "Yes", None),
    ("DPAD Down", "hat", "Decrease CC / Brightness - / Model / Nav / PIDF Row", "Yes", None),
    ("DPAD Up", "hat", "Increase CC / Brightness + / Model / Nav / PIDF Row", "Yes", None),
    ("DPAD Right", "hat", "Right Indicator / Nav Cursor / PIDF Tune +", "Yes", None),
]


def _stdin_line_nonblocking() -> str | None:
    """Return a stripped stdin line if Enter was pressed, else None."""
    if not sys.stdin or sys.stdin.closed:
        return None
    try:
        ready, _, _ = select.select([sys.stdin], [], [], 0.0)
    except (OSError, ValueError):
        return None
    if not ready:
        return None
    line = sys.stdin.readline()
    return line.strip() if line != "" else None


def _drain_events() -> None:
    pygame.event.pump()
    pygame.event.clear()


def _snapshot_axes(js: pygame.joystick.Joystick) -> list[float]:
    pygame.event.pump()
    return [float(js.get_axis(i)) for i in range(js.get_numaxes())]


def _wait_all_released(js: pygame.joystick.Joystick, rest_axes: list[float], timeout_s: float = 2.0) -> None:
    """Wait briefly until buttons/hats are released and moved axes settle back near rest."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        pygame.event.pump()
        any_btn = any(js.get_button(i) for i in range(js.get_numbuttons()))
        any_hat = any(js.get_hat(i) != (0, 0) for i in range(js.get_numhats()))
        any_axis = any(
            abs(float(js.get_axis(i)) - rest_axes[i]) > 0.35
            for i in range(min(len(rest_axes), js.get_numaxes()))
        )
        if not any_btn and not any_hat and not any_axis:
            break
        time.sleep(0.02)
    _drain_events()


def init_controller(index: int = 0) -> pygame.joystick.Joystick:
    pygame.init()
    pygame.joystick.init()
    count = pygame.joystick.get_count()
    if count == 0:
        print("No controller detected by pygame.")
        print("Check: (1) USB dongle plugged in or Bluetooth paired, (2) controller powered ON in PC/XInput mode.")
        sys.exit(1)
    if index >= count:
        print(f"Requested joystick index {index}, but only {count} detected.")
        sys.exit(1)
    js = pygame.joystick.Joystick(index)
    js.init()
    print(f"Connected: {js.get_name()}")
    print(f"  Axes: {js.get_numaxes()} | Buttons: {js.get_numbuttons()} | Hats: {js.get_numhats()}")
    return js


def run_live_mode(js: pygame.joystick.Joystick, axis_threshold: float = 0.55) -> None:
    """Print every button press, D-pad tap, and large axis movement cleanly."""
    print("\n--- LIVE CONTROLLER ID TESTER ---")
    print("Press any button, pull a trigger, move a stick, or tap the D-pad.")
    print("Press Ctrl+C to exit.\n")
    rest = _snapshot_axes(js)
    active_axes: set[int] = set()
    try:
        while True:
            for event in pygame.event.get():
                if event.type == pygame.JOYBUTTONDOWN:
                    print(f"  BUTTON  -> id = {event.button}")
                elif event.type == pygame.JOYHATMOTION:
                    if event.value != (0, 0):
                        print(f"  HAT     -> Hat {event.hat} {event.value}")
                elif event.type == pygame.JOYAXISMOTION:
                    ax = event.axis
                    val = float(event.value)
                    delta = abs(val - rest[ax]) if ax < len(rest) else abs(val)
                    if delta >= axis_threshold and ax not in active_axes:
                        active_axes.add(ax)
                        print(f"  AXIS    -> id = {ax}  (rest={rest[ax]:+.2f} -> val={val:+.2f})")
                    elif delta < axis_threshold * 0.5 and ax in active_axes:
                        active_axes.remove(ax)
            time.sleep(0.01)
    except KeyboardInterrupt:
        print("\nDone.")


def run_guided_mode(
    js: pygame.joystick.Joystick,
    controller_label: str,
    out_path: Path | None,
    axis_threshold: float = 0.55,
) -> None:
    """Walk through every control one by one and output a Sheets-ready TSV + config.py snippet."""
    print("\n--- GUIDED CONTROLLER MAPPER ---")
    print("Warmup: squeeze LT and RT once and release so Linux initializes trigger rest values.")
    input("Press Enter when ready (hands off sticks/triggers)... ")
    time.sleep(0.2)
    rest_axes = _snapshot_axes(js)
    print("Resting axes:", ", ".join(f"{i}:{v:+.2f}" for i, v in enumerate(rest_axes)))
    print("Tip: press Enter to skip a control (mark N/A), or type 'u' + Enter to redo the previous one.\n")

    results: list[dict[str, Any]] = []
    idx = 0
    try:
        while idx < len(GUIDED_CONTROLS):
            label, expected_kind, usage, implemented, cfg_key = GUIDED_CONTROLS[idx]
            _wait_all_released(js, rest_axes, timeout_s=1.5)
            print(f"[{idx + 1:2d}/{len(GUIDED_CONTROLS)}] {label} ({expected_kind}) -> ", end="", flush=True)

            captured: dict[str, Any] | None = None
            go_back = False

            while captured is None and not go_back:
                line = _stdin_line_nonblocking()
                if line is not None:
                    if line.lower() == "u":
                        if idx > 0:
                            results.pop()
                            idx -= 1
                            print("(undoing previous)")
                            go_back = True
                        else:
                            print("already at first item -> ", end="", flush=True)
                    else:
                        captured = {
                            "label": label,
                            "kind": expected_kind,
                            "raw_id": None,
                            "id_str": "N/A",
                            "usage": usage,
                            "implemented": "N/A",
                            "config_key": cfg_key,
                        }
                        print("SKIPPED (N/A)")
                    break

                for event in pygame.event.get():
                    if event.type == pygame.JOYBUTTONDOWN and expected_kind == "button":
                        captured = {
                            "label": label,
                            "kind": "button",
                            "raw_id": int(event.button),
                            "id_str": str(int(event.button)),
                            "usage": usage,
                            "implemented": implemented,
                            "config_key": cfg_key,
                        }
                        print(f"Button {event.button}")
                        break
                    if event.type == pygame.JOYHATMOTION and expected_kind == "hat":
                        if event.value != (0, 0):
                            captured = {
                                "label": label,
                                "kind": "hat",
                                "raw_id": (int(event.hat), tuple(event.value)),
                                "id_str": f"Hat {event.hat} ({event.value[0]}, {event.value[1]})",
                                "usage": usage,
                                "implemented": implemented,
                                "config_key": cfg_key,
                            }
                            print(captured["id_str"])
                            break
                    if event.type == pygame.JOYAXISMOTION and expected_kind == "axis":
                        ax = int(event.axis)
                        val = float(event.value)
                        base = rest_axes[ax] if ax < len(rest_axes) else 0.0
                        if abs(val - base) >= axis_threshold:
                            # Sample briefly to catch full swing polarity/range
                            peak = val
                            t_end = time.monotonic() + 0.18
                            while time.monotonic() < t_end:
                                pygame.event.pump()
                                cur = float(js.get_axis(ax))
                                if abs(cur - base) > abs(peak - base):
                                    peak = cur
                                time.sleep(0.01)
                            captured = {
                                "label": label,
                                "kind": "axis",
                                "raw_id": ax,
                                "id_str": f"-1.0 - 1.0 ({ax})",
                                "usage": usage,
                                "implemented": implemented,
                                "config_key": cfg_key,
                                "rest": round(base, 2),
                                "peak": round(peak, 2),
                            }
                            print(f"Axis {ax} (rest={base:+.2f}, peak={peak:+.2f})")
                            break
                time.sleep(0.01)

            if go_back:
                continue
            assert captured is not None
            results.append(captured)
            idx += 1
    except KeyboardInterrupt:
        print("\nInterrupted early — printing controls captured so far.")

    # Build Google-Sheets-ready TSV (tabs separate columns cleanly on paste!)
    header = f"{controller_label} Button/Axis\tButton/Axis Id\tUsage\tImplemented"
    tsv_lines = [header]
    for r in results:
        tsv_lines.append(f"{r['label']}\t{r['id_str']}\t{r['usage']}\t{r['implemented']}")
    tsv_text = "\n".join(tsv_lines) + "\n"

    print("\n================ GOOGLE SHEETS / EXCEL TSV (COPY & PASTE) ================")
    print(tsv_text, end="")
    print("==========================================================================")

    print("\n================ rc_car_app/config.py CONSTANTS ================")
    for r in results:
        key = r["config_key"]
        if not key or r["raw_id"] is None:
            continue
        if key == "CRUISE_TOGGLE_BUTTONS":
            print(f"{key} = ({r['raw_id']},)")
        else:
            print(f"{key} = {r['raw_id']}")
    print("================================================================")

    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(tsv_text, encoding="utf-8")
        print(f"\nSaved TSV -> {out_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Free-press mode: click any button/axis to print its ID")
    parser.add_argument("--index", type=int, default=0, help="Pygame joystick index (default: 0)")
    parser.add_argument("--name", default="Manba One", help="Controller label used in the output table header")
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("/tmp/manba_one_controls.tsv"),
        help="Path to save the tab-separated table (default: /tmp/manba_one_controls.tsv)",
    )
    parser.add_argument("--axis-threshold", type=float, default=0.55, help="Axis movement threshold to register")
    args = parser.parse_args()

    js = init_controller(args.index)
    try:
        if args.live:
            run_live_mode(js, axis_threshold=args.axis_threshold)
        else:
            run_guided_mode(js, controller_label=args.name, out_path=args.out, axis_threshold=args.axis_threshold)
    finally:
        js.quit()
        pygame.joystick.quit()
        pygame.quit()


if __name__ == "__main__":
    main()
