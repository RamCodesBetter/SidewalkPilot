(() => {
  const manifest = window.STEP1_VIEWER_MANIFEST;
  if (!manifest || !manifest.frames || !manifest.frames.length) {
    document.body.innerHTML = '<p style="padding:20px">Missing Step 1 viewer manifest.</p>';
    return;
  }

  const el = id => document.getElementById(id);
  const frames = manifest.frames;
  const cache = new Map(); // frameIndex -> { w, h, l0: Float32Array, l1: Float32Array, cleaned: Uint8Array, raw: Uint8Array }
  const pendingResolvers = new Map();

  let currentIdx = 0;
  let zoom = 1;
  let inspectX = 120;
  let inspectY = 690;
  let hoverCellKey = null;
  let currentGridCells = [];

  const OVERLAY_LABELS = {
    cleaned: 'Cleaned Mask Over Image',
    raw: 'Raw argmax(softmax) Over Image',
    diff: 'Step 1 Cleanup Diff (Green = Added, Red = Removed)',
    heatmap: 'softmax() P(sidewalk) Confidence Heatmap',
    'mask-only': 'Cleaned Mask Only (Dark Background)',
  };

  window.__STEP1_FRAME_LOADED__ = async (idx, payload) => {
    try {
      const decoded = await decodeFramePayload(payload);
      cache.set(idx, decoded);
      const resolvers = pendingResolvers.get(idx) || [];
      pendingResolvers.delete(idx);
      for (const fn of resolvers) fn(decoded);
    } catch (err) {
      console.error('Failed decoding frame payload', idx, err);
      el('loading').textContent = 'Failed to decode logit tensor: ' + err.message;
      el('loading').classList.add('show');
    }
  };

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

  async function decodeFramePayload(payload) {
    const [w, h] = payload.logit_size; // [960, 540]
    const scale = payload.logit_scale || 1000;
    const rawBytes = await gunzipBytes(b64ToBytes(payload.logits_delta_gzip_b64));
    const view = new DataView(rawBytes.buffer, rawBytes.byteOffset, rawBytes.byteLength);
    const plane = w * h;
    const l0 = new Float32Array(plane);
    const l1 = new Float32Array(plane);

    // Channel 0: undo horizontal int16 delta encoding
    let off = 0;
    for (let y = 0; y < h; y++) {
      let acc = 0;
      const row = y * w;
      for (let x = 0; x < w; x++) {
        acc += view.getInt16(off, true);
        off += 2;
        l0[row + x] = acc / scale;
      }
    }
    // Channel 1
    for (let y = 0; y < h; y++) {
      let acc = 0;
      const row = y * w;
      for (let x = 0; x < w; x++) {
        acc += view.getInt16(off, true);
        off += 2;
        l1[row + x] = acc / scale;
      }
    }

    // Decode packed RLE for cleaned mask (at native 1280x720)
    const [nw, nh] = payload.native_size;
    const cleaned = decodeBinaryRle(payload.cleaned_rle, nw * nh);
    return { w, h, nw, nh, l0, l1, cleaned };
  }

  function decodeBinaryRle(rle, total) {
    const out = new Uint8Array(total);
    let pos = 0;
    let val = rle.start;
    for (let i = 0; i < rle.runs.length; i++) {
      const len = rle.runs[i];
      if (val) out.fill(1, pos, pos + len);
      pos += len;
      val = val ? 0 : 1;
    }
    return out;
  }

  function loadFrameData(idx) {
    if (cache.has(idx)) return Promise.resolve(cache.get(idx));
    return new Promise(resolve => {
      const list = pendingResolvers.get(idx);
      if (list) {
        list.push(resolve);
        return;
      }
      pendingResolvers.set(idx, [resolve]);
      const script = document.createElement('script');
      script.src = frames[idx].data_js;
      script.onerror = () => {
        el('loading').textContent = 'Could not load ' + frames[idx].data_js;
        el('loading').classList.add('show');
      };
      document.body.appendChild(script);
    });
  }

  // Exact bilinear interpolation matching cv2.INTER_LINEAR / PyTorch align_corners=False
  function sampleNativePixel(tensor, x, y) {
    const { w, h, nw, nh, l0, l1, cleaned } = tensor;
    const cx = Math.max(0, Math.min(nw - 1, Math.round(x)));
    const cy = Math.max(0, Math.min(nh - 1, Math.round(y)));

    let sx = (cx + 0.5) * (w / nw) - 0.5;
    let sy = (cy + 0.5) * (h / nh) - 0.5;
    sx = Math.max(0, Math.min(w - 1, sx));
    sy = Math.max(0, Math.min(h - 1, sy));

    const x0 = Math.floor(sx), y0 = Math.floor(sy);
    const x1 = Math.min(w - 1, x0 + 1), y1 = Math.min(h - 1, y0 + 1);
    const fx = sx - x0, fy = sy - y0;

    const i00 = y0 * w + x0;
    const i10 = y0 * w + x1;
    const i01 = y1 * w + x0;
    const i11 = y1 * w + x1;

    const w00 = (1 - fx) * (1 - fy);
    const w10 = fx * (1 - fy);
    const w01 = (1 - fx) * fy;
    const w11 = fx * fy;

    const v0 = l0[i00] * w00 + l0[i10] * w10 + l0[i01] * w01 + l0[i11] * w11;
    const v1 = l1[i00] * w00 + l1[i10] * w10 + l1[i01] * w01 + l1[i11] * w11;

    const m = Math.max(v0, v1);
    const e0 = Math.exp(v0 - m);
    const e1 = Math.exp(v1 - m);
    const denom = e0 + e1;
    const p0 = e0 / denom;
    const p1 = e1 / denom;
    const rawCls = v1 > v0 ? 1 : 0;
    const cleanCls = cleaned[cy * nw + cx];
    const eps = 1e-7;
    const entropy = -(Math.max(p0, eps) * Math.log(Math.max(p0, eps)) + Math.max(p1, eps) * Math.log(Math.max(p1, eps)));

    return {
      x: cx, y: cy, sx, sy,
      l0: v0, l1: v1,
      p0, p1,
      rawCls, cleanCls,
      flip: cleanCls - rawCls, // +1 added, -1 removed, 0 same
      margin: Math.abs(p1 - p0),
      entropy,
    };
  }

  function logitBgColor(diff) {
    // diff = l1 - l0
    const t = Math.max(-1, Math.min(1, diff / 4.0));
    if (t >= 0) {
      const a = 0.08 + 0.28 * t;
      return `rgba(41, 121, 255, ${a.toFixed(3)})`;
    } else {
      const a = 0.06 + 0.22 * (-t);
      return `rgba(100, 116, 139, ${a.toFixed(3)})`;
    }
  }

  function softmaxBgColor(p1) {
    if (p1 >= 0.35 && p1 <= 0.65) {
      const dist = 1 - Math.abs(p1 - 0.5) / 0.15;
      return `rgba(245, 158, 11, ${(0.18 + 0.34 * dist).toFixed(3)})`;
    }
    if (p1 > 0.65) {
      const t = (p1 - 0.65) / 0.35;
      return `rgba(16, 185, 129, ${(0.10 + 0.28 * t).toFixed(3)})`;
    }
    const t = (0.35 - p1) / 0.35;
    return `rgba(100, 116, 139, ${(0.08 + 0.22 * t).toFixed(3)})`;
  }

  function argmaxBgColor(rawCls, flip) {
    if (flip === 1) return 'rgba(16, 185, 129, 0.28)';
    if (flip === -1) return 'rgba(239, 68, 68, 0.25)';
    return rawCls === 1 ? 'rgba(41, 121, 255, 0.22)' : 'rgba(148, 163, 184, 0.16)';
  }

  function fmt(n, digits = 2) {
    const s = n.toFixed(digits);
    return n >= 0 ? '+' + s : s;
  }

  function updateMathCard(sample) {
    el('m-coord').textContent = `(${sample.x}, ${sample.y})`;
    el('m-model-coord').textContent = `model 960×540: (${sample.sx.toFixed(2)}, ${sample.sy.toFixed(2)})`;
    el('m-logits').textContent = `[${fmt(sample.l0, 3)}, ${fmt(sample.l1, 3)}]`;
    el('m-diff').textContent = `l₁ − l₀ = ${fmt(sample.l1 - sample.l0, 3)} (${sample.l1 > sample.l0 ? 'l₁ > l₀ → sidewalk' : 'l₀ ≥ l₁ → bg'})`;
    el('m-softmax').textContent = `[${sample.p0.toFixed(4)}, ${sample.p1.toFixed(4)}]`;
    el('m-uncert').textContent = `margin = ${sample.margin.toFixed(3)} · entropy = ${sample.entropy.toFixed(3)} nats`;

    const rawTag = sample.rawCls === 1
      ? '<span class="badge-cls1">1 (sidewalk)</span>'
      : '<span class="badge-cls0">0 (bg)</span>';
    let cleanTag = sample.cleanCls === 1
      ? '<span class="badge-cls1">1</span>'
      : '<span class="badge-cls0">0</span>';
    let note = 'Unchanged by Step 1 cleanup';
    if (sample.flip === 1) {
      cleanTag = '<span class="badge-flip-add">1 (+cleaned)</span>';
      note = 'Filled by Step 1 cleanup (raw argmax was 0)';
    } else if (sample.flip === -1) {
      cleanTag = '<span class="badge-flip-rem">0 (−removed)</span>';
      note = 'Removed as detached speck by Step 1 cleanup';
    }
    el('m-argmax').innerHTML = `${rawTag} → ${cleanTag}`;
    el('m-cleanup-note').textContent = note;
  }

  function buildGrids(tensor) {
    const gridMode = document.querySelector('[name=grid-mode]:checked').value;
    const stride = Number(el('patch-stride').value) || 1;
    el('stride-wrap').style.display = gridMode === 'patch' ? 'inline-flex' : 'none';

    let xs = [], ys = [];
    let centerRow = -1, centerCol = -1;
    const isCoarse = gridMode === 'coarse';

    if (isCoarse) {
      const cols = 16, rows = 9;
      for (let c = 0; c < cols; c++) xs.push(Math.round((c + 0.5) * (tensor.nw / cols)));
      for (let r = 0; r < rows; r++) ys.push(Math.round((r + 0.5) * (tensor.nh / rows)));
      centerCol = Math.min(cols - 1, Math.floor((inspectX / tensor.nw) * cols));
      centerRow = Math.min(rows - 1, Math.floor((inspectY / tensor.nh) * rows));
    } else {
      const half = 4; // 9x9
      for (let dc = -half; dc <= half; dc++) {
        xs.push(Math.max(0, Math.min(tensor.nw - 1, inspectX + dc * stride)));
      }
      for (let dr = -half; dr <= half; dr++) {
        ys.push(Math.max(0, Math.min(tensor.nh - 1, inspectY + dr * stride)));
      }
      centerRow = half;
      centerCol = half;
    }

    const samples = ys.map(y => xs.map(x => sampleNativePixel(tensor, x, y)));
    currentGridCells = samples;

    function renderTable(kind) {
      const cls = isCoarse ? 'num-grid coarse' : 'num-grid';
      let html = `<table class="${cls}"><thead><tr><th>y\\x</th>`;
      for (let c = 0; c < xs.length; c++) html += `<th>${xs[c]}</th>`;
      html += '</tr></thead><tbody>';

      for (let r = 0; r < ys.length; r++) {
        html += `<tr><th>${ys[r]}</th>`;
        for (let c = 0; c < xs.length; c++) {
          const s = samples[r][c];
          const key = `${r},${c}`;
          const classes = [];
          if (r === centerRow && c === centerCol) classes.push('center-cell');
          if (hoverCellKey === key) classes.push('hover-cell');

          let bg = '', content = '';
          if (kind === 'logits') {
            bg = logitBgColor(s.l1 - s.l0);
            content = `<span class="top-num">${fmt(s.l0, 1)}</span><span class="bot-num">${fmt(s.l1, 1)}</span>`;
          } else if (kind === 'softmax') {
            bg = softmaxBgColor(s.p1);
            content = `<span class="top-num">${s.p0.toFixed(2)}</span><span class="bot-num">${s.p1.toFixed(2)}</span>`;
          } else {
            bg = argmaxBgColor(s.rawCls, s.flip);
            const dot = s.flip === 1
              ? '<span class="flip-dot add">+</span>'
              : s.flip === -1 ? '<span class="flip-dot rem">−</span>' : '';
            content = `<span class="bot-num">${s.rawCls}</span>${dot}`;
          }
          html += `<td data-r="${r}" data-c="${c}" class="${classes.join(' ')}" style="background:${bg}" title="(${s.x}, ${s.y}) l=[${s.l0.toFixed(3)}, ${s.l1.toFixed(3)}] P=[${s.p0.toFixed(4)}, ${s.p1.toFixed(4)}] raw=${s.rawCls} clean=${s.cleanCls}">${content}</td>`;
        }
        html += '</tr>';
      }
      html += '</tbody></table>';
      return html;
    }

    el('grid-logits').innerHTML = renderTable('logits');
    el('grid-softmax').innerHTML = renderTable('softmax');
    el('grid-argmax').innerHTML = renderTable('argmax');

    for (const containerId of ['grid-logits', 'grid-softmax', 'grid-argmax']) {
      const container = el(containerId);
      container.querySelectorAll('td').forEach(td => {
        td.addEventListener('mouseenter', () => {
          const r = Number(td.dataset.r), c = Number(td.dataset.c);
          setHoverCell(r, c);
          updateMathCard(currentGridCells[r][c]);
        });
        td.addEventListener('mouseleave', () => {
          setHoverCell(-1, -1);
          updateMathCard(sampleNativePixel(tensor, inspectX, inspectY));
        });
        td.addEventListener('click', () => {
          const r = Number(td.dataset.r), c = Number(td.dataset.c);
          const s = currentGridCells[r][c];
          inspectX = s.x;
          inspectY = s.y;
          if (isCoarse) {
            document.querySelector('[name=grid-mode][value=patch]').checked = true;
          }
          renderInspection(tensor);
        });
      });
    }
  }

  function setHoverCell(r, c) {
    hoverCellKey = r >= 0 ? `${r},${c}` : null;
    document.querySelectorAll('table.num-grid td.hover-cell').forEach(td => td.classList.remove('hover-cell'));
    if (r >= 0) {
      document.querySelectorAll(`table.num-grid td[data-r="${r}"][data-c="${c}"]`).forEach(td => td.classList.add('hover-cell'));
    }
  }

  function drawOverlayCanvas(canvas, nw, nh) {
    canvas.width = nw;
    canvas.height = nh;
    const ctx = canvas.getContext('2d');
    ctx.clearRect(0, 0, nw, nh);

    const gridMode = document.querySelector('[name=grid-mode]:checked').value;
    const showCoarse = el('show-coarse-lines').checked || gridMode === 'coarse';

    if (showCoarse) {
      ctx.strokeStyle = 'rgba(255, 255, 255, 0.35)';
      ctx.lineWidth = 1.5;
      for (let c = 1; c < 16; c++) {
        const x = (c * nw) / 16;
        ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, nh); ctx.stroke();
      }
      for (let r = 1; r < 9; r++) {
        const y = (r * nh) / 9;
        ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(nw, y); ctx.stroke();
      }
    }

    if (gridMode === 'coarse') {
      const col = Math.min(15, Math.floor((inspectX / nw) * 16));
      const row = Math.min(8, Math.floor((inspectY / nh) * 9));
      ctx.strokeStyle = '#ff6b2b';
      ctx.lineWidth = 4;
      ctx.strokeRect((col * nw) / 16, (row * nh) / 9, nw / 16, nh / 9);
    } else {
      const stride = Number(el('patch-stride').value) || 1;
      const halfSpan = Math.max(10, 4.5 * stride);
      ctx.strokeStyle = 'rgba(255, 255, 255, 0.9)';
      ctx.lineWidth = 3;
      ctx.strokeRect(inspectX - halfSpan, inspectY - halfSpan, halfSpan * 2, halfSpan * 2);
      ctx.strokeStyle = '#ff6b2b';
      ctx.lineWidth = 2;
      ctx.strokeRect(inspectX - halfSpan, inspectY - halfSpan, halfSpan * 2, halfSpan * 2);
    }

    // Crosshair at exact (inspectX, inspectY)
    ctx.strokeStyle = '#ff6b2b';
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(inspectX - 18, inspectY); ctx.lineTo(inspectX - 4, inspectY);
    ctx.moveTo(inspectX + 4, inspectY); ctx.lineTo(inspectX + 18, inspectY);
    ctx.moveTo(inspectX, inspectY - 18); ctx.lineTo(inspectX, inspectY - 4);
    ctx.moveTo(inspectX, inspectY + 4); ctx.lineTo(inspectX, inspectY + 18);
    ctx.stroke();
  }

  function renderInspection(tensor) {
    const sample = sampleNativePixel(tensor, inspectX, inspectY);
    updateMathCard(sample);
    buildGrids(tensor);
    drawOverlayCanvas(el('canvas-orig'), tensor.nw, tensor.nh);
    drawOverlayCanvas(el('canvas-mask'), tensor.nw, tensor.nh);
  }

  function updateDisplayLayers() {
    const f = frames[currentIdx];
    const mode = document.querySelector('[name=overlay-mode]:checked').value;
    const alpha = Number(el('opacity').value) / 100;

    el('alpha').textContent = el('opacity').value + '%';
    el('scale').textContent = Math.round(zoom * 100) + '%';
    el('mask-heading').textContent = OVERLAY_LABELS[mode] || 'Mask Over Image';

    el('img-base').style.visibility = mode === 'mask-only' ? 'hidden' : 'visible';
    el('opacity').disabled = mode === 'mask-only';
    el('img-layer').style.opacity = mode === 'mask-only' ? 1 : alpha;

    if (mode === 'raw') el('img-layer').src = f.overlays.raw;
    else if (mode === 'cleaned' || mode === 'mask-only') el('img-layer').src = f.overlays.cleaned;
    else if (mode === 'diff') el('img-layer').src = f.overlays.diff;
    else if (mode === 'heatmap') el('img-layer').src = f.overlays.heatmap;

    for (const box of [el('box-orig'), el('box-mask')]) {
      box.style.width = `${zoom * 100}%`;
    }
    el('zoom-out').disabled = zoom <= 1;
    el('zoom-in').disabled = zoom >= 3;
  }

  function renderStats(f) {
    const s = f.decode_stats;
    const c = f.cleanup.counts;
    const pct = v => (v * 100).toFixed(1) + '%';

    el('uncertainty-stats').innerHTML = [
      ['Raw sidewalk share', pct(s.raw_sidewalk_fraction)],
      ['Cleaned sidewalk share', pct(c.cleaned_sidewalk_fraction)],
      ['Borderline px (0.35–0.65)', s.borderline_pixels_35_65.toLocaleString()],
      ['Mean sidewalk P(sw)', s.sidewalk_mean_prob != null ? s.sidewalk_mean_prob.toFixed(4) : '—'],
      ['Boundary mean conf', s.boundary_mean_confidence != null ? s.boundary_mean_confidence.toFixed(4) : '—'],
      ['Boundary entropy (nats)', s.boundary_mean_entropy_nats != null ? s.boundary_mean_entropy_nats.toFixed(4) : '—'],
    ].map(([k, v]) => `<div class="stat-box"><div class="k">${k}</div><div class="v">${v}</div></div>`).join('');

    el('cleanup-stats').innerHTML = [
      ['Total added (+1)', `+${c.total_added_px.toLocaleString()} px`],
      ['Total removed (-1)', `−${c.total_removed_px.toLocaleString()} px`],
      ['Bottom strip (≤12px)', `${c.bottom_strip_filled_px.toLocaleString()} px`],
      ['Bottom shadow/blur', `${c.bottom_foreground_filled_px.toLocaleString()} px`],
      ['Interior holes', `${c.interior_holes_filled_px.toLocaleString()} px`],
      ['Joints (horiz/side)', `${(c.expansion_joints_filled_px + c.side_joints_filled_px).toLocaleString()} px`],
      ['Kept bottom grass', `${c.kept_bottom_grass_px.toLocaleString()} px`],
    ].map(([k, v]) => `<div class="stat-box"><div class="k">${k}</div><div class="v">${v}</div></div>`).join('');

    const list = el('event-list');
    if (!f.cleanup.events.length) {
      list.innerHTML = '<li><span class="detail">No cleanup regions triggered on this frame.</span></li>';
      return;
    }
    list.innerHTML = f.cleanup.events.map((ev, i) => {
      const cls = ev.action.startsWith('fill') ? 'fill' : ev.action.startsWith('remove') ? 'rem' : 'keep';
      const [x, y, cw, ch] = ev.bbox;
      return `<li data-ev="${i}">
        <span class="act ${cls}">${ev.action}</span>
        <span class="detail">area=${ev.area.toLocaleString()}px · med P(sw)=${ev.median_p_sidewalk} · bbox=(${x},${y},${cw}×${ch})</span>
      </li>`;
    }).join('');
    list.querySelectorAll('li[data-ev]').forEach(li => {
      li.addEventListener('click', () => {
        const ev = f.cleanup.events[Number(li.dataset.ev)];
        const [x, y, cw, ch] = ev.bbox;
        inspectX = Math.round(x + cw / 2);
        inspectY = Math.round(y + ch / 2);
        const tensor = cache.get(currentIdx);
        if (tensor) renderInspection(tensor);
      });
    });
  }

  function renderHotspots(f) {
    const bar = el('hotspots');
    bar.innerHTML = '<span class="label">Inspect hotspots:</span>';
    f.hotspots.forEach((hp, i) => {
      const btn = document.createElement('button');
      btn.className = 'chip' + (i === 0 ? ' active' : '');
      btn.textContent = `${hp.label} (${hp.x}, ${hp.y})`;
      btn.onclick = () => {
        bar.querySelectorAll('.chip').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        inspectX = hp.x;
        inspectY = hp.y;
        const tensor = cache.get(currentIdx);
        if (tensor) renderInspection(tensor);
      };
      bar.appendChild(btn);
    });
  }

  async function showFrame(idx) {
    currentIdx = Math.max(0, Math.min(frames.length - 1, Math.trunc(idx) || 0));
    const f = frames[currentIdx];

    el('position').value = currentIdx + 1;
    el('position').max = frames.length;
    el('total').textContent = `/ ${frames.length}`;
    el('prev').disabled = currentIdx === 0;
    el('next').disabled = currentIdx === frames.length - 1;

    el('category-pill').textContent = `Viewer #${f.viewer_index} · ${f.category}`;
    el('model-pill').textContent = `${manifest.model.name} (ep ${manifest.model.epoch})`;
    el('parity-pill').textContent = `ONNX vs saved mask: ${f.parity_diff_pixels} diff px`;
    el('filename').textContent = `${f.name} · run: ${f.recording_run} · id: ${f.id.slice(0, 12)}…`;
    el('mask-sub').textContent = `+${f.cleanup.counts.total_added_px.toLocaleString()} added / −${f.cleanup.counts.total_removed_px.toLocaleString()} removed`;

    el('img-orig').src = f.image;
    el('img-base').src = f.image;
    updateDisplayLayers();
    renderStats(f);
    renderHotspots(f);

    // Default inspection point = first hotspot on this frame
    if (f.hotspots && f.hotspots.length) {
      inspectX = f.hotspots[0].x;
      inspectY = f.hotspots[0].y;
    }

    el('loading').textContent = `Loading full 960×540 logit tensor for Viewer #${f.viewer_index}…`;
    el('loading').classList.add('show');
    const tensor = await loadFrameData(currentIdx);
    if (frames[currentIdx].id !== f.id) return; // navigated away while loading
    el('loading').classList.remove('show');
    renderInspection(tensor);
  }

  function handleImageClick(e, box) {
    const tensor = cache.get(currentIdx);
    if (!tensor) return;
    const rect = box.getBoundingClientRect();
    const rx = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    const ry = Math.max(0, Math.min(1, (e.clientY - rect.top) / rect.height));
    inspectX = Math.round(rx * (tensor.nw - 1));
    inspectY = Math.round(ry * (tensor.nh - 1));
    el('hotspots').querySelectorAll('.chip').forEach(b => b.classList.remove('active'));
    renderInspection(tensor);
  }

  // Wire image clicking & dragging
  for (const box of [el('box-orig'), el('box-mask')]) {
    let dragging = false;
    box.addEventListener('pointerdown', e => {
      dragging = true;
      handleImageClick(e, box);
    });
    box.addEventListener('pointermove', e => {
      if (dragging) handleImageClick(e, box);
    });
    window.addEventListener('pointerup', () => { dragging = false; });
  }

  // Synchronized scroll between original and mask stages when zoomed
  let syncing = false;
  function syncScroll(src, dst) {
    src.addEventListener('scroll', () => {
      if (syncing) return;
      syncing = true;
      dst.scrollLeft = src.scrollLeft;
      dst.scrollTop = src.scrollTop;
      syncing = false;
    });
  }
  syncScroll(el('stage-orig'), el('stage-mask'));
  syncScroll(el('stage-mask'), el('stage-orig'));

  // Controls
  el('prev').onclick = () => showFrame(currentIdx - 1);
  el('next').onclick = () => showFrame(currentIdx + 1);
  el('position').onchange = e => showFrame(Number(e.target.value) - 1);
  el('opacity').oninput = updateDisplayLayers;
  el('zoom-out').onclick = () => { zoom = Math.max(1, zoom - 0.5); updateDisplayLayers(); };
  el('zoom-in').onclick = () => { zoom = Math.min(3, zoom + 0.5); updateDisplayLayers(); };
  document.querySelectorAll('[name=overlay-mode]').forEach(r => r.onchange = updateDisplayLayers);
  document.querySelectorAll('[name=grid-mode]').forEach(r => r.onchange = () => {
    const t = cache.get(currentIdx);
    if (t) renderInspection(t);
  });
  el('patch-stride').onchange = () => {
    const t = cache.get(currentIdx);
    if (t) renderInspection(t);
  };
  el('show-coarse-lines').onchange = () => {
    const t = cache.get(currentIdx);
    if (t) renderInspection(t);
  };

  document.addEventListener('keydown', e => {
    if (e.target.closest('input, select, textarea')) return;
    if (e.key === 'ArrowLeft') { e.preventDefault(); showFrame(currentIdx - 1); }
    else if (e.key === 'ArrowRight') { e.preventDefault(); showFrame(currentIdx + 1); }
  });

  if (window.lucide) lucide.createIcons();
  showFrame(0);
})();
