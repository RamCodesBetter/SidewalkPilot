(() => {
  const manifest = window.STEP4_CONTROL_MANIFEST;
  if (!manifest || !manifest.frames || !manifest.frames.length) {
    document.body.innerHTML = '<p style="padding:20px">Missing Step 4 Control manifest.</p>';
    return;
  }

  const el = id => document.getElementById(id);
  const allFrames = manifest.frames;
  const grid = manifest.grid_spec;
  const cal = manifest.calibration;
  const baseCfg = manifest.controller_config;
  const gh = manifest.bev_size[1];
  const gw = manifest.bev_size[0];
  const imgW = cal.image_size[0];
  const imgH = cal.image_size[1];
  const wb = cal.vehicle.wheelbase_m || baseCfg.wheelbase_m || 0.230;
  const camOffDefault = cal.vehicle.camera_forward_from_rear_axle_m || 0.1975;

  // Locked Pi 5 SysId + IMU PIDF steering contract (from rc_car_app/config.py)
  const servoL = baseCfg.servo_left_limit_deg ?? 28.0;
  const servoC = baseCfg.servo_center_deg ?? 108.0;
  const servoR = baseCfg.servo_right_limit_deg ?? 176.0;
  const centerSnapDeg = baseCfg.center_snap_deg ?? 0.5;
  const yawPidMode = baseCfg.yaw_pid_mode ?? 'straight';
  const straightBandDeg = baseCfg.yaw_pid_straight_band_deg ?? 5.0;
  const steeringMapMode = baseCfg.steering_map_mode ?? 'equal_curvature';

  function logicalToPhysicalSteeringDeg(logicalDeg) {
    const val = clamp(Number(logicalDeg), 0, 180);
    const phys = val <= 90
      ? servoL + (val / 90) * (servoC - servoL)
      : servoC + ((val - 90) / 90) * (servoR - servoC);
    return clamp(phys, 0, 180);
  }

  function physicalToLogicalSteeringDeg(physDeg) {
    const p = Number(physDeg);
    if (p <= servoC) {
      const span = servoC - servoL;
      return clamp(span > 1e-9 ? ((p - servoL) / span) * 90 : 90, 0, 90);
    }
    const span = servoR - servoC;
    return clamp(span > 1e-9 ? 90 + ((p - servoC) / span) * 90 : 90, 90, 180);
  }

  function classifyPiHandoff(logicalDeg, effKappa) {
    const snappedLogicalDeg = Math.abs(logicalDeg - 90) < centerSnapDeg ? 90.0 : logicalDeg;
    const physicalServoDeg = logicalToPhysicalSteeringDeg(snappedLogicalDeg);
    const offset = Math.abs(snappedLogicalDeg - 90);
    let inStraightBand = false;
    let yawPidRegion = 'open_loop_pid_off';
    if (yawPidMode !== 'off') {
      if (offset <= straightBandDeg + 1e-9) {
        inStraightBand = true;
        yawPidRegion = offset < 1e-6 ? 'straight_hold_pidf_ks' : 'straight_band_nudge_held';
      } else {
        inStraightBand = false;
        yawPidRegion = 'open_loop_lcr_turn';
      }
    }
    return {
      snappedLogicalDeg,
      physicalServoDeg,
      inStraightBand,
      yawPidRegion,
      targetYaw1mpsDps: (effKappa * 180) / Math.PI,
    };
  }

  // Build exact camera projection helpers (R, t, K, dist) so dragging L_d projects live onto photo
  const K = cal.intrinsics.K;
  const fx = K[0][0], fy = K[1][1], cx = K[0][2], cy = K[1][2];
  const dist = cal.intrinsics.dist || [0, 0, 0, 0, 0];
  const k1 = dist[0] || 0, k2 = dist[1] || 0, p1 = dist[2] || 0, p2 = dist[3] || 0, k3 = dist[4] || 0;
  const R = manifest.camera_R;
  const tvec = cal.extrinsics.tvec;
  const r2MaxMono = manifest.r2_max_mono || 1.7;

  function projectGroundToPixel(latM, fwdM) {
    // Ground point = (latM, 0, fwdM)
    const xc = R[0][0] * latM + R[0][2] * fwdM + tvec[0];
    const yc = R[1][0] * latM + R[1][2] * fwdM + tvec[1];
    const zc = R[2][0] * latM + R[2][2] * fwdM + tvec[2];
    if (zc <= 0.05) return null;
    const xn = xc / zc;
    const yn = yc / zc;
    const r2 = xn * xn + yn * yn;
    if (r2 > r2MaxMono) return null;
    const radial = 1 + k1 * r2 + k2 * r2 * r2 + k3 * r2 * r2 * r2;
    const xd = xn * radial + 2 * p1 * xn * yn + p2 * (r2 + 2 * xn * xn);
    const yd = yn * radial + p1 * (r2 + 2 * yn * yn) + 2 * p2 * xn * yn;
    const u = fx * xd + cx;
    const v = fy * yd + cy;
    if (!Number.isFinite(u) || !Number.isFinite(v)) return null;
    if (u < 0 || u > imgW - 1 || v < 0 || v > imgH - 1) return null;
    return [u, v];
  }

  const STATE_COLORS = [
    [15, 23, 42, 255],
    [153, 27, 27, 255],
    [245, 158, 11, 255],
    [147, 51, 234, 255],
    [20, 184, 166, 255],
  ];

  const cache = new Map();
  const pending = new Map();
  let activeFilter = 'all';
  let filteredIndices = allFrames.map((_, i) => i);
  let filteredPos = 0;

  function clamp(v, lo, hi) { return v < lo ? lo : v > hi ? hi : v; }
  function linearRamp(v, loX, hiX, loY, hiY) {
    if (Math.abs(hiX - loX) <= 1e-9) return v >= hiX ? hiY : loY;
    const t = clamp((v - loX) / (hiX - loX), 0, 1);
    return loY + t * (hiY - loY);
  }

  function b64ToBytes(b64) {
    const bin = atob(b64);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  }

  async function gunzipBytes(bytes) {
    const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream('gzip'));
    return new Uint8Array(await new Response(stream).arrayBuffer());
  }

  window.__STEP4_FRAME_LOADED__ = async (idx, payload) => {
    const stateBytes = await gunzipBytes(b64ToBytes(payload.state_gzip_b64));
    const decoded = { state: stateBytes };
    cache.set(idx, decoded);
    const list = pending.get(idx) || [];
    pending.delete(idx);
    for (const fn of list) fn(decoded);
  };

  function loadFrame(globalIdx) {
    if (cache.has(globalIdx)) return Promise.resolve(cache.get(globalIdx));
    return new Promise(resolve => {
      const list = pending.get(globalIdx);
      if (list) { list.push(resolve); return; }
      pending.set(globalIdx, [resolve]);
      const s = document.createElement('script');
      s.src = allFrames[globalIdx].data_js;
      document.body.appendChild(s);
    });
  }

  function metricToCanvas(lat, fwd, cw, ch) {
    const x = ((lat + grid.lateral_half_m) / (2 * grid.lateral_half_m)) * cw;
    const y = ((grid.forward_max_m - fwd) / (grid.forward_max_m - grid.forward_min_m)) * ch;
    return [x, y];
  }

  // Exact JS mirror of step4_control.py for live interactive L_d / lock / throttle tuning
  function evaluateControlLive(frame) {
    const plan = frame.plan;
    const ldReq = Number(el('ld-slider').value) / 100.0;
    const maxLockDeg = Number(el('lock-slider').value);
    const tMode = document.querySelector('input[name="throttle-mode"]:checked').value;
    const camOff = plan.camera_forward_from_rear_axle_m || camOffDefault;

    if (!plan.valid || !plan.waypoints || !plan.waypoints.length) {
      const handoff = classifyPiHandoff(90.0, 0);
      return {
        valid: false,
        stop_requested: true,
        stop_reason: plan.invalid_reason || 'invalid_path',
        ldReq,
        target: null,
        steering: { curvature: 0, radius: null, wheelDeg: 0, wheelClamped: 0, saturated: false, norm: 0, logicalDeg: 90.0, ...handoff },
        throttle: { mode: tMode, norm: 0, pwm: 0, factors: { curvature: 0, clearance_buffer: 0, path_length: 0, confidence: 0, combined: 0 } },
        arcPts: [],
      };
    }

    const wps = plan.waypoints;
    const rSq = ldReq * ldReq;
    let best = null;
    for (let i = 0; i < wps.length - 1; i++) {
      const x0 = wps[i].lateral_m, y0 = wps[i].forward_from_rear_axle_m;
      const x1 = wps[i + 1].lateral_m, y1 = wps[i + 1].forward_from_rear_axle_m;
      const dx = x1 - x0, dy = y1 - y0;
      const a = dx * dx + dy * dy;
      if (a <= 1e-12) continue;
      const b = 2 * (x0 * dx + y0 * dy);
      const c = x0 * x0 + y0 * y0 - rSq;
      const disc = b * b - 4 * a * c;
      if (disc < 0) continue;
      const sd = Math.sqrt(Math.max(0, disc));
      for (const t of [(-b + sd) / (2 * a), (-b - sd) / (2 * a)]) {
        if (t >= 0 && t <= 1) {
          const hx = x0 + t * dx, hy = y0 + t * dy;
          if (hy > 0 && (!best || i > best.i || (i === best.i && t > best.t))) {
            best = { i, t, x: hx, yRear: hy, mode: 'circle_intersection' };
          }
        }
      }
    }
    if (!best) {
      const d0 = Math.hypot(wps[0].lateral_m, wps[0].forward_from_rear_axle_m);
      if (d0 >= ldReq) {
        best = { i: 0, t: 0, x: wps[0].lateral_m, yRear: wps[0].forward_from_rear_axle_m, mode: 'first_waypoint_fallback' };
      } else {
        const last = wps[wps.length - 1];
        best = { i: wps.length - 1, t: 1, x: last.lateral_m, yRear: last.forward_from_rear_axle_m, mode: 'end_waypoint_fallback' };
      }
    }

    const effLd = Math.max(0.10, Math.hypot(best.x, best.yRear));
    const kappaMax = Math.tan(maxLockDeg * Math.PI / 180) / wb;
    const kappa = (2 * best.x) / (effLd * effLd);
    const wheelDeg = Math.atan(wb * kappa) * 180 / Math.PI;
    let wheelClamped, saturated, norm, effKappa;
    if (steeringMapMode === 'equal_curvature') {
      const kappaClamped = clamp(kappa, -kappaMax, kappaMax);
      saturated = Math.abs(kappa) > kappaMax + 1e-6;
      norm = kappaMax > 1e-9 ? (kappaClamped / kappaMax) : 0;
      effKappa = norm * kappaMax;
      wheelClamped = Math.atan(wb * effKappa) * 180 / Math.PI;
    } else {
      wheelClamped = clamp(wheelDeg, -maxLockDeg, maxLockDeg);
      saturated = Math.abs(wheelDeg) > maxLockDeg + 1e-6;
      norm = wheelClamped / maxLockDeg;
      effKappa = Math.tan(wheelClamped * Math.PI / 180) / wb;
    }
    const logicalDeg = clamp(90 + norm * 90, 0, 180);
    const radius = Math.abs(effKappa) > 1e-4 ? (1.0 / Math.abs(effKappa)) : null;
    const handoff = classifyPiHandoff(logicalDeg, effKappa);

    // Deterministic throttle factors (exact match to step4_control.py)
    const mt = plan.metrics;
    const absK = Math.max(Math.abs(effKappa), Math.abs(mt.max_abs_curvature_inv_m || 0) * 0.7);
    const fCurv = linearRamp(absK, baseCfg.curv_full_speed_inv_m, baseCfg.curv_slow_inv_m, 1.0, baseCfg.curv_min_factor);
    const fClr = linearRamp(mt.min_edge_buffer_m || 0, baseCfg.buffer_slow_m, baseCfg.buffer_full_speed_m, baseCfg.buffer_min_factor, 1.0);
    const fLen = linearRamp(mt.path_length_m || 0, baseCfg.length_slow_m, baseCfg.length_full_speed_m, baseCfg.length_min_factor, 1.0);
    const fConf = linearRamp(mt.mean_p_sidewalk || 0, baseCfg.conf_slow, baseCfg.conf_full_speed, baseCfg.conf_min_factor, 1.0);
    const combined = fCurv * fClr * fLen * fConf;
    const normT = tMode === 'fixed_low'
      ? clamp(baseCfg.fixed_low_throttle, 0, 1)
      : clamp(baseCfg.max_cruise_throttle * combined, baseCfg.min_moving_throttle, baseCfg.max_cruise_throttle);
    const pwm = normT <= 0 ? 0 : baseCfg.motor_min_move_pwm + normT * (1 - baseCfg.motor_min_move_pwm);

    // Sample Ackermann predicted arc from rear axle (0, -camOff)
    const arcPts = [];
    const sMax = Math.min(effLd + 0.15, 2.5);
    const steps = 28;
    for (let k = 0; k <= steps; k++) {
      const s = (k / steps) * sMax;
      let lat, yRear;
      if (Math.abs(effKappa) < 1e-5) {
        lat = 0; yRear = s;
      } else {
        const Rrad = 1.0 / effKappa;
        const th = s * effKappa;
        lat = Rrad * (1 - Math.cos(th));
        yRear = Rrad * Math.sin(th);
      }
      const fwdCam = yRear - camOff;
      if (fwdCam >= 0) arcPts.push([lat, fwdCam]);
    }

    return {
      valid: true,
      stop_requested: false,
      stop_reason: null,
      ldReq,
      target: {
        mode: best.mode,
        lateral_m: best.x,
        forward_from_rear_axle_m: best.yRear,
        forward_cam_m: best.yRear - camOff,
        effLd,
      },
      steering: { curvature: effKappa, radius, wheelDeg, wheelClamped, saturated, norm, logicalDeg, ...handoff },
      throttle: {
        mode: tMode,
        norm: normT,
        pwm,
        factors: { curvature: fCurv, clearance_buffer: fClr, path_length: fLen, confidence: fConf, combined },
      },
      arcPts,
    };
  }

  function currentGlobalIdx() { return filteredIndices[filteredPos] ?? 0; }

  function getFilters() {
    return [
      { id: 'all', label: 'All', match: () => true },
      { id: 'valid', label: 'Valid', match: f => f.control.valid },
      { id: 'invalid', label: 'Stop', match: f => !f.control.valid },
      { id: 'open_loop', label: 'Open-loop (>5°)', match: f => f.control.valid && f.control.steering.yaw_pid_region === 'open_loop_lcr_turn' },
      { id: 'imu_band', label: 'In ±5° IMU band', match: f => f.control.valid && f.control.steering.in_yaw_straight_band },
      { id: 'slow', label: 'Slow (<0.75)', match: f => f.control.valid && f.control.throttle.normalized_throttle < 0.75 },
    ];
  }

  function buildFilterBar() {
    const bar = el('filter-bar');
    const defs = getFilters();
    bar.innerHTML = defs.map(d => {
      const n = allFrames.filter(d.match).length;
      return `<button class="filter-chip${d.id === activeFilter ? ' active' : ''}" data-filter="${d.id}">${d.label} (${n})</button>`;
    }).join('');
    bar.querySelectorAll('.filter-chip').forEach(btn => {
      btn.addEventListener('click', () => {
        const id = btn.dataset.filter;
        const def = defs.find(x => x.id === id);
        const matches = [];
        allFrames.forEach((f, i) => { if (def.match(f)) matches.push(i); });
        if (!matches.length) return;
        activeFilter = id;
        filteredIndices = matches;
        filteredPos = 0;
        buildFilterBar();
        showFilteredPos(0);
      });
    });
  }

  function renderBevData(decoded) {
    const canvas = el('canvas-bev-data');
    canvas.width = gw; canvas.height = gh;
    const ctx = canvas.getContext('2d');
    const imgData = ctx.createImageData(gw, gh);
    const out = imgData.data;
    for (let i = 0; i < gw * gh; i++) {
      const rgba = STATE_COLORS[decoded.state[i]] || STATE_COLORS[0];
      const p = i * 4;
      out[p] = rgba[0]; out[p + 1] = rgba[1]; out[p + 2] = rgba[2]; out[p + 3] = rgba[3];
    }
    ctx.putImageData(imgData, 0, 0);
  }

  function drawBevOverlay(frame, live) {
    const canvas = el('canvas-bev-ui');
    const rect = canvas.getBoundingClientRect();
    const cw = Math.max(250, Math.round(rect.width * devicePixelRatio));
    const ch = Math.max(250, Math.round(rect.height * devicePixelRatio));
    canvas.width = cw; canvas.height = ch;
    const ctx = canvas.getContext('2d');
    ctx.clearRect(0, 0, cw, ch);

    // 0.5m grid
    ctx.strokeStyle = 'rgba(255,255,255,0.16)';
    ctx.lineWidth = Math.max(1, devicePixelRatio * 0.8);
    ctx.font = `${Math.round(11 * devicePixelRatio)}px ui-monospace, monospace`;
    ctx.fillStyle = 'rgba(255,255,255,0.72)';
    for (let f = 0.5; f < grid.forward_max_m; f += 0.5) {
      const [, y] = metricToCanvas(0, f, cw, ch);
      ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(cw, y); ctx.stroke();
      if (Math.abs(f - Math.round(f)) < 1e-4 || f === 0.5) {
        ctx.fillText(`${f.toFixed(f === 0.5 ? 1 : 0)}m`, 6 * devicePixelRatio, y - 4 * devicePixelRatio);
      }
    }
    for (let l = -2.0; l <= 2.0; l += 0.5) {
      const [x] = metricToCanvas(l, 0, cw, ch);
      ctx.strokeStyle = Math.abs(l) < 1e-4 ? 'rgba(255,255,255,0.38)' : 'rgba(255,255,255,0.15)';
      ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, ch); ctx.stroke();
    }

    const plan = frame.plan;
    const camOff = plan.camera_forward_from_rear_axle_m || camOffDefault;

    // Look-ahead circle centered at rear axle (0, -camOff)
    const [rx, ry] = metricToCanvas(0, -camOff, cw, ch);
    const pxPerM = cw / (2 * grid.lateral_half_m);
    ctx.save();
    ctx.strokeStyle = 'rgba(253, 224, 71, 0.55)';
    ctx.lineWidth = 1.6 * devicePixelRatio;
    ctx.setLineDash([6 * devicePixelRatio, 5 * devicePixelRatio]);
    ctx.beginPath();
    ctx.arc(rx, ry, live.ldReq * pxPerM, Math.PI, Math.PI * 2);
    ctx.stroke();
    ctx.restore();

    // Swept wheels
    if (el('show-wheels').checked && plan.swept_left_m && plan.swept_left_m.length >= 2) {
      ctx.strokeStyle = 'rgba(56, 189, 248, 0.72)';
      ctx.lineWidth = 1.3 * devicePixelRatio;
      [plan.swept_left_m, plan.swept_right_m].forEach(edge => {
        ctx.beginPath();
        edge.forEach((pt, idx) => {
          const [x, y] = metricToCanvas(pt[0], pt[1], cw, ch);
          if (idx === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
        });
        ctx.stroke();
      });
    }

    // Step 3 planned path
    if (plan.waypoints && plan.waypoints.length >= 2) {
      ctx.strokeStyle = plan.valid ? 'rgba(34, 197, 94, 0.90)' : 'rgba(239, 68, 68, 0.90)';
      ctx.lineWidth = 2.4 * devicePixelRatio;
      ctx.beginPath();
      plan.waypoints.forEach((wp, idx) => {
        const [x, y] = metricToCanvas(wp.lateral_m, wp.forward_m, cw, ch);
        if (idx === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      });
      ctx.stroke();
    }

    // Predicted Ackermann driving arc
    if (live.arcPts.length >= 2) {
      ctx.strokeStyle = '#facc15';
      ctx.lineWidth = 3.2 * devicePixelRatio;
      ctx.beginPath();
      live.arcPts.forEach((pt, idx) => {
        const [x, y] = metricToCanvas(pt[0], pt[1], cw, ch);
        if (idx === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      });
      ctx.stroke();
    }

    // Target dot
    if (live.target) {
      const [tx, ty] = metricToCanvas(live.target.lateral_m, live.target.forward_cam_m, cw, ch);
      ctx.fillStyle = '#f97316';
      ctx.strokeStyle = '#ffffff';
      ctx.lineWidth = 2 * devicePixelRatio;
      ctx.beginPath();
      ctx.arc(tx, ty, 6.2 * devicePixelRatio, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();
    }

    // Car nose indicator
    const hw = cal.vehicle.width_m / 2;
    const [bx1, by1] = metricToCanvas(-hw, 0.04, cw, ch);
    const [bx2, by2] = metricToCanvas(hw, 0.0, cw, ch);
    ctx.fillStyle = 'rgba(255,255,255,0.92)';
    ctx.fillRect(bx1, by1, bx2 - bx1, Math.max(4 * devicePixelRatio, by2 - by1));
  }

  function drawCameraOverlay(frame, live) {
    const canvas = el('canvas-cam');
    const rect = canvas.getBoundingClientRect();
    const cw = Math.max(320, Math.round(rect.width * devicePixelRatio));
    const ch = Math.max(180, Math.round(rect.height * devicePixelRatio));
    canvas.width = cw; canvas.height = ch;
    const ctx = canvas.getContext('2d');
    ctx.clearRect(0, 0, cw, ch);
    const sx = cw / imgW, sy = ch / imgH;

    const proj = frame.camera_projection || {};
    if (el('show-wheels').checked && proj.left_px && proj.right_px && proj.left_px.length >= 2) {
      ctx.strokeStyle = 'rgba(56, 189, 248, 0.80)';
      ctx.lineWidth = 1.8 * devicePixelRatio;
      [proj.left_px, proj.right_px].forEach(edge => {
        ctx.beginPath();
        edge.forEach((p, i) => { if (i === 0) ctx.moveTo(p[0] * sx, p[1] * sy); else ctx.lineTo(p[0] * sx, p[1] * sy); });
        ctx.stroke();
      });
    }

    if (proj.center_px && proj.center_px.length >= 2) {
      ctx.strokeStyle = frame.plan.valid ? 'rgba(34, 197, 94, 0.85)' : 'rgba(239, 68, 68, 0.90)';
      ctx.lineWidth = 2.6 * devicePixelRatio;
      ctx.beginPath();
      proj.center_px.forEach((p, i) => { if (i === 0) ctx.moveTo(p[0] * sx, p[1] * sy); else ctx.lineTo(p[0] * sx, p[1] * sy); });
      ctx.stroke();
    }

    // Live projected Ackermann arc
    const arcPx = live.arcPts.map(pt => projectGroundToPixel(pt[0], pt[1])).filter(Boolean);
    if (arcPx.length >= 2) {
      ctx.strokeStyle = '#facc15';
      ctx.lineWidth = 4.0 * devicePixelRatio;
      ctx.beginPath();
      arcPx.forEach((p, i) => { if (i === 0) ctx.moveTo(p[0] * sx, p[1] * sy); else ctx.lineTo(p[0] * sx, p[1] * sy); });
      ctx.stroke();
    }

    // Live projected look-ahead target dot
    if (live.target) {
      const tp = projectGroundToPixel(live.target.lateral_m, live.target.forward_cam_m);
      if (tp) {
        ctx.fillStyle = '#f97316';
        ctx.strokeStyle = '#ffffff';
        ctx.lineWidth = 2.4 * devicePixelRatio;
        ctx.beginPath();
        ctx.arc(tp[0] * sx, tp[1] * sy, 7.2 * devicePixelRatio, 0, Math.PI * 2);
        ctx.fill();
        ctx.stroke();
      }
    }
  }

  function pidRegionMeta(live) {
    if (!live.valid) {
      return {
        shortLabel: 'STOP · 90°',
        badge: 'CONTROLLED STOP · 90.0° logical → 108.0° phys',
        cls: 'bad',
        desc: 'Controlled stop',
      };
    }
    const r = live.steering.yawPidRegion;
    if (r === 'straight_hold_pidf_ks') {
      return {
        shortLabel: 'IMU STRAIGHT HOLD',
        badge: `IMU STRAIGHT HOLD (PIDF+kS · ${servoC.toFixed(0)}° ± ${(baseCfg.yaw_pid_ks_physical_deg ?? 2.0).toFixed(1)}° phys)`,
        cls: 'ok',
        desc: 'IMU straight hold (yaw=0)',
      };
    }
    if (r === 'straight_band_nudge_held') {
      const diff = live.steering.snappedLogicalDeg - 90;
      const sign = diff >= 0 ? '+' : '';
      return {
        shortLabel: `IN ±${straightBandDeg.toFixed(0)}° IMU BAND`,
        badge: `IN ±${straightBandDeg.toFixed(0)}° IMU BAND (${sign}${diff.toFixed(1)}° nudge held straight on Pi)`,
        cls: 'warn',
        desc: `In ±${straightBandDeg.toFixed(0)}° band (held at yaw=0)`,
      };
    }
    if (r === 'open_loop_lcr_turn') {
      return {
        shortLabel: 'OPEN-LOOP L/C/R',
        badge: `OPEN-LOOP TURN (L/C/R) · ${(baseCfg.yaw_pid_release_delay_sec ?? 0.25).toFixed(2)}s release cooldown`,
        cls: 'turn',
        desc: 'Open-loop L/C/R turn',
      };
    }
    return {
      shortLabel: 'OPEN-LOOP (PID OFF)',
      badge: 'OPEN-LOOP L/C/R (IMU PID OFF)',
      cls: 'turn',
      desc: 'Open-loop (PID off)',
    };
  }

  function drawSteerGauge(live) {
    const canvas = el('steer-gauge');
    const ctx = canvas.getContext('2d');
    const w = canvas.width, h = canvas.height;
    ctx.clearRect(0, 0, w, h);
    const cxG = w / 2, cyG = h - 28, rG = 86;

    // Semicircle track (left=0 deg -> pi, center=90 -> 1.5*pi, right=180 -> 2*pi)
    ctx.lineWidth = 14;
    ctx.strokeStyle = '#e2e8f0';
    ctx.beginPath(); ctx.arc(cxG, cyG, rG, Math.PI, Math.PI * 2); ctx.stroke();

    // Shade the +/-5 deg IMU straight-hold band around 90 deg (85..95 deg logical)
    if (yawPidMode !== 'off' && straightBandDeg > 0) {
      const angBandLo = Math.PI + ((90 - straightBandDeg) / 180) * Math.PI;
      const angBandHi = Math.PI + ((90 + straightBandDeg) / 180) * Math.PI;
      ctx.lineWidth = 18;
      ctx.strokeStyle = 'rgba(245, 158, 11, 0.36)';
      ctx.beginPath();
      ctx.arc(cxG, cyG, rG, angBandLo, angBandHi);
      ctx.stroke();
      ctx.lineWidth = 14;
    }

    // Active sweep from center (90) to logicalDeg
    const logical = live.steering.logicalDeg;
    const angCenter = Math.PI * 1.5;
    const angCmd = Math.PI + (logical / 180) * Math.PI;
    ctx.strokeStyle = !live.valid
      ? '#ef4444'
      : (live.steering.saturated
        ? '#f59e0b'
        : (live.steering.yawPidRegion === 'straight_band_nudge_held' ? '#d97706' : '#126f61'));
    ctx.beginPath();
    ctx.arc(cxG, cyG, rG, Math.min(angCenter, angCmd), Math.max(angCenter, angCmd));
    ctx.stroke();

    // Dual logical / physical ticks & labels
    ctx.fillStyle = '#5d6a6c';
    ctx.font = '11px ui-monospace, monospace';
    ctx.textAlign = 'center';
    ctx.fillText('0° L', cxG - rG - 6, cyG + 12);
    ctx.fillText(`(${servoL.toFixed(0)}°p)`, cxG - rG - 6, cyG + 24);
    ctx.fillText(`90° (${servoC.toFixed(0)}°p)`, cxG, cyG - rG - 12);
    ctx.fillText('180° R', cxG + rG + 6, cyG + 12);
    ctx.fillText(`(${servoR.toFixed(0)}°p)`, cxG + rG + 6, cyG + 24);

    // Needle
    ctx.strokeStyle = '#1f292a';
    ctx.lineWidth = 3;
    ctx.beginPath();
    ctx.moveTo(cxG, cyG);
    ctx.lineTo(cxG + (rG - 8) * Math.cos(angCmd), cyG + (rG - 8) * Math.sin(angCmd));
    ctx.stroke();
    ctx.fillStyle = '#1f292a';
    ctx.beginPath(); ctx.arc(cxG, cyG, 5, 0, Math.PI * 2); ctx.fill();

    const dir = logical > 90 + centerSnapDeg ? 'RIGHT' : (logical < 90 - centerSnapDeg ? 'LEFT' : 'STRAIGHT');
    el('steer-big').textContent = `${logical.toFixed(1)}° (${dir})`;
    el('steer-phys').textContent = `PCA9685 physical: ${live.steering.physicalServoDeg.toFixed(1)}° (L ${servoL.toFixed(0)}° · C ${servoC.toFixed(0)}° · R ${servoR.toFixed(0)}°)`;
    const meta = pidRegionMeta(live);
    const badge = el('pid-region-badge');
    badge.textContent = meta.badge;
    badge.className = `pid-badge ${meta.cls}`;

    const rStr = live.steering.radius ? `${live.steering.radius.toFixed(2)} m` : '∞';
    const sign = v => (v >= 0 ? '+' : '');
    const wheelRad = live.steering.wheelClamped * Math.PI / 180;
    const kRad = live.steering.curvature;
    const kDeg = kRad * 180 / Math.PI;
    const yaw1 = live.steering.targetYaw1mpsDps;
    el('steer-sub').textContent = `δ = ${sign(live.steering.wheelClamped)}${live.steering.wheelClamped.toFixed(1)}° (${sign(wheelRad)}${wheelRad.toFixed(3)} rad) · κ = ${sign(kRad)}${kRad.toFixed(2)} rad/m (${sign(kDeg)}${kDeg.toFixed(1)}°/m) · R = ${rStr} · ω@1m/s = ${sign(yaw1)}${yaw1.toFixed(1)}°/s${live.steering.saturated ? ' [SATURATED]' : ''}`;
  }

  function renderControlCards(frame, live) {
    drawSteerGauge(live);

    const sign = v => (v >= 0 ? '+' : '');
    const wheelRad = live.steering.wheelClamped * Math.PI / 180;
    const kRad = live.steering.curvature;
    const kDeg = kRad * 180 / Math.PI;
    const yaw1 = live.steering.targetYaw1mpsDps;
    const meta = pidRegionMeta(live);

    // Throttle bars
    const f = live.throttle.factors;
    const rows = [
      { label: 'Curvature', val: f.curvature },
      { label: 'Wheel buffer', val: f.clearance_buffer },
      { label: 'Path length', val: f.path_length },
      { label: 'Confidence', val: f.confidence },
    ];
    el('factor-list').innerHTML = rows.map(r => {
      const pct = Math.round(r.val * 100);
      const cls = !live.valid ? 'bad' : (r.val >= 0.85 ? 'ok' : (r.val >= 0.55 ? 'warn' : 'bad'));
      return `<div class="factor-row">
        <span>${r.label}</span>
        <div class="bar-bg"><div class="bar-fill ${cls}" style="width:${pct}%"></div></div>
        <span style="text-align:right">${pct}%</span>
      </div>`;
    }).join('');
    el('throttle-big').textContent = live.stop_requested ? '0.00 (STOP)' : `${live.throttle.norm.toFixed(2)} (${Math.round(live.throttle.norm * 100)}%)`;
    el('pwm-big').textContent = `${live.throttle.pwm.toFixed(2)} PWM`;

    // Contract diagnostics
    el('ctrl-id-label').textContent = baseCfg.controller_id;
    const t = live.target;
    const boxes = [
      { k: 'Control State', v: live.valid ? 'DRIVE (ACTIVE)' : 'CONTROLLED STOP', cls: live.valid ? 'ok' : 'bad' },
      { k: 'Pi 5 YawController', v: meta.desc, cls: meta.cls },
      { k: 'Logical → Physical', v: `${live.steering.snappedLogicalDeg.toFixed(1)}° → ${live.steering.physicalServoDeg.toFixed(1)}° PCA9685` },
      { k: 'Implied Yaw @ 1 m/s', v: `${sign(yaw1)}${yaw1.toFixed(1)} deg/s (MG24 scale)` },
      { k: 'Target (x_t, y_rear)', v: t ? `${sign(t.lateral_m)}${t.lateral_m.toFixed(3)} m, ${t.forward_from_rear_axle_m.toFixed(2)} m (L_eff ${t.effLd.toFixed(2)} m)` : '—' },
      { k: 'Curvature κ', v: `${sign(kRad)}${kRad.toFixed(3)} rad/m (${sign(kDeg)}${kDeg.toFixed(1)}°/m)` },
      { k: 'Wheel Angle δ', v: `${sign(live.steering.wheelClamped)}${live.steering.wheelClamped.toFixed(2)}° (${sign(wheelRad)}${wheelRad.toFixed(3)} rad)` },
      { k: 'Throttle Mode', v: live.throttle.mode === 'fixed_low' ? 'Fixed low (0.35)' : 'Adaptive deterministic' },
    ];
    el('ctrl-stats').innerHTML = boxes.map(b =>
      `<div class="stat-box ${b.cls || ''}"><div class="k">${b.k}</div><div class="v">${b.v}</div></div>`
    ).join('');

    // Update header pills & banner live
    const sp = el('steer-pill');
    sp.textContent = `Steer ${live.steering.logicalDeg.toFixed(1)}° → ${live.steering.physicalServoDeg.toFixed(1)}°p (δ ${sign(live.steering.wheelClamped)}${live.steering.wheelClamped.toFixed(1)}° / ${sign(wheelRad)}${wheelRad.toFixed(2)} rad)`;
    sp.className = 'pill ' + (live.valid ? (live.steering.saturated ? 'warn' : 'ok') : 'bad');

    const pp = el('pid-pill');
    pp.textContent = meta.shortLabel;
    pp.className = 'pill ' + meta.cls;

    const tp = el('throttle-pill');
    tp.textContent = live.stop_requested ? 'STOP (0.00)' : `Throttle ${live.throttle.norm.toFixed(2)}`;
    tp.className = 'pill ' + (live.stop_requested ? 'bad' : (live.throttle.norm < 0.70 ? 'warn' : 'ok'));

    const banner = el('status-banner');
    if (live.valid) {
      banner.className = 'status-banner';
      banner.textContent = `PURE PURSUIT ACTIVE · L_d = ${live.ldReq.toFixed(2)} m · Logical ${live.steering.logicalDeg.toFixed(1)}° → Physical ${live.steering.physicalServoDeg.toFixed(1)}° (δ = ${sign(live.steering.wheelClamped)}${live.steering.wheelClamped.toFixed(1)}° / ${sign(wheelRad)}${wheelRad.toFixed(3)} rad, κ = ${sign(kRad)}${kRad.toFixed(2)} rad/m / ${sign(kDeg)}${kDeg.toFixed(1)}°/m) · Pi 5: ${meta.desc} · Throttle = ${live.throttle.norm.toFixed(2)} (${live.throttle.pwm.toFixed(2)} PWM)`;
    } else {
      banner.className = 'status-banner invalid';
      banner.textContent = `CONTROLLED STOP (Decision 15 & 17) — Reason: ${live.stop_reason} · Commanding logical 90.0° (physical ${servoC.toFixed(1)}°) and throttle 0.00.`;
    }
  }

  function renderPidfContractCard() {
    const commit = baseCfg.sysid_commit || '6ae3954';
    el('pidf-commit-label').textContent = `rc_car_app @ ${commit} · equal-curvature map`;
    const ksPhys = baseCfg.yaw_pid_ks_physical_deg ?? 2.0;
    const ksLeftLog = physicalToLogicalSteeringDeg(servoC + ksPhys) - 90.0;
    const ksRightLog = 90.0 - physicalToLogicalSteeringDeg(servoC - ksPhys);
    const kMax = Math.tan((baseCfg.max_wheel_angle_deg ?? 26.2) * Math.PI / 180) / wb;
    const kMaxDeg = kMax * 180 / Math.PI;
    const items = [
      { k: '3-Point L / C / R Map', v: `${servoL.toFixed(0)}° / ${servoC.toFixed(0)}° / ${servoR.toFixed(0)}° phys` },
      { k: 'Matched Lock (0/180)', v: `±${kMax.toFixed(2)} rad/m (±${kMaxDeg.toFixed(1)}°/m)` },
      { k: 'IMU Yaw PI Gains', v: `kP ${baseCfg.yaw_pid_kp.toFixed(2)} · kI ${baseCfg.yaw_pid_ki.toFixed(3)} · kD ${baseCfg.yaw_pid_kd.toFixed(1)} · kF ${baseCfg.yaw_pid_kf.toFixed(1)}` },
      { k: 'Rolling Backlash kS', v: `±${ksPhys.toFixed(1)}°p (+${ksLeftLog.toFixed(2)}° / -${ksRightLog.toFixed(2)}° log)` },
      { k: 'Release Delay & Plant', v: `delay ${(baseCfg.yaw_pid_release_delay_sec ?? 0.25).toFixed(2)}s · τ ${(baseCfg.sysid_tau_s ?? 0.231).toFixed(3)}s + ${(baseCfg.sysid_dead_time_s ?? 0.082).toFixed(3)}s` },
      { k: 'MG24 Filter & Band', v: `med=${baseCfg.imu_median_window ?? 3} ema=${(baseCfg.imu_ema_alpha ?? 0.45).toFixed(2)} · ±${straightBandDeg.toFixed(1)}° straight` },
    ];
    el('pidf-contract-grid').innerHTML = items.map(b =>
      `<div class="stat-box"><div class="k">${b.k}</div><div class="v">${b.v}</div></div>`
    ).join('');

    const sum = manifest.yaw_band_summary || {};
    const nudges = sum.straight_band_nudge_held_count ?? 0;
    const openTurns = sum.open_loop_lcr_turn_count ?? 0;
    el('pidf-note').innerHTML = `<strong>Step 4 → Pi 5 Handoff Note:</strong> Step 4 emits clean logical steering [0..180]° so <code>hardware.py</code> applies L/C/R (${servoL.toFixed(0)}°/${servoC.toFixed(0)}°/${servoR.toFixed(0)}°) once. On this ${manifest.count}-frame set at default L<sub>d</sub> = ${(baseCfg.fixed_lookahead_m ?? 1.0).toFixed(2)} m, <strong>${openTurns}</strong> frames command open-loop L/C/R turns (&gt;±${straightBandDeg.toFixed(0)}°) and <strong>${nudges}</strong> frames request gentle nudges inside the ±${straightBandDeg.toFixed(0)}° straight band (85°–95°) that <code>mode="straight"</code> currently holds at yaw = 0 — a key Step 5 integration choice (narrow autonomous straight band or track Pure Pursuit target yaw rate ω = κ·v).`;
  }

  function renderSimTable() {
    const sims = manifest.closed_loop_simulations || [];
    el('sim-tbody').innerHTML = sims.map(s => {
      const idealMax = s.ideal_max_cross_track_m != null ? ` (${(s.ideal_max_cross_track_m * 100).toFixed(1)} cm)` : '';
      const idealFinal = s.ideal_final_cross_track_m != null ? ` (${(s.ideal_final_cross_track_m * 100).toFixed(2)} cm)` : '';
      return `<tr>
        <td><strong>${s.name}</strong></td>
        <td>${s.lookahead_m.toFixed(2)} m</td>
        <td>${s.speed_mps.toFixed(1)} m/s</td>
        <td style="color:${s.reached_goal ? '#166534' : '#991b1b'};font-weight:600">${s.reached_goal ? 'PASS' : 'FAIL'}</td>
        <td>${(s.max_cross_track_m * 100).toFixed(1)} cm<span style="color:var(--muted)">${idealMax}</span></td>
        <td>${(s.final_cross_track_m * 100).toFixed(2)} cm<span style="color:var(--muted)">${idealFinal}</span></td>
        <td>${s.max_logical_step_deg.toFixed(2)}° (≤ 7.20°)</td>
      </tr>`;
    }).join('');
  }

  async function showFilteredPos(pos) {
    filteredPos = clamp(pos, 0, filteredIndices.length - 1);
    const gIdx = filteredIndices[filteredPos];
    const frame = allFrames[gIdx];
    const live = evaluateControlLive(frame);

    el('position').value = filteredPos + 1;
    el('total').textContent = `/ ${filteredIndices.length}`;
    el('prev').disabled = filteredPos === 0;
    el('next').disabled = filteredPos === filteredIndices.length - 1;

    el('frame-pill').textContent = `#${frame.position} · V#${frame.viewer_index}`;
    const totalMs = frame.bev_stats.bev_stage_ms + frame.plan.metrics.planner_stage_ms + frame.control.control_stage_ms;
    el('timing-pill').textContent = `${totalMs.toFixed(2)} ms (BEV+Plan+Ctrl)`;
    el('filename').textContent = `${frame.name} · ${frame.category} · ${manifest.model.name} (ep ${manifest.model.epoch}) · mode=${frame.plan.planner_mode || 'forward_slice'}`;

    el('img-cam').src = frame.image;
    el('img-cam-mask').src = frame.cleaned_overlay;
    el('img-cam-mask').style.opacity = Number(el('mask-opacity').value) / 100;

    renderControlCards(frame, live);
    const decoded = await loadFrame(gIdx);
    if (currentGlobalIdx() !== gIdx) return;
    renderBevData(decoded);
    drawBevOverlay(frame, live);
    drawCameraOverlay(frame, live);
  }

  function redrawCurrent() {
    const gIdx = currentGlobalIdx();
    const frame = allFrames[gIdx];
    const decoded = cache.get(gIdx);
    if (!frame) return;
    const live = evaluateControlLive(frame);
    renderControlCards(frame, live);
    if (decoded) {
      renderBevData(decoded);
      drawBevOverlay(frame, live);
    }
    drawCameraOverlay(frame, live);
  }

  el('prev').addEventListener('click', () => showFilteredPos(filteredPos - 1));
  el('next').addEventListener('click', () => showFilteredPos(filteredPos + 1));
  el('position').addEventListener('change', () => showFilteredPos(Number(el('position').value) - 1));
  document.addEventListener('keydown', ev => {
    if (ev.target && ev.target.tagName === 'INPUT' && ev.target.type !== 'range') return;
    if (ev.key === 'ArrowLeft') showFilteredPos(filteredPos - 1);
    else if (ev.key === 'ArrowRight') showFilteredPos(filteredPos + 1);
  });

  el('ld-slider').addEventListener('input', ev => {
    el('ld-out').textContent = `${(Number(ev.target.value) / 100).toFixed(2)} m`;
    redrawCurrent();
  });
  el('lock-slider').value = String(baseCfg.max_wheel_angle_deg ?? 26.2);
  el('lock-out').textContent = `${Number(el('lock-slider').value).toFixed(1)}°`;
  el('lock-slider').addEventListener('input', ev => {
    el('lock-out').textContent = `${Number(ev.target.value).toFixed(1)}°`;
    redrawCurrent();
  });
  document.querySelectorAll('input[name="throttle-mode"]').forEach(r => r.addEventListener('change', redrawCurrent));
  el('mask-opacity').addEventListener('input', ev => {
    const v = Number(ev.target.value);
    el('mask-alpha').textContent = `${v}%`;
    el('img-cam-mask').style.opacity = v / 100;
  });
  el('show-wheels').addEventListener('change', redrawCurrent);
  window.addEventListener('resize', redrawCurrent);

  if (window.lucide && window.lucide.createIcons) window.lucide.createIcons();
  if (manifest.model && manifest.model.name) {
    el('scope').textContent = `Fixed SidewalkPilot-v${manifest.model.name} (${manifest.model.onnx_file}) · Step 3 waypoints → rear-axle Pure Pursuit (Decision 14) → Pi 5 L/C/R ${servoL.toFixed(0)}°/${servoC.toFixed(0)}°/${servoR.toFixed(0)}° + IMU PIDF+kS (${baseCfg.sysid_commit || '6ae3954'})`;
  }
  renderPidfContractCard();
  renderSimTable();
  buildFilterBar();
  showFilteredPos(0);
})();
