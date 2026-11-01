/* Dashboard (Einstellungen): Streams, Bandbreite, Geräte, Verlauf.
   Speicher: Der Browser hält nur die letzte Antwort, und die ist klein (der Server begrenzt den Verlauf auf 300 Punkte).
   Abgefragt wird nur, solange der Tab sichtbar ist; gezeichnet auf vier festen Canvas, ohne Bibliothek und ohne neue Objekte
   pro Punkt. Tabellen werden nur neu gebaut, wenn sich ihr Inhalt geändert hat. */
(() => {
  const POLL = 3000;
  const CHARTS = {
    net: { unit: 'Mbit/s', series: [['out', '--chart1', 'd.s.out'], ['in', '--chart2', 'd.s.in']] },
    streams: { unit: '', series: [['streams', '--chart1', 'd.s.streams']], whole: true },
    load: { unit: '%', max: 100, series: [['cpu', '--chart1', 'd.s.cpu'], ['gpu', '--chart2', 'd.s.gpu']] },
    ram: { unit: 'MB', series: [['ram', '--chart1', 'd.s.ram']] },
  };
  let data = null, timer = 0, busy = false, hover = null;

  const active = () => tab === 'settings' && !document.hidden && $('#settings .subtab.on')?.dataset.sub === 'dash';
  const fmtBytes = (n) => (n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB` : n >= 1e6 ? `${(n / 1e6).toFixed(0)} MB` : `${Math.round(n / 1e3)} KB`);
  const put = (el, html) => { if (el._html !== html) { el._html = html; el.innerHTML = html; } };   // nichts anfassen, wenn nichts neu ist
  const lastOf = (a) => { for (let i = a.length - 1; i >= 0; i--) if (a[i] != null) return a[i]; return null; };

  function agoText(seconds) {
    if (seconds < 90) return t('d.ago.s', { n: Math.max(0, Math.round(seconds)) });
    return seconds < 5400 ? t('d.ago.m', { n: Math.round(seconds / 60) }) : t('d.ago.h', { n: Math.round(seconds / 3600) });
  }

  function niceMax(v) {
    if (v <= 1) return 1;
    const step = 10 ** Math.floor(Math.log10(v));
    for (const m of [1, 2, 5, 10]) if (m * step >= v) return m * step;
    return 10 * step;
  }

  function draw(name) {
    const c = CHARTS[name], cv = $(`#dc-${name}`);
    if (!cv || !data || !cv.clientWidth) return;
    const dpr = window.devicePixelRatio || 1, w = cv.clientWidth, h = cv.clientHeight;
    if (cv.width !== Math.round(w * dpr) || cv.height !== Math.round(h * dpr)) { cv.width = Math.round(w * dpr); cv.height = Math.round(h * dpr); }
    const g = cv.getContext('2d');
    const css = getComputedStyle(cv);
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.clearRect(0, 0, w, h);
    const left = 44, right = 8, top = 8, bottom = 20, pw = w - left - right, ph = h - top - bottom;
    let top_v = c.max || 0;
    if (!c.max) for (const [key] of c.series) for (const v of data.series[key]) if (v != null && v > top_v) top_v = v;
    const ymax = c.max || niceMax(top_v);
    const n = data.points, x = (i, len) => left + pw * (1 - (len - 1 - i) / (n - 1)), y = (v) => top + ph * (1 - v / ymax);
    g.font = '11px ' + css.getPropertyValue('--mono');
    g.fillStyle = css.getPropertyValue('--mute');
    g.strokeStyle = css.getPropertyValue('--line');
    g.lineWidth = 1;
    g.textAlign = 'right';
    g.textBaseline = 'middle';
    for (const f of [0, 0.5, 1]) {
      const py = Math.round(y(ymax * f)) + 0.5;
      g.beginPath(); g.moveTo(left, py); g.lineTo(w - right, py); g.stroke();
      g.fillText(`${+(ymax * f).toFixed(ymax < 10 ? 1 : 0)}`, left - 6, py);
    }
    g.textBaseline = 'alphabetic';
    g.textAlign = 'left';
    g.fillText(t('d.ago.m', { n: Math.round((n * data.step) / 60) }), left, h - 5);
    g.textAlign = 'right';
    g.fillText(t('d.now'), w - right, h - 5);
    g.lineWidth = 2;
    g.lineJoin = 'round';
    for (const [key, color] of c.series) {
      const a = data.series[key];
      g.strokeStyle = css.getPropertyValue(color);
      g.beginPath();
      let pen = false;
      for (let i = 0; i < a.length; i++) {
        if (a[i] == null) { pen = false; continue; }
        const px = x(i, a.length), py = y(a[i]);
        if (pen) g.lineTo(px, py); else g.moveTo(px, py);
        pen = true;
      }
      g.stroke();
    }
    if (hover && hover.name === name) {
      const len = data.series[c.series[0][0]].length, i = Math.round((hover.x - left) / pw * (n - 1)) - (n - len);
      if (i >= 0 && i < len) {
        const px = x(i, len);
        g.strokeStyle = css.getPropertyValue('--mute');
        g.lineWidth = 1;
        g.beginPath(); g.moveTo(px, top); g.lineTo(px, top + ph); g.stroke();
        const tip = $('#dashTip');
        tip.innerHTML = `<small>${esc(agoText((len - 1 - i) * data.step))}</small>` + c.series.map(([key, color, label]) => {
          const v = data.series[key][i];
          return `<span><i style="background:var(${color})"></i>${esc(t(label))}: <b>${v == null ? '-' : v} ${c.unit}</b></span>`;
        }).join('');
        tip.hidden = false;
        const r = cv.getBoundingClientRect();
        tip.style.left = `${Math.min(r.left + px + 12, window.innerWidth - tip.offsetWidth - 8)}px`;
        tip.style.top = `${r.top + 8}px`;
      }
    }
  }

  function tile(label, value, sub) {
    return `<div class="dtile"><span>${esc(label)}</span><b>${esc(value)}</b><small>${esc(sub || '')}</small></div>`;
  }

  function renderTiles() {
    const d = data, s = d.series;
    const gpu = d.gpu ? tile(t('d.t.gpu'), `${d.gpu.encoder.toFixed(0)} %`, t('d.t.gpuSub', { util: d.gpu.util.toFixed(0), used: (d.gpu.mem_used / 1000).toFixed(1), total: (d.gpu.mem_total / 1000).toFixed(0) })) : '';
    put($('#dashTiles'), tile(t('d.t.streams'), String(lastOf(s.streams) ?? 0), t('d.t.tuners', { busy: d.tuners.busy, total: d.tuners.total })) +
      tile(t('d.t.out'), `${(lastOf(s.out) ?? 0).toFixed(1)} Mbit/s`, t('d.t.total', { size: fmtBytes(d.sent) })) +
      tile(t('d.t.in'), `${(lastOf(s.in) ?? 0).toFixed(1)} Mbit/s`, t('d.t.inSub')) +
      tile(t('d.t.cpu'), `${(lastOf(s.cpu) ?? 0).toFixed(0)} %`, t('d.t.ram', { used: d.memory.used, total: d.memory.total })) + gpu +
      tile(t('d.t.app'), `${Math.round(lastOf(s.ram) ?? 0)} MB`, t('d.t.procs', { n: d.procs })));
  }

  function renderStreams() {
    const rows = data.streams.map((r) => {
      const where = [r.browser ? `${t('pb.browser')} ×${r.browser}` : '', r.plex ? `${t('pb.plex')} ×${r.plex}` : '', r.box ? t('d.box') : ''].filter(Boolean).join(', ') || t('d.idle');
      const job = r.jobs.map((j) => (j.encoder === 'pipeline' ? t('d.pipe') : `${j.encoder}${j.profile ? ` · ${j.profile}` : ''} · ${agoText(j.age)}`)).join('; ') || t('d.noJob');
      const src = r.height ? `${r.height}p${r.fps ? Math.round(r.fps) : ''}` : '-';
      return `<tr><td>${esc(r.name)}</td><td data-label="${esc(t('d.c.where'))}">${esc(where)}</td><td data-label="${esc(t('d.c.source'))}">${esc(src)}</td><td class="dnum" data-label="Mbit/s">${r.mbit == null ? '-' : r.mbit.toFixed(1)}</td><td data-label="${esc(t('d.c.job'))}">${esc(job)}</td></tr>`;
    }).join('');
    put($('#dashStreams'), rows
      ? `<table><thead><tr><th>${esc(t('d.c.channel'))}</th><th>${esc(t('d.c.where'))}</th><th>${esc(t('d.c.source'))}</th><th class="dnum">Mbit/s</th><th>${esc(t('d.c.job'))}</th></tr></thead><tbody>${rows}</tbody></table>`
      : `<p class="hnote">${esc(t('d.noStreams'))}</p>`);
  }

  function renderDevices() {
    $('#dashDevCard').hidden = !data.this_pc;
    if (!data.this_pc) return;
    const now = Date.now() / 1000;
    const rows = data.devices.map((r) => {
      const name = r.name || (r.kind ? t('d.k.' + r.kind) : t('d.k.unknown'));
      const props = [r.model, r.cast ? 'Google Cast' : '', r.iface, r.random_mac ? t('d.randomMac') : ''].filter(Boolean).join(' · ');
      return `<tr title="${esc(r.agent || '')}"><td><span class="ddot${r.connected ? ' on' : ''}"></span>${esc(r.connected ? t('d.connected') : t('d.seen'))}</td>` +
        `<td data-label="${esc(t('d.c.device'))}">${esc(name)}</td><td class="mono" data-label="IP">${esc(r.ip)}</td><td class="mono" data-label="MAC">${esc(r.mac || '-')}</td><td data-label="${esc(t('d.c.props'))}">${esc(props)}</td>` +
        `<td class="dnum" data-label="${esc(t('d.c.sent'))}">${r.bytes ? esc(fmtBytes(r.bytes)) : '-'}</td><td data-label="${esc(t('d.c.last'))}">${r.last ? esc(agoText(now - r.last)) : '-'}</td></tr>`;
    }).join('');
    put($('#dashDevices'), rows
      ? `<table><thead><tr><th>${esc(t('d.c.state'))}</th><th>${esc(t('d.c.device'))}</th><th>IP</th><th>MAC</th><th>${esc(t('d.c.props'))}</th><th class="dnum">${esc(t('d.c.sent'))}</th><th>${esc(t('d.c.last'))}</th></tr></thead><tbody>${rows}</tbody></table>`
      : `<p class="hnote">${esc(t('d.noDevices'))}</p>`);
  }

  function legends() {
    for (const [name, c] of Object.entries(CHARTS)) {
      put($(`#dl-${name}`), c.series.length > 1
        ? c.series.map(([, color, label]) => `<span><i style="background:var(${color})"></i>${esc(t(label))}</span>`).join('') : '');
    }
  }

  function render() {
    if (!data) return;
    renderTiles();
    renderStreams();
    renderDevices();
    legends();
    Object.keys(CHARTS).forEach(draw);
  }

  async function tick() {
    clearTimeout(timer);
    if (!active() || busy) return;
    busy = true;
    try {
      data = await api('/api/dashboard');
      render();
      $('#dashErr').hidden = true;
    } catch (_) { $('#dashErr').hidden = false; }
    busy = false;
    timer = setTimeout(tick, POLL);
  }

  window.dashTick = tick;
  window.dashRender = render;
  document.addEventListener('visibilitychange', tick);
  new ResizeObserver(() => { if (active()) Object.keys(CHARTS).forEach(draw); }).observe($('#dashCharts'));
  const point = (e) => {
    const cv = e.target.closest('canvas');
    if (!cv) return;
    hover = { name: cv.id.slice(3), x: e.clientX - cv.getBoundingClientRect().left };
    Object.keys(CHARTS).forEach(draw);
  };
  const leave = () => { hover = null; $('#dashTip').hidden = true; Object.keys(CHARTS).forEach(draw); };
  $('#dashCharts').addEventListener('pointermove', point);
  $('#dashCharts').addEventListener('pointerdown', point);          // am Handy: antippen zeigt den Wert
  $('#dashCharts').addEventListener('pointerleave', (e) => { if (e.pointerType === 'mouse') leave(); });
  document.addEventListener('pointerdown', (e) => { if (hover && !e.target.closest('#dashCharts canvas')) leave(); });
  tick();
})();
