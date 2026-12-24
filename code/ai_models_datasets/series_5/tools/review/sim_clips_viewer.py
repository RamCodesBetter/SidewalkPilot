#!/usr/bin/env python3
"""Simulate live Series 5 (5.Dq + Steps 1-4) across interruption clips and build an offline HTML viewer.

Outputs private rendered frames and standalone `index.html` outside the git repository
(default: `/Users/ramsabavat/Desktop/rc_car_media/reviews/rain-clips-20261224/`).
"""
from __future__ import annotations

import argparse
import collections
import csv
import datetime
import json
import math
import sys
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np

_REPO_ROOT = Path(__file__).resolve().parents[5]
_CONTROLLER_DIR = _REPO_ROOT / "code" / "controller" / "current"
if str(_CONTROLLER_DIR) not in sys.path:
    sys.path.insert(0, str(_CONTROLLER_DIR))

from rc_car_app.bev_path_planner import plan_bev_path  # noqa: E402
from rc_car_app.bev_projection import (  # noqa: E402
    BEV_INFLATED_MARGIN,
    BEV_OCCUPIED,
    BEV_SAFE_FREE,
    BEV_UNKNOWN,
    BEV_UNREACHABLE_FREE,
)
from rc_car_app.segmentation_decode import clean_sidewalk_mask_fast, decode_raw_mask_and_diff  # noqa: E402
from rc_car_app.series5_pipeline import DEFAULT_CAMERA_CALIBRATION_PATH, Series5LivePipeline  # noqa: E402


def _load_csv_interventions(csv_path: Path | None) -> list[dict[str, Any]]:
    if csv_path is None or not csv_path.is_file():
        return []
    events: list[dict[str, Any]] = []
    with csv_path.open("r", newline="") as f:
        for row in csv.DictReader(f):
            if row.get("Intervention (Event)") != "1":
                continue
            try:
                ts = datetime.datetime.strptime(row["Current Time"], "%Y-%m-%d %H:%M:%S")
            except Exception:
                continue
            payload = {}
            if row.get("Dashboard JSON Payload"):
                try:
                    payload = json.loads(row["Dashboard JSON Payload"])
                except Exception:
                    pass
            events.append({
                "ts": ts,
                "time_str": row["Current Time"],
                "t_prog_s": float(row.get("Time Since Program Started (s)") or 0.0),
                "cause": str(row.get("Intervention Cause") or "unknown"),
                "mode": str(row.get("Autonomous Throttle Mode") or "-"),
                "speed_mph": float(row.get("Current Speed (MPH)") or 0.0),
                "steer_deg": float(row.get("Steering Servo Deg") or 90.0),
                "yaw_dps": float(payload.get("yaw_rate_dps", 0.0)),
            })
    return events


def _match_clip_event(clip_name: str, events: list[dict[str, Any]]) -> dict[str, Any]:
    # clip_YYYYMMDD_HHMMSS.mp4
    stem = Path(clip_name).stem
    parts = stem.split("_")
    if len(parts) >= 3 and events:
        try:
            clip_ts = datetime.datetime.strptime(f"{parts[1]}_{parts[2]}", "%Y%m%d_%H%M%S")
            best = min(events, key=lambda e: abs((e["ts"] - clip_ts).total_seconds()))
            if abs((best["ts"] - clip_ts).total_seconds()) <= 4.0:
                return {
                    "cause": best["cause"],
                    "mode": best["mode"],
                    "speed_mph": round(best["speed_mph"], 2),
                    "logged_steer_deg": round(best["steer_deg"], 1),
                    "yaw_dps": round(best["yaw_dps"], 1),
                    "t_prog_s": round(best["t_prog_s"], 1),
                }
        except Exception:
            pass
    return {"cause": "unknown", "mode": "-", "speed_mph": 0.0, "logged_steer_deg": 90.0, "yaw_dps": 0.0, "t_prog_s": 0.0}


