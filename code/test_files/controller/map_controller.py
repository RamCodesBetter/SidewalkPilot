#!/usr/bin/env python3
"""Interactive headless-safe pygame controller button/axis/macro mapper for SidewalkPilot.

Works over SSH on Raspberry Pi 5 (no GUI window required) and on Mac/Linux.

Modes:
  1. Guided mode (default): prompts you one-by-one through every button, stick,
     trigger, D-pad direction, AND back paddles M1-M4 (capturing fast multi-button
     macros/combos with millisecond timing!), then outputs:
       - A tab-separated (TSV) table that pastes cleanly into Google Sheets / Excel
       - The matching `rc_car_app/config.py` constants & M1-M4 combo signatures
  2. Live mode (`--live`): press any button, pull a trigger, move a stick, tap the
     D-pad, or press M1-M4 and see exact pygame IDs + burst combo timing cleanly.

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
# kind: "button" | "axis" | "hat" | "combo"
GUIDED_CONTROLS: list[tuple[str, str, str, str, str | None]] = [
    ("A", "button", "Autonomous Driving (Toggle)", "Yes", "AUTONOMY_TOGGLE_BUTTON"),
    ("B", "button", "Capture Photo", "Yes", "PHOTO_BUTTON"),
    ("X", "button", "Navigation Page / Advance / Start-Cancel", "Yes", "NAV_SELECT_BUTTON"),
    ("Y", "button", "Cruise Control (Toggle)", "Yes", "CRUISE_TOGGLE_BUTTONS"),
    ("LB", "button", "Shift Down PRND", "Yes", "SHIFT_DOWN_BUTTON"),
    ("RB", "button", "Shift Up PRND", "Yes", "SHIFT_UP_BUTTON"),
    ("View (-)", "button", "Hazard Lights", "Yes", "HAZARD_BUTTON"),
    ("Menu (+)", "button", "Auto Capture Run Photos (10 FPS)", "Yes", "AUTO_PHOTO_BUTTON"),
    ("Home (Screen)", "button", "Quit / Screen Menu (Hold 3s)", "Yes", None),
    ("LSB (Left Stick Click)", "button", "Quit (Optional)", "N/A", "QUIT_BUTTON"),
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
    ("M1 (Top-Left Paddle)", "combo", "Custom Macro / Combo", "Yes", None),
    ("M2 (Bottom-Left Paddle)", "combo", "Custom Macro / Combo", "Yes", None),
    ("M3 (Top-Right Paddle)", "combo", "Custom Macro / Combo", "Yes", None),
    ("M4 (Bottom-Right Paddle)", "combo", "Custom Macro / Combo", "Yes", None),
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


def _wait_all_settled(
    js: pygame.joystick.Joystick,
    rest_axes: list[float],
    settle_sec: float = 0.25,
    timeout_s: float = 4.0,
) -> None:
    """Wait until all buttons/hats are released AND all axes stay near rest for `settle_sec`.

    Prevents thumbstick snap-back bounce from falsely triggering the next prompt.
    """
    deadline = time.monotonic() + timeout_s
    quiet_since: float | None = None
    while time.monotonic() < deadline:
        pygame.event.pump()
        any_btn = any(js.get_button(i) for i in range(js.get_numbuttons()))
        any_hat = any(js.get_hat(i) != (0, 0) for i in range(js.get_numhats()))
        any_axis = any(
            abs(float(js.get_axis(i)) - rest_axes[i]) > 0.18
            for i in range(min(len(rest_axes), js.get_numaxes()))
        )
        now = time.monotonic()
        if not any_btn and not any_hat and not any_axis:
            if quiet_since is None:
                quiet_since = now
            elif now - quiet_since >= settle_sec:
                break
        else:
            quiet_since = None
        time.sleep(0.01)
    _drain_events()


def _capture_dominant_axis(
    js: pygame.joystick.Joystick,
    rest_axes: list[float],
    trigger_threshold: float,
    sample_window_s: float = 0.25,
) -> tuple[int, float, float] | None:
    """Detect an axis move and return (axis_id, rest_val, peak_val) for the DOMINANT axis.

    Once any axis crosses `trigger_threshold` from its rest baseline, samples all axes
    for `sample_window_s` and picks the axis with the largest peak deviation so slight
    diagonal stick bumps never steal the capture.
    """
    n_axes = min(len(rest_axes), js.get_numaxes())
    triggered = False
    for i in range(n_axes):
        if abs(float(js.get_axis(i)) - rest_axes[i]) >= trigger_threshold:
            triggered = True
            break
    if not triggered:
        return None

    best_delta = [0.0] * n_axes
    best_peak = list(rest_axes[:n_axes])
    t_end = time.monotonic() + sample_window_s
    while time.monotonic() < t_end:
        pygame.event.pump()
        for i in range(n_axes):
            val = float(js.get_axis(i))
            delta = abs(val - rest_axes[i])
            if delta > best_delta[i]:
                best_delta[i] = delta
                best_peak[i] = val
        time.sleep(0.005)

    best_ax = max(range(n_axes), key=lambda i: best_delta[i])
    if best_delta[best_ax] < trigger_threshold:
        return None
    return best_ax, rest_axes[best_ax], best_peak[best_ax]


def _format_combo(
    events: list[tuple[int, float]],
    btn_names: dict[int, str],
) -> tuple[str, str]:
    """Format a captured button-down burst into (id_str, human_summary)."""
    t0 = events[0][1]
    ids = [b for b, _ in events]
    dts_ms = [int(round((t - t0) * 1000.0)) for _, t in events]
    names = [btn_names.get(b, f"B{b}") for b in ids]
    span_ms = dts_ms[-1] if dts_ms else 0
    # Simultaneous chord if all presses arrive within 35 ms, else ordered sequence
    if len(ids) == 1:
        id_str = f"Button {ids[0]}"
        summary = f"{names[0]} (single btn {ids[0]})"
    else:
        kind = "chord" if span_ms <= 35 else "seq"
        sep = "+" if kind == "chord" else "->"
        id_str = f"Combo {sep.join(str(b) for b in ids)} ({sep.join(names)})"
        dt_list = ", ".join(f"+{d}ms" for d in dts_ms)
        summary = f"{sep.join(names)} ids={ids} ({kind}, span={span_ms}ms: {dt_list})"
    return id_str, summary


def _capture_combo_burst(
    first_btn: int,
    first_time: float,
    quiet_gap_s: float = 0.28,
    max_window_s: float = 1.2,
) -> list[tuple[int, float]]:
    """Collect all rapid JOYBUTTONDOWN events belonging to a macro/combo press."""
    events: list[tuple[int, float]] = [(int(first_btn), first_time)]
    last_time = first_time
    hard_deadline = first_time + max_window_s

    while True:
        now = time.monotonic()
        if now >= hard_deadline or (now - last_time) >= quiet_gap_s:
            break
        for ev in pygame.event.get():
            if ev.type == pygame.JOYBUTTONDOWN:
                t_ev = time.monotonic()
                events.append((int(ev.button), t_ev))
                last_time = t_ev
        time.sleep(0.002)
    return events


def init_controller(index: int = 0) -> pygame.joystick.Joystick:
    pygame.init()
    pygame.joystick.init()
    count = pygame.joystick.get_count()
    if count == 0:
        print("No controller detected by pygame.")
        print("Check: (1) USB dongle plugged in or Bluetooth paired, (2) controller powered ON.")
        sys.exit(1)
    if index >= count:
        print(f"Requested joystick index {index}, but only {count} detected.")
        sys.exit(1)
    js = pygame.joystick.Joystick(index)
    js.init()
    print(f"Connected: {js.get_name()}")
    print(f"  Axes: {js.get_numaxes()} | Buttons: {js.get_numbuttons()} | Hats: {js.get_numhats()}")
    return js


def run_live_mode(
    js: pygame.joystick.Joystick,
    axis_threshold: float = 0.65,
    combo_gap_ms: float = 160.0,
) -> None:
    """Print every button, D-pad tap, stick/trigger move, and fast M1-M4 button combos."""
    print("\n--- LIVE CONTROLLER ID & COMBO TESTER ---")
    print("Warmup: squeeze LT and RT once, then release (hands off sticks).")
    time.sleep(0.6)
    rest = _snapshot_axes(js)
    print("Resting axes:", ", ".join(f"{i}:{v:+.2f}" for i, v in enumerate(rest)))
    print("Press any button, M1-M4 paddle, trigger, stick, or D-pad. Ctrl+C to exit.\n")

    active_axes: set[int] = set()
    burst: list[tuple[int, float]] = []
    gap_s = combo_gap_ms / 1000.0
    release_thresh = min(0.25, axis_threshold * 0.4)

    try:
        while True:
            now = time.monotonic()
            for event in pygame.event.get():
                if event.type == pygame.JOYBUTTONDOWN:
                    t_ev = time.monotonic()
                    dt_str = f"+{int(round((t_ev - burst[-1][1]) * 1000)):3d}ms" if burst else "  0ms"
                    burst.append((int(event.button), t_ev))
                    print(f"  BUTTON  -> id = {event.button:2d}  ({dt_str})")
                elif event.type == pygame.JOYHATMOTION:
                    if event.value != (0, 0):
                        print(f"  HAT     -> Hat {event.hat} {event.value}")
                elif event.type == pygame.JOYAXISMOTION:
                    ax = int(event.axis)
                    if ax >= len(rest):
                        continue
                    val = float(event.value)
                    delta = abs(val - rest[ax])
                    if delta >= axis_threshold and ax not in active_axes:
                        active_axes.add(ax)
                        print(f"  AXIS    -> id = {ax}  (rest={rest[ax]:+.2f} -> val={val:+.2f})")
                    elif delta <= release_thresh and ax in active_axes:
                        active_axes.remove(ax)

            # Flush combo summary once a fast multi-button burst finishes
            if burst and (now - burst[-1][1]) >= gap_s:
                if len(burst) >= 2:
                    _, summary = _format_combo(burst, {})
                    print(f"  >>> FAST COMBO DETECTED: {summary}")
                burst.clear()
            time.sleep(0.002)
    except KeyboardInterrupt:
        print("\nDone.")


def run_guided_mode(
    js: pygame.joystick.Joystick,
    controller_label: str,
    out_path: Path | None,
    axis_threshold: float = 0.65,
) -> None:
    """Walk through every control (including M1-M4 combos) and output TSV + config snippet."""
    print("\n--- GUIDED CONTROLLER MAPPER (with M1-M4 Macro/Combo Detector) ---")
    print("Warmup: squeeze LT and RT once and release so Linux initializes trigger rest values.")
    input("Press Enter when ready (hands off sticks/triggers)... ")
    time.sleep(0.25)
    rest_axes = _snapshot_axes(js)
    print("Resting axes:", ", ".join(f"{i}:{v:+.2f}" for i, v in enumerate(rest_axes)))
    print("Tip: press Enter to skip a control (mark N/A), or type 'u' + Enter to redo the previous one.\n")

    results: list[dict[str, Any]] = []
    btn_names: dict[int, str] = {}
    idx = 0
    try:
        while idx < len(GUIDED_CONTROLS):
            label, expected_kind, usage, implemented, cfg_key = GUIDED_CONTROLS[idx]
            _wait_all_settled(js, rest_axes, settle_sec=0.25, timeout_s=4.0)
            print(f"[{idx + 1:2d}/{len(GUIDED_CONTROLS)}] {label} ({expected_kind}) -> ", end="", flush=True)

            captured: dict[str, Any] | None = None
            go_back = False

            while captured is None and not go_back:
                line = _stdin_line_nonblocking()
                if line is not None:
                    if line.lower() == "u":
                        if idx > 0:
                            prev = results.pop()
                            if prev["kind"] == "button" and prev["raw_id"] is not None:
                                btn_names.pop(int(prev["raw_id"]), None)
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

                if expected_kind == "axis":
                    # Drain event queue and use dominant-axis peak detector
                    pygame.event.pump()
                    pygame.event.clear()
                    hit = _capture_dominant_axis(js, rest_axes, trigger_threshold=axis_threshold)
                    if hit is not None:
                        ax, base, peak = hit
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
                    time.sleep(0.005)
                    continue

                for event in pygame.event.get():
                    if event.type == pygame.JOYBUTTONDOWN and expected_kind == "button":
                        btn_id = int(event.button)
                        short_label = label.split(" ")[0]
                        btn_names[btn_id] = short_label
                        captured = {
                            "label": label,
                            "kind": "button",
                            "raw_id": btn_id,
                            "id_str": str(btn_id),
                            "usage": usage,
                            "implemented": implemented,
                            "config_key": cfg_key,
                        }
                        print(f"Button {btn_id}")
                        break
                    if event.type == pygame.JOYBUTTONDOWN and expected_kind == "combo":
                        burst = _capture_combo_burst(int(event.button), time.monotonic())
                        id_str, summary = _format_combo(burst, btn_names)
                        captured = {
                            "label": label,
                            "kind": "combo",
                            "raw_id": [b for b, _ in burst],
                            "id_str": id_str,
                            "usage": usage,
                            "implemented": implemented,
                            "config_key": cfg_key,
                            "combo_summary": summary,
                        }
                        print(summary)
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
                time.sleep(0.002)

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
    combos = [r for r in results if r["kind"] == "combo" and r["raw_id"] is not None]
    if combos:
        print("# Detected M1-M4 macro/combo signatures:")
        for c in combos:
            print(f"#   {c['label']}: {c['combo_summary']}")
    print("================================================================")

    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(tsv_text, encoding="utf-8")
        print(f"\nSaved TSV -> {out_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Free-press mode: click any button/axis/paddle to print IDs + combos")
    parser.add_argument("--index", type=int, default=0, help="Pygame joystick index (default: 0)")
    parser.add_argument("--name", default="Manba One", help="Controller label used in the output table header")
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("/tmp/manba_one_controls.tsv"),
        help="Path to save the tab-separated table (default: /tmp/manba_one_controls.tsv)",
    )
    parser.add_argument("--axis-threshold", type=float, default=0.65, help="Axis movement threshold to register")
    parser.add_argument("--combo-gap-ms", type=float, default=160.0, help="Live-mode max gap (ms) to group fast combos")
    args = parser.parse_args()

    js = init_controller(args.index)
    try:
        if args.live:
            run_live_mode(js, axis_threshold=args.axis_threshold, combo_gap_ms=args.combo_gap_ms)
        else:
            run_guided_mode(js, controller_label=args.name, out_path=args.out, axis_threshold=args.axis_threshold)
    finally:
        js.quit()
        pygame.joystick.quit()
        pygame.quit()


if __name__ == "__main__":
    main()
