(() => {
  const manifest = window.STEP2_BEV_MANIFEST;
  const lutPayload = window.STEP2_BEV_LUT;
  if (!manifest || !manifest.frames || !manifest.frames.length) {
    document.body.innerHTML = '<p style="padding:20px">Missing Step 2 BEV manifest.</p>';
    return;
  }

  const el = id => document.getElementById(id);
  const frames = manifest.frames;
  const grid = manifest.grid_spec;
  const cal = manifest.calibration;
  const gh = manifest.bev_size[1];
  const gw = manifest.bev_size[0];
  const imgW = cal.image_size[0];
  const imgH = cal.image_size[1];

  const STATE_NAMES = ['unknown', 'occupied', 'inflated_margin', 'unreachable_free', 'safe_free'];
  const STATE_COLORS = [
    [15, 23, 42, 255],    // 0 unknown (dark slate)
    [153, 27, 27, 255],   // 1 occupied (deep crimson)
    [245, 158, 11, 255],  // 2 inflated margin (amber)
    [147, 51, 234, 255],  // 3 unreachable free (purple)
    [20, 184, 166, 255],  // 4 safe free (bright teal)
  ];

  const cache = new Map();
  const pending = new Map();
  let lut = null; // { mapX: Float32Array, mapY: Float32Array }
  let currentIdx = 0;
  let selRow = Math.floor(gh * 0.72);
  let selCol = Math.floor(gw * 0.5);
  let lockedPoint = false;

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

  window.__STEP2_FRAME_LOADED__ = async (idx, payload) => {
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

  function loadFrame(idx) {
    if (cache.has(idx)) return Promise.resolve(cache.get(idx));
    return new Promise(resolve => {
      const list = pending.get(idx);
      if (list) { list.push(resolve); return; }
      pending.set(idx, [resolve]);
      const s = document.createElement('script');
      s.src = frames[idx].data_js;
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

  function renderCalBanner() {
    const banner = el('cal-banner');
    const isCal = cal.calibration_status === 'CALIBRATED';
    banner.className = 'cal-banner' + (isCal ? ' calibrated' : '');
    const veh = cal.vehicle;
    if (isCal) {
      banner.textContent = `CALIBRATED CAMERA · RMS ${cal.intrinsics.rms_reprojection_error_px}px · height=${cal.extrinsics.camera_height_m}m, pitch=${cal.extrinsics.pitch_deg}° · car width=${(veh.width_m*1000).toFixed(0)}mm, inflation radius=${(veh.total_inflation_radius_m*100).toFixed(2)}cm`;
    } else {
      banner.innerHTML = `<strong>PROVISIONAL / UNCALIBRATED CAMERA POSE</strong> — Measured car width <strong>${(veh.width_m*1000).toFixed(0)} mm</strong> &amp; wheel Ø <strong>${(veh.wheel_diameter_m*100).toFixed(0)} cm</strong> (inflation = <strong>${(veh.total_inflation_radius_m*100).toFixed(2)} cm</strong>); nominal IMX708 lens &amp; provisional h=${cal.extrinsics.camera_height_m}m / pitch=${cal.extrinsics.pitch_deg}°. Run <code>calibrate_camera.py</code> with checkerboard photos to lock true metric calibration.`;
    }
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
    if (p < 0.35) {
      const t = p / 0.35;
      return [Math.round(30 + 40 * t), Math.round(41 + 45 * t), Math.round(59 + 65 * t), 255];
    }
    if (p <= 0.65) {
      return [245, 158, 11, 255];
    }
    const t = (p - 0.65) / 0.35;
    return [Math.round(52 - 36 * t), Math.round(211 - 26 * t), Math.round(153 - 24 * t), 255];
  }

  function renderBevData(data) {
    const mode = document.querySelector('[name=bev-mode]:checked').value;
    const canvas = el('canvas-bev-data');
    canvas.width = gw;
    canvas.height = gh;
    const ctx = canvas.getContext('2d');
    const imgData = ctx.createImageData(gw, gh);
    const dst = imgData.data;
    const reqR = cal.vehicle.total_inflation_radius_m;

    for (let i = 0; i < gw * gh; i++) {
      const st = data.state[i];
      let rgba;
      if (mode === 'states') {
        rgba = STATE_COLORS[st] || STATE_COLORS[0];
      } else if (mode === 'clearance') {
        rgba = st === 0 ? [15, 23, 42, 255] : clearanceColor(data.clrM[i], reqR);
      } else {
        rgba = st === 0 ? [15, 23, 42, 255] : probColor(data.probU8[i] / 255.0);
      }
      const p = i * 4;
      dst[p] = rgba[0]; dst[p + 1] = rgba[1]; dst[p + 2] = rgba[2]; dst[p + 3] = rgba[3];
    }
    ctx.putImageData(imgData, 0, 0);
  }

  function renderBevUi(f) {
    const canvas = el('canvas-bev-ui');
    const cw = 500, ch = 500;
    canvas.width = cw;
    canvas.height = ch;
    const ctx = canvas.getContext('2d');
    ctx.clearRect(0, 0, cw, ch);

    if (el('show-bev-grid').checked) {
      // 0.5m metric grid
      ctx.strokeStyle = 'rgba(255,255,255,0.16)';
      ctx.lineWidth = 1;
      for (let lat = -2.0; lat <= 2.001; lat += 0.5) {
        const [x] = metricToCanvas(lat, 0, cw, ch);
        ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, ch); ctx.stroke();
      }
      for (let fwd = 0.5; fwd <= 4.501; fwd += 0.5) {
        const [, y] = metricToCanvas(0, fwd, cw, ch);
        ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(cw, y); ctx.stroke();
      }
      // Centerline
      const [cx] = metricToCanvas(0, 0, cw, ch);
      ctx.strokeStyle = 'rgba(255,255,255,0.35)';
      ctx.setLineDash([4, 4]);
      ctx.beginPath(); ctx.moveTo(cx, 0); ctx.lineTo(cx, ch); ctx.stroke();
      ctx.setLineDash([]);

      // Distance labels
      ctx.fillStyle = 'rgba(255,255,255,0.82)';
      ctx.font = '11px ui-monospace, monospace';
      for (let fwd = 1.0; fwd <= 4.001; fwd += 1.0) {
        const [, y] = metricToCanvas(0, fwd, cw, ch);
        ctx.fillText(`${fwd.toFixed(0)}m`, 6, y - 4);
      }
      for (let lat = -2.0; lat <= 2.001; lat += 1.0) {
        const [x] = metricToCanvas(lat, 0, cw, ch);
        ctx.fillText(lat === 0 ? '0' : `${lat > 0 ? '+' : ''}${lat.toFixed(0)}m`, x + 3, 13);
      }

      // Camera blind-zone line
      const bz = f.bev_stats.blind_zone_forward_m;
      const [, bzy] = metricToCanvas(0, bz, cw, ch);
      ctx.strokeStyle = 'rgba(251, 191, 36, 0.7)';
      ctx.setLineDash([3, 3]);
      ctx.beginPath(); ctx.moveTo(0, bzy); ctx.lineTo(cw, bzy); ctx.stroke();
      ctx.setLineDash([]);

      // Car footprint box at bottom center (camera sits at forward=0; draw car footprint slightly behind/at 0)
      const hw = cal.vehicle.width_m / 2.0;
      const inf = cal.vehicle.total_inflation_radius_m;
      const [xInfL, yTop] = metricToCanvas(-inf, 0.08, cw, ch);
      const [xInfR, yBot] = metricToCanvas(inf, 0.0, cw, ch);
      ctx.strokeStyle = 'rgba(245, 158, 11, 0.85)';
      ctx.lineWidth = 1.5;
      ctx.strokeRect(xInfL, yTop, xInfR - xInfL, yBot - yTop);

      const [xCarL] = metricToCanvas(-hw, 0.08, cw, ch);
      const [xCarR] = metricToCanvas(hw, 0.0, cw, ch);
      ctx.fillStyle = 'rgba(255, 255, 255, 0.92)';
      ctx.fillRect(xCarL, yTop + 2, xCarR - xCarL, yBot - yTop - 2);
      ctx.strokeStyle = '#0f172a';
      ctx.strokeRect(xCarL, yTop + 2, xCarR - xCarL, yBot - yTop - 2);
    }

    // Selected BEV crosshair
    const [lat, fwd] = cellToMetric(selRow, selCol);
    const [px, py] = metricToCanvas(lat, fwd, cw, ch);
    ctx.strokeStyle = '#ffffff';
    ctx.lineWidth = 3;
    ctx.beginPath();
    ctx.moveTo(px - 10, py); ctx.lineTo(px + 10, py);
    ctx.moveTo(px, py - 10); ctx.lineTo(px, py + 10);
    ctx.stroke();
    ctx.strokeStyle = '#ff5722';
    ctx.lineWidth = 1.6;
    ctx.beginPath();
    ctx.moveTo(px - 10, py); ctx.lineTo(px + 10, py);
    ctx.moveTo(px, py - 10); ctx.lineTo(px, py + 10);
    ctx.stroke();
  }

  function renderCameraOverlay() {
    const canvas = el('canvas-cam');
    canvas.width = imgW;
    canvas.height = imgH;
    const ctx = canvas.getContext('2d');
    ctx.clearRect(0, 0, imgW, imgH);

    if (el('show-rulers').checked && manifest.camera_rulers) {
      // Distance lines (0.5m, 1m, 2m, 3m, 4m)
      ctx.lineWidth = 2;
      ctx.font = 'bold 16px ui-monospace, monospace';
      for (const ring of manifest.camera_rulers.distance_lines) {
        if (!ring.pts.length) continue;
        ctx.strokeStyle = 'rgba(255, 255, 255, 0.78)';
        ctx.beginPath();
        ring.pts.forEach(([u, v], i) => i === 0 ? ctx.moveTo(u, v) : ctx.lineTo(u, v));
        ctx.stroke();
        const mid = ring.pts[Math.floor(ring.pts.length / 2)];
        ctx.fillStyle = 'rgba(15, 23, 42, 0.78)';
        ctx.fillRect(mid[0] - 26, mid[1] - 22, 52, 20);
        ctx.fillStyle = '#fef08a';
        ctx.fillText(`${ring.forward_m}m`, mid[0] - 21, mid[1] - 7);
      }
      // Car width rails & inflation rails
      for (const rail of manifest.camera_rulers.rails) {
        if (!rail.pts.length) continue;
        ctx.strokeStyle = rail.kind === 'car' ? 'rgba(255, 255, 255, 0.9)' : 'rgba(245, 158, 11, 0.85)';
        ctx.lineWidth = rail.kind === 'car' ? 2.5 : 2;
        if (rail.kind !== 'car') ctx.setLineDash([8, 6]);
        ctx.beginPath();
        rail.pts.forEach(([u, v], i) => i === 0 ? ctx.moveTo(u, v) : ctx.lineTo(u, v));
        ctx.stroke();
        ctx.setLineDash([]);
      }
    }

    // Highlight matching camera pixel for selected BEV cell
    if (lut) {
      const idx = selRow * gw + selCol;
      const u = lut.mapX[idx];
      const v = lut.mapY[idx];
      if (u >= 0 && v >= 0) {
        ctx.strokeStyle = '#ffffff';
        ctx.lineWidth = 5;
        ctx.beginPath(); ctx.arc(u, v, 11, 0, Math.PI * 2); ctx.stroke();
        ctx.strokeStyle = '#ff5722';
        ctx.lineWidth = 2.5;
        ctx.beginPath(); ctx.arc(u, v, 11, 0, Math.PI * 2); ctx.stroke();
      }
    }
  }

  function updateReadout(data) {
    const idx = selRow * gw + selCol;
    const [lat, fwd] = cellToMetric(selRow, selCol);
    const st = data.state[idx];
    const clr = data.clrM[idx];
    const prob = data.probU8[idx] / 255.0;
    const reqR = cal.vehicle.total_inflation_radius_m;

    el('r-metric').textContent = `fwd ${fwd.toFixed(2)} m · lat ${lat >= 0 ? '+' : ''}${lat.toFixed(2)} m`;
    el('r-cell').textContent = `BEV cell (row ${selRow}, col ${selCol}) · ${lat < 0 ? 'left' : lat > 0 ? 'right' : 'center'}`;

    if (lut && lut.mapX[idx] >= 0) {
      el('r-cam-px').textContent = `(u=${lut.mapX[idx]}, v=${lut.mapY[idx]})`;
      el('r-fov').textContent = 'Inside camera ground FOV';
    } else {
      el('r-cam-px').textContent = 'Outside FOV';
      el('r-fov').textContent = 'Blind zone or outside lens bounds';
    }

    el('r-state').textContent = STATE_NAMES[st] || 'unknown';
    el('r-req').textContent = `Safe requires clearance ≥ ${(reqR * 100).toFixed(2)} cm`;
    el('r-clr').textContent = st === 0 ? '—' : `${clr.toFixed(3)} m (${(clr * 100).toFixed(1)} cm)`;
    el('r-clr-note').textContent = st === 0 ? 'Unknown space' : (clr >= reqR ? 'Fits vehicle + safety margin' : 'Too close to edge for vehicle center');
    el('r-prob').textContent = st === 0 ? '—' : prob.toFixed(3);
  }

  function renderTables(f) {
    const s = f.bev_stats;
    el('slices-body').innerHTML = s.width_slices.map(sl => `
      <tr>
        <td><strong>${sl.forward_m.toFixed(1)} m</strong></td>
        <td>${sl.raw_width_m > 0 ? sl.raw_width_m.toFixed(2) + ' m' : '—'}</td>
        <td>${sl.safe_width_m > 0 ? sl.safe_width_m.toFixed(2) + ' m' : '—'}</td>
        <td>${sl.safe_center_lateral_m != null ? (sl.safe_center_lateral_m >= 0 ? '+' : '') + sl.safe_center_lateral_m.toFixed(2) + ' m' : '—'}</td>
      </tr>
    `).join('');

    const veh = cal.vehicle;
    el('geom-stats').innerHTML = [
      ['Geometry valid', s.geometry_valid ? 'YES' : `NO (${s.invalid_reason})`],
      ['Reachable forward span', `${s.min_reachable_forward_m.toFixed(2)} → ${s.max_reachable_forward_m.toFixed(2)} m`],
      ['Reachable length', `${s.reachable_length_m.toFixed(2)} m`],
      ['Max safe clearance', `${s.max_safe_clearance_m.toFixed(2)} m`],
      ['Mean safe P(sidewalk)', s.mean_safe_p_sidewalk.toFixed(4)],
      ['Camera blind zone', `0.00 → ${s.blind_zone_forward_m.toFixed(2)} m`],
      ['Vehicle width (measured)', `${(veh.width_m * 1000).toFixed(0)} mm (half ${(veh.width_m*500).toFixed(1)} mm)`],
      ['Total inflation radius', `${(veh.total_inflation_radius_m * 100).toFixed(2)} cm`],
      ['Safe / margin cells', `${s.safe_free_cells.toLocaleString()} / ${s.inflated_margin_cells.toLocaleString()}`],
      ['BEV remap + inflation time', `${s.bev_stage_ms.toFixed(2)} ms`],
    ].map(([k, v]) => `<div class="stat-box"><div class="k">${k}</div><div class="v">${v}</div></div>`).join('');
  }

  async function showFrame(idx) {
    currentIdx = Math.max(0, Math.min(frames.length - 1, Math.trunc(idx) || 0));
    const f = frames[currentIdx];
    const s = f.bev_stats;

    el('position').value = currentIdx + 1;
    el('position').max = frames.length;
    el('total').textContent = `/ ${frames.length}`;
    el('prev').disabled = currentIdx === 0;
    el('next').disabled = currentIdx === frames.length - 1;

    el('frame-pill').textContent = `Viewer #${f.viewer_index}`;
    el('valid-pill').textContent = s.geometry_valid ? `VALID · ${s.reachable_length_m.toFixed(2)}m reach` : `INVALID · ${s.invalid_reason}`;
    el('valid-pill').className = 'pill ' + (s.geometry_valid ? 'ok' : 'bad');
    el('timing-pill').textContent = `BEV ${s.bev_stage_ms.toFixed(2)} ms`;
    el('filename').textContent = `${f.name} · run: ${f.recording_run} · batch: ${manifest.batch}`;

    el('img-cam').src = f.image;
    el('img-cam-mask').src = f.cleaned_overlay;
    el('img-cam-mask').style.opacity = Number(el('mask-opacity').value) / 100;
    renderTables(f);

    const data = await loadFrame(currentIdx);
    if (frames[currentIdx].id !== f.id) return;
    renderBevData(data);
    renderBevUi(f);
    renderCameraOverlay();
    updateReadout(data);
  }

  function pickBevCell(e) {
    const rect = el('bev-box').getBoundingClientRect();
    const rx = Math.max(0, Math.min(0.9999, (e.clientX - rect.left) / rect.width));
    const ry = Math.max(0, Math.min(0.9999, (e.clientY - rect.top) / rect.height));
    selCol = Math.floor(rx * gw);
    selRow = Math.floor(ry * gh);
    const data = cache.get(currentIdx);
    if (!data) return;
    renderBevUi(frames[currentIdx]);
    renderCameraOverlay();
    updateReadout(data);
  }

  el('bev-box').addEventListener('pointermove', e => { if (!lockedPoint) pickBevCell(e); });
  el('bev-box').addEventListener('click', e => { lockedPoint = !lockedPoint; pickBevCell(e); });

  el('prev').onclick = () => showFrame(currentIdx - 1);
  el('next').onclick = () => showFrame(currentIdx + 1);
  el('position').onchange = e => showFrame(Number(e.target.value) - 1);
  el('mask-opacity').oninput = () => {
    el('mask-alpha').textContent = el('mask-opacity').value + '%';
    el('img-cam-mask').style.opacity = Number(el('mask-opacity').value) / 100;
  };
  el('show-rulers').onchange = renderCameraOverlay;
  el('show-bev-grid').onchange = () => renderBevUi(frames[currentIdx]);
  document.querySelectorAll('[name=bev-mode]').forEach(r => r.onchange = () => {
    const data = cache.get(currentIdx);
    if (data) renderBevData(data);
  });

  document.addEventListener('keydown', e => {
    if (e.target.closest('input, select')) return;
    if (e.key === 'ArrowLeft') { e.preventDefault(); showFrame(currentIdx - 1); }
    else if (e.key === 'ArrowRight') { e.preventDefault(); showFrame(currentIdx + 1); }
  });

  if (window.lucide) lucide.createIcons();
  renderCalBanner();
  initLut().then(() => showFrame(0));
})();