def _render_side_by_side(
    frame_bgr: np.ndarray,
    cleaned_mask: np.ndarray,
    bev: dict[str, Any],
    plan: dict[str, Any],
    control: dict[str, Any],
    pipe: Series5LivePipeline,
) -> np.ndarray:
    # Left panel: 640x360 camera overlay (blue mask + Step 3 green centerline + Step 4 yellow arc/target)
    cam_w, cam_h = 640, 360
    cam = cv2.resize(frame_bgr, (cam_w, cam_h), interpolation=cv2.INTER_LINEAR)
    mask_vis = cv2.resize(cleaned_mask, (cam_w, cam_h), interpolation=cv2.INTER_NEAREST)
    cam[mask_vis == 1] = (
        cam[mask_vis == 1].astype(np.float32) * 0.58 + np.array([255.0, 120.0, 20.0]) * 0.42
    ).astype(np.uint8)

    sx = cam_w / float(pipe.projector.image_w)
    sy = cam_h / float(pipe.projector.image_h)

    def _proj_pts(lats_arr: np.ndarray, fwds_arr: np.ndarray) -> list[tuple[int, int]]:
        u, v, ok = pipe.projector.project_ground_points(lats_arr, fwds_arr)
        return [(int(round(uu * sx)), int(round(vv * sy))) for uu, vv, o in zip(u, v, ok) if o]

    wps = plan.get("waypoints") or []
    if len(wps) >= 2:
        pts = _proj_pts(
            np.array([w["lateral_m"] for w in wps]),
            np.array([w["forward_m"] for w in wps]),
        )
        for a, b in zip(pts[:-1], pts[1:]):
            cv2.line(cam, a, b, (60, 255, 110), 2, cv2.LINE_AA)

    arc = control.get("predicted_arc_m") or []
    if len(arc) >= 2:
        pts_arc = _proj_pts(np.array([p[0] for p in arc]), np.array([p[1] for p in arc]))
        for a, b in zip(pts_arc[:-1], pts_arc[1:]):
            cv2.line(cam, a, b, (0, 225, 255), 2, cv2.LINE_AA)

    target = control.get("target")
    if target is not None:
        t_pts = _proj_pts(np.array([target["lateral_m"]]), np.array([target["forward_cam_m"]]))
        if t_pts:
            cv2.circle(cam, t_pts[0], 6, (0, 225, 255), -1, cv2.LINE_AA)
            cv2.circle(cam, t_pts[0], 6, (0, 0, 0), 1, cv2.LINE_AA)

    # Centerline tick at bottom of camera image for visual reference
    cv2.line(cam, (cam_w // 2, cam_h - 14), (cam_w // 2, cam_h), (255, 255, 255), 1)

    # Right panel: 360x360 Step 2 BEV (5-state) + Step 3 path + Step 4 lookahead
    bev_state = bev["bev_state"]
    gh, gw = bev_state.shape
    bev_img = np.zeros((gh, gw, 3), dtype=np.uint8)
    bev_img[bev_state == BEV_UNKNOWN] = (28, 30, 36)
    bev_img[bev_state == BEV_OCCUPIED] = (52, 56, 66)
    bev_img[bev_state == BEV_INFLATED_MARGIN] = (45, 130, 210)
    bev_img[bev_state == BEV_UNREACHABLE_FREE] = (140, 85, 45)
    bev_img[bev_state == BEV_SAFE_FREE] = (230, 145, 45)

    bev_sz = 360
    bev_vis = cv2.resize(bev_img, (bev_sz, bev_sz), interpolation=cv2.INTER_NEAREST)
    grid = pipe.projector.grid

    def _m2px(lat: float, fwd: float) -> tuple[int, int]:
        r, c = grid.metric_to_cell(lat, fwd)
        px = int(round((c + 0.5) * bev_sz / gw))
        py = int(round((r + 0.5) * bev_sz / gh))
        return px, py

    # Meter grid rings (1m..4m)
    for m in (1.0, 2.0, 3.0, 4.0):
        _, py = _m2px(0.0, m)
        cv2.line(bev_vis, (0, py), (bev_sz, py), (75, 80, 92), 1)
        cv2.putText(bev_vis, f"{int(m)}m", (4, max(12, py - 3)), cv2.FONT_HERSHEY_SIMPLEX, 0.35, (180, 185, 195), 1)
    cx, _ = _m2px(0.0, 0.0)
    cv2.line(bev_vis, (cx, 0), (cx, bev_sz), (75, 80, 92), 1)

    # Swept wheel edges + Step 3 centerline
    for edge in (plan.get("swept_left_m") or [], plan.get("swept_right_m") or []):
        if len(edge) >= 2:
            ep = [_m2px(p[0], p[1]) for p in edge]
            for a, b in zip(ep[:-1], ep[1:]):
                cv2.line(bev_vis, a, b, (170, 255, 190), 1, cv2.LINE_AA)
    if len(wps) >= 2:
        wp_px = [_m2px(w["lateral_m"], w["forward_m"]) for w in wps]
        for a, b in zip(wp_px[:-1], wp_px[1:]):
            cv2.line(bev_vis, a, b, (60, 255, 110), 2, cv2.LINE_AA)
    if len(arc) >= 2:
        ap = [_m2px(p[0], p[1]) for p in arc]
        for a, b in zip(ap[:-1], ap[1:]):
            cv2.line(bev_vis, a, b, (0, 225, 255), 2, cv2.LINE_AA)
    if target is not None:
        tx_px, ty_px = _m2px(target["lateral_m"], target["forward_cam_m"])
        cv2.circle(bev_vis, (tx_px, ty_px), 5, (0, 225, 255), -1, cv2.LINE_AA)

    # Car footprint marker at bottom center
    p_tl = _m2px(-0.0975, 0.05)
    p_br = _m2px(0.0975, -0.20)
    cv2.rectangle(bev_vis, p_tl, (p_br[0], min(bev_sz - 1, p_br[1])), (255, 255, 255), 2)

    return np.hstack([cam, bev_vis])


def _write_viewer_html(out_dir: Path, data: dict[str, Any]) -> None:
    html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>SidewalkPilot 5.Dq Rain Clips Simulation Viewer</title>
<style>
  :root {{ --bg:#0d1117; --card:#161b22; --bdr:#30363d; --txt:#e6edf3; --muted:#8b949e; --ok:#3fb950; --bad:#f85149; --warn:#d29922; --cyan:#39c5cf; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif; background:var(--bg); color:var(--txt); }}
  header {{ padding:12px 18px; border-bottom:1px solid var(--bdr); display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:10px; background:var(--card); }}
  header h1 {{ margin:0; font-size:17px; }}
  .summary {{ display:flex; flex-wrap:wrap; gap:8px; font-size:12px; }}
  .pill {{ padding:4px 9px; border-radius:999px; border:1px solid var(--bdr); background:#0d1117; }}
  .pill.ok {{ border-color:var(--ok); color:var(--ok); }}
  .pill.bad {{ border-color:var(--bad); color:var(--bad); }}
  .pill.cyan {{ border-color:var(--cyan); color:var(--cyan); }}
  .layout {{ display:grid; grid-template-columns:280px 1fr; height:calc(100vh - 58px); }}
  aside {{ border-right:1px solid var(--bdr); overflow-y:auto; padding:10px; background:#0f141b; }}
  .filters {{ display:flex; flex-wrap:wrap; gap:5px; margin-bottom:10px; }}
  .filters button {{ font-size:11px; padding:4px 8px; border-radius:6px; border:1px solid var(--bdr); background:var(--card); color:var(--txt); cursor:pointer; }}
  .filters button.active {{ border-color:var(--cyan); color:var(--cyan); background:#11232b; }}
  .clip-item {{ padding:8px 10px; border-radius:8px; border:1px solid transparent; margin-bottom:6px; cursor:pointer; background:var(--card); font-size:12px; }}
  .clip-item:hover {{ border-color:#484f58; }}
  .clip-item.selected {{ border-color:var(--cyan); background:#12242d; }}
  .clip-top {{ display:flex; justify-content:space-between; align-items:center; font-weight:600; }}
  .clip-sub {{ color:var(--muted); font-size:11px; margin-top:3px; display:flex; justify-content:space-between; }}
  .badge {{ padding:1px 6px; border-radius:4px; font-size:10px; font-weight:700; }}
  .b-ok {{ background:#132f1c; color:var(--ok); }}
  .b-bad {{ background:#341619; color:var(--bad); }}
  .b-mix {{ background:#33270f; color:var(--warn); }}
  main {{ overflow-y:auto; padding:16px 20px; }}
  .stage {{ background:var(--card); border:1px solid var(--bdr); border-radius:10px; padding:12px; max-width:1040px; }}
  .stage img {{ width:100%; height:auto; border-radius:6px; display:block; background:#000; }}
  .controls {{ display:flex; flex-wrap:wrap; align-items:center; gap:10px; margin-top:10px; }}
  .controls button {{ padding:6px 12px; border-radius:6px; border:1px solid var(--bdr); background:#21262d; color:var(--txt); cursor:pointer; font-size:12px; }}
  .controls button:hover {{ background:#30363d; }}
  .controls select {{ padding:5px 8px; border-radius:6px; border:1px solid var(--bdr); background:#21262d; color:var(--txt); font-size:12px; cursor:pointer; }}
  input[type=range] {{ flex:1; min-width:160px; }}
  .metrics {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(145px,1fr)); gap:8px; margin-top:12px; }}
  .mcard {{ background:#0d1117; border:1px solid var(--bdr); border-radius:8px; padding:8px 10px; }}
  .mcard .k {{ font-size:11px; color:var(--muted); }}
  .mcard .v {{ font-size:15px; font-weight:700; margin-top:2px; }}
  .reason-box {{ margin-top:10px; padding:8px 10px; border-radius:8px; font-size:12px; border:1px solid var(--bdr); background:#0d1117; }}
  .reason-box.bad {{ border-color:var(--bad); color:#ffa198; background:#231114; }}
  .reason-box.ok {{ border-color:var(--ok); color:#7ee787; background:#0f2116; }}
  .legend {{ margin-top:10px; font-size:11px; color:var(--muted); display:flex; flex-wrap:wrap; gap:14px; }}
  .breakdown {{ margin-top:14px; max-width:1040px; background:var(--card); border:1px solid var(--bdr); border-radius:10px; padding:12px; font-size:12px; }}
  .breakdown h3 {{ margin:0 0 8px 0; font-size:13px; }}
  .chips {{ display:flex; flex-wrap:wrap; gap:6px; }}
</style>
</head>
<body>
<header>
  <h1>5.Dq Rain Interruption Clips — Full Steps 1–4 Simulation</h1>
  <div class="summary" id="top-summary"></div>
</header>
<div class="layout">
  <aside>
    <div class="filters" id="filters"></div>
    <div id="clip-list"></div>
  </aside>
  <main>
    <div class="stage">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;gap:10px;flex-wrap:wrap;">
        <div id="clip-title" style="font-weight:700;font-size:14px;"></div>
        <div id="clip-csv" style="font-size:12px;color:var(--muted);"></div>
      </div>
      <img id="frame-img" alt="Simulated frame" />
      <div class="controls">
        <button id="btn-prev-clip">↑ Prev Clip</button>
        <button id="btn-next-clip">↓ Next Clip</button>
        <button id="btn-play">▶ Play</button>
        <select id="play-speed" title="Playback speed">
          <option value="0.25">0.25×</option>
          <option value="0.5">0.5×</option>
          <option value="1" selected>1×</option>
          <option value="1.5">1.5×</option>
          <option value="2">2×</option>
          <option value="4">4×</option>
        </select>
        <input id="scrubber" type="range" min="0" max="5" value="5" />
        <span id="frame-label" style="font-size:12px;min-width:110px;text-align:right;"></span>
      </div>
      <div id="reason-box" class="reason-box"></div>
      <div class="metrics" id="metrics"></div>
      <div class="legend">
        <span>🟦 Blue = Step 1 cleaned mask / BEV safe free</span>
        <span>🟧 Amber = 15.75 cm inflated safety margin</span>
        <span>🟩 Green = Step 3 centerline &amp; wheel edges</span>
        <span>🟨 Yellow = Step 4 Pure Pursuit arc &amp; L_d target</span>
        <span>Keys: ←/→ frame · ↑/↓ clip · Space play</span>
      </div>
    </div>
    <div class="breakdown">
      <h3>Aggregate Failure Breakdown (all simulated frames)</h3>
      <div class="chips" id="reason-chips"></div>
    </div>
  </main>
</div>
<script>
const DATA = {json.dumps(data)};
let filtered = DATA.clips.slice();
let clipIdx = 0;
let frameIdx = 0;
let playTimer = null;
let activeFilter = "all";

function clipStatus(c) {{
  const nVal = c.frames.filter(f => f.valid).length;
  if (nVal === c.frames.length) return "ok";
  if (nVal === 0) return "bad";
  return "mix";
}}

function renderTop() {{
  const s = DATA.summary;
  document.getElementById("top-summary").innerHTML = `
    <span class="pill cyan">Clips: ${{s.clip_count}} (${{s.frame_count}} frames)</span>
    <span class="pill ok">Valid: ${{s.valid_frames}} (${{s.valid_pct}}%)</span>
    <span class="pill bad">Invalid: ${{s.invalid_frames}}</span>
    <span class="pill">Mean Steer (valid): ${{s.mean_valid_steer_deg}}°</span>
    <span class="pill">Mean Edge Buf: ${{s.mean_valid_buf_m}} m</span>
  `;
  const rc = Object.entries(s.invalid_reasons).sort((a,b) => b[1]-a[1]);
  document.getElementById("reason-chips").innerHTML = rc.length
    ? rc.map(([k,v]) => `<span class="pill bad">${{k}}: <b>${{v}}</b></span>`).join("")
    : `<span class="pill ok">No invalid frames</span>`;
}}

function renderFilters() {{
  const defs = [
    ["all", "All"],
    ["has_invalid", "Has Invalid"],
    ["all_valid", "All Valid"],
    ["brake", "Cause: brake"],
    ["steer", "Cause: steer"],
    ["other", "Cause: a/gear/gas"],
  ];
  document.getElementById("filters").innerHTML = defs.map(([id, lbl]) =>
    `<button class="${{activeFilter===id?'active':''}}" onclick="setFilter('${{id}}')">${{lbl}}</button>`
  ).join("");
}}

window.setFilter = function(f) {{
  activeFilter = f;
  filtered = DATA.clips.filter(c => {{
    const st = clipStatus(c);
    if (f === "has_invalid") return st !== "ok";
    if (f === "all_valid") return st === "ok";
    if (f === "brake") return c.event.cause === "brake";
    if (f === "steer") return c.event.cause === "steer";
    if (f === "other") return !["brake","steer"].includes(c.event.cause);
    return true;
  }});
  clipIdx = 0;
  frameIdx = filtered.length ? filtered[0].frames.length - 1 : 0;
  renderFilters();
  renderList();
  renderStage();
}};

function renderList() {{
  const el = document.getElementById("clip-list");
  el.innerHTML = filtered.map((c, i) => {{
    const st = clipStatus(c);
    const nVal = c.frames.filter(f => f.valid).length;
    const cls = st === "ok" ? "b-ok" : (st === "bad" ? "b-bad" : "b-mix");
    const last = c.frames[c.frames.length - 1];
    return `<div class="clip-item ${{i===clipIdx?'selected':''}}" onclick="selectClip(${{i}})">
      <div class="clip-top">
        <span>${{c.name.replace('clip_20261224_','').replace('.mp4','')}}</span>
        <span class="badge ${{cls}}">${{nVal}}/${{c.frames.length}} ok</span>
      </div>
      <div class="clip-sub">
        <span>${{c.event.cause}} · ${{c.event.mode}} · ${{c.event.speed_mph}}mph</span>
        <span>${{last.valid ? (last.steer_deg.toFixed(0)+'°') : 'STOP'}}</span>
      </div>
    </div>`;
  }}).join("");
}}

window.selectClip = function(i) {{
  clipIdx = Math.max(0, Math.min(filtered.length - 1, i));
  frameIdx = filtered[clipIdx].frames.length - 1;
  renderList();
  renderStage();
}};

function renderStage() {{
  if (!filtered.length) {{
    document.getElementById("clip-title").textContent = "No clips match filter";
    return;
  }}
  const c = filtered[clipIdx];
  frameIdx = Math.max(0, Math.min(c.frames.length - 1, frameIdx));
  const f = c.frames[frameIdx];
  document.getElementById("clip-title").textContent = `${{c.name}} (${{clipIdx+1}}/${{filtered.length}})`;
  document.getElementById("clip-csv").textContent =
    `Takeover: ${{c.event.cause.toUpperCase()}} | Mode: ${{c.event.mode}} | Speed: ${{c.event.speed_mph}} mph | Logged steer: ${{c.event.logged_steer_deg}}° | IMU yaw: ${{c.event.yaw_dps}}°/s`;
  document.getElementById("frame-img").src = f.img;
  const scrub = document.getElementById("scrubber");
  scrub.max = c.frames.length - 1;
  scrub.value = frameIdx;
  document.getElementById("frame-label").textContent = `Frame ${{frameIdx+1}}/${{c.frames.length}} (t=${{f.t_rel_s.toFixed(2)}}s)`;

  const rb = document.getElementById("reason-box");
  rb.className = "reason-box " + (f.valid ? "ok" : "bad");
  rb.textContent = f.valid
    ? `VALID (${{f.planner_mode}}) — Pure Pursuit steering ${{f.steer_deg.toFixed(1)}}° (curv ${{f.curvature>=0?'+':''}}${{f.curvature.toFixed(2)}} /m)`
    : `STOP (${{f.planner_mode}}) — ${{f.invalid_reason}}`;

  document.getElementById("metrics").innerHTML = [
    ["Logical Steer", `${{f.steer_deg.toFixed(1)}}°`],
    ["Curvature κ", `${{f.curvature>=0?'+':''}}${{f.curvature.toFixed(2)}} /m`],
    ["Adaptive Throttle", `${{(f.throttle*100).toFixed(0)}}%`],
    ["Path Length", `${{f.path_length_m.toFixed(2)}} m`],
    ["Min Edge Buffer", `${{f.min_edge_buffer_m.toFixed(2)}} m`],
    ["Mean P(sidewalk)", `${{(f.mean_p_sidewalk*100).toFixed(1)}}%`],
  ].map(([k,v]) => `<div class="mcard"><div class="k">${{k}}</div><div class="v">${{v}}</div></div>`).join("");
}}

document.getElementById("scrubber").addEventListener("input", e => {{
  frameIdx = Number(e.target.value);
  renderStage();
}});
document.getElementById("btn-prev-clip").onclick = () => selectClip(clipIdx - 1);
document.getElementById("btn-next-clip").onclick = () => selectClip(clipIdx + 1);
const BASE_FRAME_MS = 350;
function startPlayTimer() {{
  if (playTimer) clearInterval(playTimer);
  const spd = Math.max(0.1, Number(document.getElementById("play-speed").value) || 1);
  const intervalMs = Math.max(40, Math.round(BASE_FRAME_MS / spd));
  playTimer = setInterval(() => {{
    const c = filtered[clipIdx];
    if (!c || !c.frames.length) return;
    frameIdx = (frameIdx + 1) % c.frames.length;
    renderStage();
  }}, intervalMs);
}}
document.getElementById("btn-play").onclick = () => {{
  if (playTimer) {{
    clearInterval(playTimer); playTimer = null;
    document.getElementById("btn-play").textContent = "▶ Play";
  }} else {{
    document.getElementById("btn-play").textContent = "⏸ Pause";
    startPlayTimer();
  }}
}};
document.getElementById("play-speed").addEventListener("change", () => {{
  if (playTimer) startPlayTimer();
}});
document.addEventListener("keydown", e => {{
  if (e.key === "ArrowLeft") {{ frameIdx = Math.max(0, frameIdx - 1); renderStage(); }}
  else if (e.key === "ArrowRight") {{ frameIdx = Math.min(filtered[clipIdx].frames.length - 1, frameIdx + 1); renderStage(); }}
  else if (e.key === "ArrowUp") {{ e.preventDefault(); selectClip(clipIdx - 1); }}
  else if (e.key === "ArrowDown") {{ e.preventDefault(); selectClip(clipIdx + 1); }}
  else if (e.key === " ") {{ e.preventDefault(); document.getElementById("btn-play").click(); }}
}});

renderTop();
renderFilters();
renderList();
renderStage();
</script>
</body>
</html>
"""
    (out_dir / "index.html").write_text(html, encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--clips-dir", type=Path, default=Path("/Users/ramsabavat/Desktop/rc_car_media/interruption_clips"))
    ap.add_argument("--glob", default="clip_20261224_13*.mp4")
    ap.add_argument("--csv", type=Path, default=Path("/Users/ramsabavat/Desktop/rc_car_media/logs/log_20261224_130658.csv"))
    ap.add_argument("--model", type=Path, default=_REPO_ROOT / "code" / "ai_models" / "SidewalkPilot-v5.Dq.onnx")
    ap.add_argument("--out-dir", type=Path, default=Path("/Users/ramsabavat/Desktop/rc_car_media/reviews/rain-clips-20261224"))
    ap.add_argument("--frames-per-clip", type=int, default=6)
    args = ap.parse_args()

    clips = sorted(args.clips_dir.glob(args.glob))
    if not clips:
        raise SystemExit(f"No clips matched {args.clips_dir}/{args.glob}")

    args.out_dir.mkdir(parents=True, exist_ok=True)
    frames_dir = args.out_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)

    events = _load_csv_interventions(args.csv)
    cal = json.loads(DEFAULT_CAMERA_CALIBRATION_PATH.read_text())
    pipe = Series5LivePipeline(args.model, calibration_path=DEFAULT_CAMERA_CALIBRATION_PATH)
    print(f"[sim] model={args.model.name} ({pipe.backend}) clips={len(clips)} frames/clip={args.frames_per_clip}", flush=True)

    t_start = time.perf_counter()
    clip_records: list[dict[str, Any]] = []
    reason_counter: collections.Counter[str] = collections.Counter()
    valid_steers: list[float] = []
    valid_bufs: list[float] = []
    total_frames = 0
    valid_frames = 0

    for ci, cp in enumerate(clips):
        cap = cv2.VideoCapture(str(cp))
        n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 18.0)
        idxs = sorted(set(np.linspace(0, max(0, n - 1), min(args.frames_per_clip, max(1, n)), dtype=int).tolist()))
        pipe.reset()
        frame_records: list[dict[str, Any]] = []

        for fi, fidx in enumerate(idxs):
            cap.set(cv2.CAP_PROP_POS_FRAMES, fidx)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            logits = pipe._infer_logits(frame)
            lh, lw = int(logits.shape[1]), int(logits.shape[2])
            raw, diff = decode_raw_mask_and_diff(logits, target_size=(lw, lh))
            cln = clean_sidewalk_mask_fast(raw, config=pipe._live_cleanup_config)
            bev = pipe.projector.project_step1_to_bev(cln, diff, p_is_logit_diff=True)
            plan = plan_bev_path(bev, cal, config=pipe.planner_config, live_minimal=False)
            dt_s = max(0.05, (idxs[fi] - idxs[fi - 1]) / fps) if fi > 0 else 0.055
            ctl = pipe.controller.compute(plan, dt_s=dt_s, apply_rate_limit=True)

            is_valid = bool(ctl["valid"]) and not bool(ctl["stop_requested"])
            reason = str(plan.get("invalid_reason") or ctl.get("stop_reason") or "")
            steer = float(ctl["steering"]["logical_deg"])
            curv = float(ctl["steering"]["curvature_inv_m"])
            thr = float(ctl["throttle"]["normalized_throttle"]) if is_valid else 0.0
            metrics = plan.get("metrics", {})
            buf = float(metrics.get("min_edge_buffer_m", 0.0) or 0.0)
            plen = float(metrics.get("path_length_m", 0.0) or 0.0)
            prob = float(metrics.get("mean_p_sidewalk", 0.0) or 0.0)

            total_frames += 1
            if is_valid:
                valid_frames += 1
                valid_steers.append(steer)
                valid_bufs.append(buf)
            else:
                short_r = reason.split("(")[0].strip() or "invalid"
                reason_counter[short_r] += 1

            vis = _render_side_by_side(frame, cln, bev, plan, ctl, pipe)
            rel_img = f"frames/{cp.stem}_f{fi:02d}.jpg"
            cv2.imwrite(str(args.out_dir / rel_img), vis, [int(cv2.IMWRITE_JPEG_QUALITY), 84])

            t_rel = (fidx - (n - 1)) / fps
            frame_records.append({
                "frame_idx": int(fidx),
                "t_rel_s": round(t_rel, 2),
                "img": rel_img,
                "valid": is_valid,
                "invalid_reason": reason,
                "planner_mode": str(plan.get("planner_mode", "invalid")),
                "steer_deg": round(steer, 2),
                "curvature": round(curv, 3),
                "throttle": round(thr, 3),
                "path_length_m": round(plen, 2),
                "min_edge_buffer_m": round(buf, 3),
                "mean_p_sidewalk": round(prob, 3),
            })

        cap.release()
        ev = _match_clip_event(cp.name, events)
        clip_records.append({"name": cp.name, "total_video_frames": n, "fps": round(fps, 1), "event": ev, "frames": frame_records})
        if (ci + 1) % 7 == 0 or (ci + 1) == len(clips):
            print(f"[sim] {ci + 1}/{len(clips)} clips done ({time.perf_counter() - t_start:.1f}s)", flush=True)

    summary = {
        "clip_count": len(clip_records),
        "frame_count": total_frames,
        "valid_frames": valid_frames,
        "invalid_frames": total_frames - valid_frames,
        "valid_pct": round(100.0 * valid_frames / max(1, total_frames), 1),
        "mean_valid_steer_deg": round(float(np.mean(valid_steers)), 1) if valid_steers else 90.0,
        "mean_valid_buf_m": round(float(np.mean(valid_bufs)), 2) if valid_bufs else 0.0,
        "invalid_reasons": dict(reason_counter),
    }
    manifest = {"summary": summary, "clips": clip_records}
    (args.out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    _write_viewer_html(args.out_dir, manifest)

    print("\n=== SIMULATION SUMMARY ===", flush=True)
    print(json.dumps(summary, indent=2), flush=True)
    print(f"Viewer ready: file://{args.out_dir / 'index.html'}", flush=True)


if __name__ == "__main__":
    main()
