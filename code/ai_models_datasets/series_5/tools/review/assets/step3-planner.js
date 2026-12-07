(() => {
  const manifest = window.STEP3_PLANNER_MANIFEST;
  const lutPayload = window.STEP3_BEV_LUT;
  if (!manifest || !manifest.frames || !manifest.frames.length) {
    document.body.innerHTML = '<p style="padding:20px">Missing Step 3 Planner manifest.</p>';
    return;
  }

  const el = id => document.getElementById(id);
  const allFrames = manifest.frames;
  const grid = manifest.grid_spec;
  const cal = manifest.calibration;
  const gh = manifest.bev_size[1];
  const gw = manifest.bev_size[0];
  const imgW = cal.image_size[0];
  const imgH = cal.image_size[1];

  const STATE_NAMES = ['unknown', 'occupied', 'inflated_margin', 'unreachable_free', 'safe_free'];
  const STATE_COLORS = [
    [15, 23, 42, 255],
    [153, 27, 27, 255],
    [245, 158, 11, 255],
    [147, 51, 234, 255],
    [20, 184, 166, 255],
  ];

  const cache = new Map();
  const pending = new Map();
  let lut = null;
  let activeFilter = 'all';
  let filteredIndices = allFrames.map((_, i) => i);
  let filteredPos = 0;
  let selRow = Math.floor(gh * 0.72);
  let selCol = Math.floor(gw * 0.5);
  let lockedPoint = false;
  let highlightedWp = -1;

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

  async function initLut() {
    if (!lutPayload) return;
    const raw = await gunzipBytes(b64ToBytes(lutPayload.lut_gzip_b64));
    const view = new DataView(raw.buffer, raw.byteOffset, raw.byteLength);
    const n = gh * gw;
    const mapX = new Float32Array(n);
    const mapY = new Float32Array(n);
    let off = 0;
    for (let i = 0; i < n; i++) { mapX[i] = view.getInt16(off, true); off += 2; }
    for (let i = 0; i < n; i++) { mapY[i] = view.getInt16(off, true); off += 2; }
    lut = { mapX, mapY };
  }

  window.__STEP3_FRAME_LOADED__ = async (idx, payload) => {
    const stateBytes = await gunzipBytes(b64ToBytes(payload.state_gzip_b64));
    const clrBytes = await gunzipBytes(b64ToBytes(payload.clearance_mm_gzip_b64));
    const probBytes = await gunzipBytes(b64ToBytes(payload.prob_u8_gzip_b64));
    const clrView = new DataView(clrBytes.buffer, clrBytes.byteOffset, clrBytes.byteLength);
    const clrM = new Float32Array(gh * gw);
    for (let i = 0; i < gh * gw; i++) clrM[i] = clrView.getUint16(i * 2, true) / 1000.0;
    const decoded = { state: stateBytes, clrM, probU8: probBytes };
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

  function cellToMetric(r, c) {
    const fwd = grid.forward_max_m - (r + 0.5) * grid.resolution_m;
    const lat = -grid.lateral_half_m + (c + 0.5) * grid.resolution_m;
    return [lat, fwd];
  }

  function metricToCanvas(lat, fwd, cw, ch) {
    const x = ((lat + grid.lateral_half_m) / (2 * grid.lateral_half_m)) * cw;
    const y = ((grid.forward_max_m - fwd) / (grid.forward_max_m - grid.forward_min_m)) * ch;
    return [x, y];
  }

  function clearanceColor(d, reqR) {
    if (d <= 0.001) return [127, 29, 29, 255];
    if (d < reqR) {
      const t = d / reqR;
      return [Math.round(220 + 25 * t), Math.round(60 + 100 * t), 20, 255];
    }
    const t = Math.min(1, (d - reqR) / 1.2);
    return [Math.round(16 + 40 * (1 - t)), Math.round(140 + 85 * t), Math.round(180 - 30 * t), 255];
  }

  function probColor(p) {
    if (p < 0.5) {
      const t = p / 0.5;
      return [Math.round(140 + 80 * t), Math.round(25 + 60 * t), Math.round(35 + 30 * t), 255];
    }
    const t = (p - 0.5) / 0.5;
    return [Math.round(240 * (1 - t) + 16 * t), Math.round(170 * (1 - t) + 185 * t), Math.round(40 * (1 - t) + 165 * t), 255];
  }

  function currentGlobalIdx() {
    return filteredIndices[filteredPos] ?? 0;
  }

  function getFilters() {
    return [
      { id: 'all', label: 'All', match: () => true },
      { id: 'valid', label: 'Valid', match: f => f.plan.valid },
      { id: 'invalid', label: 'Invalid', match: f => !f.plan.valid },
      { id: 'tight', label: 'Tight (<30cm)', match: f => f.plan.valid && f.plan.metrics.min_clearance_m < 0.30 },
      { id: 'curved', label: 'Curved (|κ|≥0.6)', match: f => f.plan.valid && f.plan.metrics.max_abs_curvature_inv_m >= 0.60 },
      { id: 'dp', label: 'Corner DP', match: f => f.plan.planner_mode === 'corner_dp_2d' },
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
    canvas.width = gw;
    canvas.height = gh;
    const ctx = canvas.getContext('2d');
    const imgData = ctx.createImageData(gw, gh);
    const out = imgData.data;
    const mode = document.querySelector('input[name="bev-mode"]:checked').value;
    const reqR = cal.vehicle.total_inflation_radius_m;

    for (let i = 0; i < gw * gh; i++) {
      const st = decoded.state[i];
      let rgba;
      if (mode === 'states') {
        rgba = STATE_COLORS[st] || STATE_COLORS[0];
      } else if (mode === 'clearance') {
        rgba = st === 0 ? STATE_COLORS[0] : clearanceColor(decoded.clrM[i], reqR);
      } else {
        rgba = st === 0 ? STATE_COLORS[0] : probColor(decoded.probU8[i] / 255.0);
      }
      const p = i * 4;
      out[p] = rgba[0]; out[p + 1] = rgba[1]; out[p + 2] = rgba[2]; out[p + 3] = rgba[3];
    }
    ctx.putImageData(imgData, 0, 0);
  }

  function drawBevOverlay(frame) {
    const canvas = el('canvas-bev-ui');
    const rect = canvas.getBoundingClientRect();
    const cw = Math.max(250, Math.round(rect.width * devicePixelRatio));
    const ch = Math.max(250, Math.round(rect.height * devicePixelRatio));
    canvas.width = cw;
    canvas.height = ch;
    const ctx = canvas.getContext('2d');
    ctx.clearRect(0, 0, cw, ch);

    // 0.5 m metric grid
    ctx.strokeStyle = 'rgba(255,255,255,0.18)';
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
      ctx.strokeStyle = Math.abs(l) < 1e-4 ? 'rgba(255,255,255,0.42)' : 'rgba(255,255,255,0.16)';
      ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, ch); ctx.stroke();
    }

    // Vehicle footprint box at bottom (camera at y=0, rear axle behind)
    const hw = cal.vehicle.width_m / 2;
    const wb = cal.vehicle.wheelbase_m || 0.23;
    const [bx1, by1] = metricToCanvas(-hw, 0.04, cw, ch);
    const [bx2, by2] = metricToCanvas(hw, 0.0, cw, ch);
    ctx.fillStyle = 'rgba(255,255,255,0.92)';
    ctx.fillRect(bx1, by1, bx2 - bx1, Math.max(4 * devicePixelRatio, by2 - by1));

    const plan = frame.plan;
    const wps = plan.waypoints || [];
    const showWheels = el('show-wheels').checked;
    const showPreview = el('show-preview').checked;

    // Swept wheel corridor ribbon
    if (showWheels && plan.swept_left_m && plan.swept_left_m.length >= 2) {
      const left = plan.swept_left_m;
      const right = plan.swept_right_m;
      ctx.beginPath();
      left.forEach((pt, idx) => {
        const [x, y] = metricToCanvas(pt[0], pt[1], cw, ch);
        if (idx === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      });
      for (let i = right.length - 1; i >= 0; i--) {
        const [x, y] = metricToCanvas(right[i][0], right[i][1], cw, ch);
        ctx.lineTo(x, y);
      }
      ctx.closePath();
      ctx.fillStyle = plan.valid ? 'rgba(56, 189, 248, 0.22)' : 'rgba(239, 68, 68, 0.20)';
      ctx.fill();

      ctx.strokeStyle = 'rgba(56, 189, 248, 0.85)';
      ctx.lineWidth = 1.5 * devicePixelRatio;
      [left, right].forEach(edge => {
        ctx.beginPath();
        edge.forEach((pt, idx) => {
          const [x, y] = metricToCanvas(pt[0], pt[1], cw, ch);
          if (idx === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
        });
        ctx.stroke();
      });
    }

    // Pure Pursuit 1.0 m preview arc from rear axle (0, -cam_fwd)
    if (showPreview && plan.preview_target) {
      const pt = plan.preview_target;
      const camOff = plan.camera_forward_from_rear_axle_m || 0.195;
      const kappa = pt.pure_pursuit_curvature_inv_m;
      ctx.save();
      ctx.strokeStyle = 'rgba(250, 204, 21, 0.90)';
      ctx.lineWidth = 2 * devicePixelRatio;
      ctx.setLineDash([5 * devicePixelRatio, 4 * devicePixelRatio]);
      ctx.beginPath();
      const steps = 24;
      for (let i = 0; i <= steps; i++) {
        const frac = i / steps;
        const yRear = frac * pt.forward_from_rear_axle_m;
        const fwdCam = yRear - camOff;
        if (fwdCam < 0) continue;
        let lat;
        if (Math.abs(kappa) < 1e-4) {
          lat = frac * pt.lateral_m;
        } else {
          const R = 1.0 / kappa;
          const arg = Math.max(-1, Math.min(1, yRear / Math.abs(R)));
          const theta = Math.asin(arg);
          lat = R * (1.0 - Math.cos(theta));
        }
        const [x, y] = metricToCanvas(lat, fwdCam, cw, ch);
        if (i === 0 || fwdCam <= 0.04) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      }
      ctx.stroke();
      ctx.restore();
    }

    // Planned centerline + waypoint dots
    if (wps.length >= 2) {
      ctx.strokeStyle = plan.valid ? '#22c55e' : '#ef4444';
      ctx.lineWidth = 3 * devicePixelRatio;
      ctx.beginPath();
      wps.forEach((wp, idx) => {
        const [x, y] = metricToCanvas(wp.lateral_m, wp.forward_m, cw, ch);
        if (idx === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      });
      ctx.stroke();

      wps.forEach((wp, idx) => {
        const [x, y] = metricToCanvas(wp.lateral_m, wp.forward_m, cw, ch);
        const isHi = idx === highlightedWp;
        ctx.fillStyle = isHi ? '#ffffff' : (plan.valid ? '#bbf7d0' : '#fecaca');
        ctx.strokeStyle = plan.valid ? '#14532d' : '#7f1d1d';
        ctx.lineWidth = 1.4 * devicePixelRatio;
        ctx.beginPath();
        ctx.arc(x, y, (isHi ? 5.5 : 3.2) * devicePixelRatio, 0, Math.PI * 2);
        ctx.fill();
        ctx.stroke();
      });
    }

    // Preview target circle
    if (showPreview && plan.preview_target) {
      const pt = plan.preview_target;
      const [tx, ty] = metricToCanvas(pt.lateral_m, pt.forward_m, cw, ch);
      ctx.fillStyle = '#facc15';
      ctx.strokeStyle = '#713f12';
      ctx.lineWidth = 2 * devicePixelRatio;
      ctx.beginPath();
      ctx.arc(tx, ty, 6.2 * devicePixelRatio, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();
    }

    // Inspected cursor crosshair
    const [lat, fwd] = cellToMetric(selRow, selCol);
    const [sx, sy] = metricToCanvas(lat, fwd, cw, ch);
    ctx.strokeStyle = lockedPoint ? '#fde047' : '#ffffff';
    ctx.lineWidth = 2 * devicePixelRatio;
    const arm = 8 * devicePixelRatio;
    ctx.beginPath();
    ctx.moveTo(sx - arm, sy); ctx.lineTo(sx + arm, sy);
    ctx.moveTo(sx, sy - arm); ctx.lineTo(sx, sy + arm);
    ctx.stroke();
  }

  function drawCameraOverlay(frame) {
    const canvas = el('canvas-cam');
    const rect = canvas.getBoundingClientRect();
    const cw = Math.max(320, Math.round(rect.width * devicePixelRatio));
    const ch = Math.max(180, Math.round(rect.height * devicePixelRatio));
    canvas.width = cw;
    canvas.height = ch;
    const ctx = canvas.getContext('2d');
    ctx.clearRect(0, 0, cw, ch);

    const sx = cw / imgW;
    const sy = ch / imgH;

    // Optional distance rulers
    if (el('show-rulers').checked && manifest.camera_rulers) {
      ctx.strokeStyle = 'rgba(250, 204, 21, 0.72)';
      ctx.lineWidth = 1.4 * devicePixelRatio;
      ctx.font = `600 ${Math.round(11 * devicePixelRatio)}px ui-monospace, monospace`;
      ctx.fillStyle = 'rgba(250, 204, 21, 0.92)';
      for (const dl of manifest.camera_rulers.distance_lines) {
        if (dl.pts.length < 2) continue;
        ctx.beginPath();
        dl.pts.forEach((p, idx) => {
          if (idx === 0) ctx.moveTo(p[0] * sx, p[1] * sy);
          else ctx.lineTo(p[0] * sx, p[1] * sy);
        });
        ctx.stroke();
        const mid = dl.pts[Math.floor(dl.pts.length / 2)];
        ctx.fillText(`${dl.forward_m.toFixed(dl.forward_m < 1 ? 1 : 0)}m`, mid[0] * sx + 4 * devicePixelRatio, mid[1] * sy - 4 * devicePixelRatio);
      }
    }

    const plan = frame.plan;
    const proj = frame.camera_projection || {};
    const showWheels = el('show-wheels').checked;
    const showPreview = el('show-preview').checked;

    // Shaded car-width swept corridor on photo
    if (showWheels && proj.left_px && proj.right_px && proj.left_px.length >= 2 && proj.right_px.length >= 2) {
      ctx.beginPath();
      proj.left_px.forEach((p, idx) => {
        if (idx === 0) ctx.moveTo(p[0] * sx, p[1] * sy);
        else ctx.lineTo(p[0] * sx, p[1] * sy);
      });
      for (let i = proj.right_px.length - 1; i >= 0; i--) {
        const p = proj.right_px[i];
        ctx.lineTo(p[0] * sx, p[1] * sy);
      }
      ctx.closePath();
      ctx.fillStyle = plan.valid ? 'rgba(56, 189, 248, 0.22)' : 'rgba(239, 68, 68, 0.22)';
      ctx.fill();

      ctx.strokeStyle = 'rgba(56, 189, 248, 0.95)';
      ctx.lineWidth = 2.2 * devicePixelRatio;
      [proj.left_px, proj.right_px].forEach(edge => {
        ctx.beginPath();
        edge.forEach((p, idx) => {
          if (idx === 0) ctx.moveTo(p[0] * sx, p[1] * sy);
          else ctx.lineTo(p[0] * sx, p[1] * sy);
        });
        ctx.stroke();
      });
    }

    // Centerline projected onto photo
    if (proj.center_px && proj.center_px.length >= 2) {
      ctx.strokeStyle = plan.valid ? '#22c55e' : '#ef4444';
      ctx.lineWidth = 3.5 * devicePixelRatio;
      ctx.beginPath();
      proj.center_px.forEach((p, idx) => {
        if (idx === 0) ctx.moveTo(p[0] * sx, p[1] * sy);
        else ctx.lineTo(p[0] * sx, p[1] * sy);
      });
      ctx.stroke();

      proj.center_px.forEach((p, idx) => {
        const isHi = idx === highlightedWp;
        ctx.fillStyle = isHi ? '#ffffff' : (plan.valid ? '#bbf7d0' : '#fecaca');
        ctx.strokeStyle = plan.valid ? '#14532d' : '#7f1d1d';
        ctx.lineWidth = 1.4 * devicePixelRatio;
        ctx.beginPath();
        ctx.arc(p[0] * sx, p[1] * sy, (isHi ? 6 : 3.2) * devicePixelRatio, 0, Math.PI * 2);
        ctx.fill();
        ctx.stroke();
      });
    }

    // Preview target dot projected onto photo
    if (showPreview && proj.preview_px) {
      const [px, py] = proj.preview_px;
      ctx.fillStyle = '#facc15';
      ctx.strokeStyle = '#713f12';
      ctx.lineWidth = 2.2 * devicePixelRatio;
      ctx.beginPath();
      ctx.arc(px * sx, py * sy, 6.8 * devicePixelRatio, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();
    }

    // Inspected BEV point projected onto camera
    if (lut) {
      const idx = selRow * gw + selCol;
      const ux = lut.mapX[idx];
      const vy = lut.mapY[idx];
      if (ux >= 0 && vy >= 0) {
        const px = ux * sx;
        const py = vy * sy;
        ctx.strokeStyle = lockedPoint ? '#fde047' : '#ffffff';
        ctx.lineWidth = 2 * devicePixelRatio;
        ctx.beginPath();
        ctx.arc(px, py, 8 * devicePixelRatio, 0, Math.PI * 2);
        ctx.stroke();
      }
    }
  }

  function updateReadout(decoded, frame) {
    const [lat, fwd] = cellToMetric(selRow, selCol);
    const camOff = frame.plan.camera_forward_from_rear_axle_m || 0.195;
    const idx = selRow * gw + selCol;
    const st = decoded.state[idx];
    const clr = decoded.clrM[idx];
    const prob = decoded.probU8[idx] / 255.0;

    el('r-metric').textContent = `fwd ${fwd.toFixed(2)} m · lat ${lat >= 0 ? '+' : ''}${lat.toFixed(2)} m`;
    el('r-rear').textContent = `rear-axle fwd ${(fwd + camOff).toFixed(2)} m · cell (${selRow}, ${selCol})`;

    if (lut && lut.mapX[idx] >= 0) {
      el('r-cam-px').textContent = `(${lut.mapX[idx]}, ${lut.mapY[idx]}) px`;
      el('r-fov').textContent = 'Inside camera FOV · ground plane';
    } else {
      el('r-cam-px').textContent = 'Outside FOV';
      el('r-fov').textContent = 'Blind zone or outside lens cone';
    }

    el('r-state').textContent = STATE_NAMES[st] || 'unknown';
    el('r-clr').textContent = st === 0 ? 'unknown (no clearance)' : `clearance ${clr.toFixed(2)} m · P(sw) ${(prob * 100).toFixed(1)}%`;

    const pt = frame.plan.preview_target;
    if (pt) {
      const turnDir = pt.pure_pursuit_curvature_inv_m > 0.03 ? 'right' : (pt.pure_pursuit_curvature_inv_m < -0.03 ? 'left' : 'straight');
      el('r-preview').textContent = `lat ${pt.lateral_m >= 0 ? '+' : ''}${pt.lateral_m.toFixed(2)} m @ ${pt.forward_from_rear_axle_m.toFixed(2)} m`;
      el('r-preview-k').textContent = `κ = ${pt.pure_pursuit_curvature_inv_m >= 0 ? '+' : ''}${pt.pure_pursuit_curvature_inv_m.toFixed(3)} /m (${turnDir})`;
    } else {
      el('r-preview').textContent = 'None (invalid path)';
      el('r-preview-k').textContent = 'Controlled stop required (Decision 17)';
    }

    const bevMs = frame.bev_stats.bev_stage_ms;
    const planMs = frame.plan.metrics.planner_stage_ms;
    el('r-timing').textContent = `${(bevMs + planMs).toFixed(2)} ms`;
    el('r-timing-sub').textContent = `BEV ${bevMs.toFixed(2)} ms + Planner ${planMs.toFixed(2)} ms`;
  }

  function renderSummaryAndWaypoints(frame) {
    const plan = frame.plan;
    const mt = plan.metrics;
    const bs = frame.bev_stats;

    const modeLabel = plan.planner_mode || 'forward_slice';
    el('planner-id-label').textContent = `${plan.planner_id} · ${modeLabel}`;
    const minRadiusStr = mt.max_abs_curvature_inv_m > 0.01 ? `${(1.0 / mt.max_abs_curvature_inv_m).toFixed(2)} m` : '∞ (straight)';

    const boxes = [
      { k: 'Path Validity', v: plan.valid ? 'VALID' : 'INVALID', cls: plan.valid ? '' : 'bad' },
      { k: 'Planner Mode', v: modeLabel === 'corner_dp_2d' ? 'corner_dp_2d (2D DP)' : 'forward_slice', cls: modeLabel === 'corner_dp_2d' ? 'warn' : '' },
      { k: 'Failure Reason', v: plan.invalid_reason || 'None (all gates passed)', cls: plan.invalid_reason ? 'bad' : '' },
      { k: 'Connected Length', v: `${mt.path_length_m.toFixed(2)} m`, cls: mt.path_length_m < 0.70 ? 'bad' : '' },
      { k: 'Forward Span (cam)', v: `${mt.start_forward_m.toFixed(2)} → ${mt.end_forward_m.toFixed(2)} m` },
      { k: 'Min Obstacle Clearance', v: `${(mt.min_clearance_m * 100).toFixed(1)} cm`, cls: mt.min_clearance_m < 0.25 ? 'warn' : '' },
      { k: 'Min Wheel-to-Edge Buffer', v: `${(mt.min_edge_buffer_m * 100).toFixed(1)} cm`, cls: mt.min_edge_buffer_m < 0.08 ? 'warn' : '' },
      { k: 'Mean Clearance', v: `${mt.mean_clearance_m.toFixed(2)} m` },
      { k: 'Mean / Min P(sidewalk)', v: `${(mt.mean_p_sidewalk * 100).toFixed(1)}% / ${(mt.min_p_sidewalk * 100).toFixed(1)}%` },
      { k: 'Max |Curvature| / Min R', v: `${mt.max_abs_curvature_inv_m.toFixed(2)} /m · R=${minRadiusStr}` },
      { k: 'BEV + Planner Latency', v: `${(bs.bev_stage_ms + mt.planner_stage_ms).toFixed(2)} ms` },
    ];
    el('summary-stats').innerHTML = boxes.map(b =>
      `<div class="stat-box ${b.cls || ''}"><div class="k">${b.k}</div><div class="v">${b.v}</div></div>`
    ).join('');

    const wps = plan.waypoints || [];
    const targetIdx = plan.preview_target ? plan.preview_target.waypoint_index : -1;
    el('wp-count-label').textContent = `${wps.length} compact points (rear axle = cam + ${(plan.camera_forward_from_rear_axle_m * 100).toFixed(1)} cm)`;
    const tbody = el('wp-tbody');
    if (!wps.length) {
      tbody.innerHTML = '<tr><td colspan="9" style="text-align:center;color:#991b1b;padding:14px">No valid waypoints generated</td></tr>';
      return;
    }
    tbody.innerHTML = wps.map((wp, idx) => {
      const cls = idx === highlightedWp ? 'selected-row' : (idx === targetIdx ? 'target-row' : '');
      return `<tr data-wp="${idx}" class="${cls}">
        <td>${wp.index}</td>
        <td>${wp.s_m.toFixed(2)}</td>
        <td>${wp.forward_m.toFixed(2)}</td>
        <td>${wp.forward_from_rear_axle_m.toFixed(2)}</td>
        <td>${wp.lateral_m >= 0 ? '+' : ''}${wp.lateral_m.toFixed(3)}</td>
        <td>${wp.clearance_m.toFixed(2)} m</td>
        <td>${(wp.edge_buffer_m * 100).toFixed(1)} cm</td>
        <td>${(wp.p_sidewalk * 100).toFixed(1)}%</td>
        <td>${wp.curvature_inv_m >= 0 ? '+' : ''}${wp.curvature_inv_m.toFixed(2)}</td>
      </tr>`;
    }).join('');

    tbody.querySelectorAll('tr[data-wp]').forEach(tr => {
      const wpIdx = Number(tr.dataset.wp);
      const selectWp = (lock) => {
        highlightedWp = wpIdx;
        const wp = wps[wpIdx];
        const r = Math.max(0, Math.min(gh - 1, Math.round((grid.forward_max_m - wp.forward_m) / grid.resolution_m - 0.5)));
        const c = Math.max(0, Math.min(gw - 1, Math.round((wp.lateral_m + grid.lateral_half_m) / grid.resolution_m - 0.5)));
        selRow = r; selCol = c;
        if (lock) lockedPoint = true;
        const decoded = cache.get(currentGlobalIdx());
        if (decoded) {
          drawBevOverlay(frame);
          drawCameraOverlay(frame);
          updateReadout(decoded, frame);
        }
        tbody.querySelectorAll('tr').forEach(row => row.classList.remove('selected-row'));
        tr.classList.add('selected-row');
      };
      tr.addEventListener('mouseenter', () => { if (!lockedPoint) selectWp(false); });
      tr.addEventListener('click', () => selectWp(true));
    });
  }

  async function showFilteredPos(pos) {
    filteredPos = Math.max(0, Math.min(filteredIndices.length - 1, pos));
    const gIdx = filteredIndices[filteredPos];
    const frame = allFrames[gIdx];
    const plan = frame.plan;
    const mt = plan.metrics;
    const bs = frame.bev_stats;
    highlightedWp = -1;

    el('position').value = filteredPos + 1;
    el('total').textContent = `/ ${filteredIndices.length}`;
    el('prev').disabled = filteredPos === 0;
    el('next').disabled = filteredPos === filteredIndices.length - 1;

    el('frame-pill').textContent = `#${frame.position} · V#${frame.viewer_index}`;
    const vp = el('valid-pill');
    vp.textContent = plan.valid ? `PATH VALID (${mt.path_length_m.toFixed(2)} m)` : `INVALID · STOP`;
    vp.className = 'pill ' + (plan.valid ? 'ok' : 'bad');
    el('timing-pill').textContent = `${(bs.bev_stage_ms + mt.planner_stage_ms).toFixed(2)} ms (BEV+Plan)`;

    const banner = el('status-banner');
    const modeTag = plan.planner_mode === 'corner_dp_2d' ? ' [2D Corner DP]' : '';
    if (plan.valid) {
      banner.className = 'status-banner';
      banner.textContent = `VALID PATH${modeTag} · ${mt.waypoint_count} waypoints (${mt.path_length_m.toFixed(2)} m) · min clearance ${(mt.min_clearance_m*100).toFixed(1)} cm (wheel buffer ${(mt.min_edge_buffer_m*100).toFixed(1)} cm) · max |κ|=${mt.max_abs_curvature_inv_m.toFixed(2)}/m · P(sw)=${(mt.mean_p_sidewalk*100).toFixed(1)}% · Calibrated pitch ${cal.extrinsics.pitch_deg}°`;
    } else {
      banner.className = 'status-banner invalid';
      banner.textContent = `INVALID / NO-PATH STOP (Decision 13 & 17) — Reason: ${plan.invalid_reason} · Vehicle must command controlled stop instead of driving on partial/unsafe corridor.`;
    }

    el('filename').textContent = `${frame.name} · ${frame.category} · ${manifest.model.name} (epoch ${manifest.model.epoch})`;
    el('img-cam').src = frame.image;
    el('img-cam-mask').src = frame.cleaned_overlay;
    el('img-cam-mask').style.opacity = Number(el('mask-opacity').value) / 100;

    renderSummaryAndWaypoints(frame);
    const decoded = await loadFrame(gIdx);
    if (currentGlobalIdx() !== gIdx) return;
    renderBevData(decoded);
    drawBevOverlay(frame);
    drawCameraOverlay(frame);
    updateReadout(decoded, frame);
  }

  function redrawCurrent() {
    const gIdx = currentGlobalIdx();
    const decoded = cache.get(gIdx);
    const frame = allFrames[gIdx];
    if (!decoded || !frame) return;
    renderBevData(decoded);
    drawBevOverlay(frame);
    drawCameraOverlay(frame);
    updateReadout(decoded, frame);
  }

  function handleBevPointer(ev, lock) {
    const box = el('bev-box');
    const rect = box.getBoundingClientRect();
    const fx = Math.max(0, Math.min(0.9999, (ev.clientX - rect.left) / rect.width));
    const fy = Math.max(0, Math.min(0.9999, (ev.clientY - rect.top) / rect.height));
    selCol = Math.floor(fx * gw);
    selRow = Math.floor(fy * gh);
    highlightedWp = -1;
    if (lock) lockedPoint = !lockedPoint;
    const gIdx = currentGlobalIdx();
    const decoded = cache.get(gIdx);
    if (decoded) {
      drawBevOverlay(allFrames[gIdx]);
      drawCameraOverlay(allFrames[gIdx]);
      updateReadout(decoded, allFrames[gIdx]);
    }
  }

  el('bev-box').addEventListener('mousemove', ev => { if (!lockedPoint) handleBevPointer(ev, false); });
  el('bev-box').addEventListener('click', ev => handleBevPointer(ev, true));

  el('prev').addEventListener('click', () => showFilteredPos(filteredPos - 1));
  el('next').addEventListener('click', () => showFilteredPos(filteredPos + 1));
  el('position').addEventListener('change', () => showFilteredPos(Number(el('position').value) - 1));
  document.addEventListener('keydown', ev => {
    if (ev.target && ev.target.tagName === 'INPUT') return;
    if (ev.key === 'ArrowLeft') showFilteredPos(filteredPos - 1);
    else if (ev.key === 'ArrowRight') showFilteredPos(filteredPos + 1);
  });

  document.querySelectorAll('input[name="bev-mode"]').forEach(r => r.addEventListener('change', redrawCurrent));
  el('mask-opacity').addEventListener('input', ev => {
    const v = Number(ev.target.value);
    el('mask-alpha').textContent = `${v}%`;
    el('img-cam-mask').style.opacity = v / 100;
  });
  el('show-wheels').addEventListener('change', redrawCurrent);
  el('show-rulers').addEventListener('change', redrawCurrent);
  el('show-preview').addEventListener('change', redrawCurrent);
  window.addEventListener('resize', redrawCurrent);

  if (window.lucide && window.lucide.createIcons) window.lucide.createIcons();
  buildFilterBar();
  initLut().then(() => showFilteredPos(0));
})();
