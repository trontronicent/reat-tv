'use strict';
/* Einstellungen: je Karte Laden, Anzeigen und Speichern. Die Funktionen ruft app.js zur Laufzeit auf (Tab, Sprache). */

/* ---------- Einstellungen: Bildqualität ---------- */
// Pro Ziel (Browser, TV-Box, Plex): Stufe und Zielauflösung. Der Server rechnet nur hoch, wenn der Sender kleiner ist als das Ziel.
let quality = null;
const Q_TARGETS = ['browser', 'box', 'plex'];
async function loadQuality() {
  try { quality = await api('/api/quality'); renderQuality(); } catch (_) { /* Einstellungen bleiben leer */ }
}
function renderQuality() {
  if (!quality) return;
  const opt = (v, label, cur, off) => `<option value="${v}"${String(v) === String(cur) ? ' selected' : ''}${off ? ' disabled' : ''}>${esc(label)}</option>`;
  $('#qualityRows').innerHTML = Q_TARGETS.map((tg) => {
    const q = quality.targets[tg];
    const tiers = quality.tiers.map((v) => opt(v, v === 'best' && !quality.ai ? t('q.tier.bestNo') : t('q.tier.' + v), q.tier, v === 'best' && !quality.ai)).join('');
    const heights = [...(tg === 'browser' ? ['auto'] : []), ...quality.heights].map((v) => opt(v, t('q.h.' + v), q.height)).join('');
    return `<div class="qrow" data-target="${tg}"><span class="qname">${esc(t('q.' + tg))}</span>` +
      `<select class="qtier" aria-label="${esc(t('q.tier'))}">${tiers}</select>` +
      `<select class="qheight" aria-label="${esc(t('q.height'))}"${q.tier === 'off' ? ' disabled' : ''}>${heights}</select></div>`;
  }).join('');
}
$('#qualityRows').addEventListener('change', async (e) => {
  const row = e.target.closest('[data-target]');
  if (!row) return;
  const tier = row.querySelector('.qtier').value;
  const hv = row.querySelector('.qheight').value;
  let height = hv === 'auto' ? 'auto' : Number(hv);
  // Nur beim Einschalten der Stufe (Aus -> Gut/Hochwertig) 1080p vorschlagen; eine bewusst gewählte Zielauflösung bleibt, auch "Original".
  if (e.target.classList.contains('qtier') && tier !== 'off' && height === 0 && quality.targets[row.dataset.target].tier === 'off') height = 1080;
  try {
    await api('/api/quality', { target: row.dataset.target, tier, height });
    say(t('q.saved'));
  } catch (err) { say(err.message, true); }
  loadQuality();
});

/* ---------- Einstellungen: Übergangsbild ---------- */
let slateState = null;
async function loadSlate() {
  try { slateState = await api('/api/slate'); } catch (_) { slateState = null; }
  renderSlate();
}
function renderSlate() {
  const sel = $('#slateMode');
  if (!slateState) { sel.innerHTML = ''; $('#slateHint').textContent = t('status.fail'); return; }
  sel.innerHTML = slateState.modes.map((m) =>
    `<option value="${m}"${m === slateState.mode ? ' selected' : ''}${m !== 'off' && !slateState.available ? ' disabled' : ''}>${esc(t('slate.' + m))}</option>`).join('');
  $('#slateHint').textContent = !slateState.available ? t('slate.noPillow') : (slateState.mode === 'full' ? t('slate.fullNote') : '');
  $('#mode').disabled = slateState.mode === 'full';   // "immer" kodiert ohnehin neu: der Wiedergabemodus passt sich an
}
$('#slateMode').addEventListener('change', async (e) => {
  try { slateState = await api('/api/slate', { mode: e.target.value }); say(t('slate.saved')); } catch (err) { say(err.message, true); }
  renderSlate();
});

/* ---------- Einstellungen: Netzwerke ---------- */
// Pro Netzwerk dieses PCs: darf man darüber die Oberfläche und die Streams erreichen? Ändern geht nur an diesem PC.
let networks = null;
async function loadNetworks() {
  try { networks = await api('/api/networks'); } catch (_) { networks = null; }
  renderNetworks();
}
function renderNetworks() {
  const box = $('#networkRows');
  if (!networks) { box.textContent = t('status.fail'); return; }
  box.innerHTML = networks.networks.map((n) => {
    const kind = n.kind === 'linklocal' ? t('addr.linklocal') : t('addr.' + n.kind);
    const dis = n.locked || !networks.this_pc ? ' disabled' : '';
    return `<label class="nrow${n.allowed ? '' : ' blocked'}"><input type="checkbox" data-net="${esc(n.id)}"${n.allowed ? ' checked' : ''}${dis}>` +
      `<span class="nname"><span class="nline"><b>${esc(n.iface)}</b>${n.current ? `<em class="here">${esc(t('net.here'))}</em>` : ''}</span>` +
      `<small>${esc(n.ip)} · ${esc(n.id)} · ${esc(kind)}${n.locked ? ' · ' + esc(t('net.locked')) : ''}</small></span></label>`;
  }).join('');
  $('#networkHint').textContent = networks.this_pc ? '' : t('net.pcOnly');
}
$('#networkRows').addEventListener('change', async (e) => {
  const id = e.target.dataset && e.target.dataset.net;
  if (!id) return;
  try {
    networks = await api('/api/networks', { id, allowed: e.target.checked });
    say(t(e.target.checked ? 'net.savedOn' : 'net.savedOff'));
  } catch (err) { say(err.message, true); await loadNetworks(); return; }
  renderNetworks();
});

/* ---------- Einstellungen: Adresse für Plex ---------- */
// Mit dieser Adresse stehen die Senderlogos im Programmführer. Die TV-Box muss sie erreichen können.
let plexAddr = null;
async function loadPlexAddr() {
  try { plexAddr = await api('/api/plex-address'); } catch (_) { plexAddr = null; }
  renderPlexAddr();
}
function renderPlexAddr() {
  const sel = $('#plexAddr');
  if (!plexAddr) { sel.innerHTML = ''; $('#plexAddrHint').textContent = t('status.fail'); return; }
  const kind = (k) => (k === 'linklocal' ? t('addr.linklocal') : t('addr.' + k));
  sel.innerHTML = `<option value="">${esc(t('pa.auto'))}</option>` + plexAddr.options.map((o) =>
    `<option value="${esc(o.ip)}">${esc(o.ip)} · ${esc(o.iface)} · ${esc(kind(o.kind))}</option>`).join('');
  sel.value = plexAddr.selected;
  const ls = $('#plexLogos');
  ls.innerHTML = ['original', 'reat'].map((m) => `<option value="${m}">${esc(t('pa.logos.' + m))}</option>`).join('');
  ls.value = plexAddr.logos;
  ls.disabled = !plexAddr.this_pc;
  sel.disabled = !plexAddr.this_pc;
  $('#plexAddrHint').textContent = plexAddr.this_pc ? t('pa.now', { addr: plexAddr.effective }) : t('net.pcOnly');
}
$('#plexAddr').addEventListener('change', async (e) => {
  try { plexAddr = await api('/api/plex-address', { ip: e.target.value }); say(t('pa.saved')); }
  catch (err) { say(err.message, true); await loadPlexAddr(); return; }
  renderPlexAddr();
});

$('#plexLogos').addEventListener('change', async (e) => {
  try { plexAddr = await api('/api/plex-logos', { mode: e.target.value }); say(t('pa.saved')); }
  catch (err) { say(err.message, true); await loadPlexAddr(); return; }
  renderPlexAddr();
});

/* ---------- Einstellungen: TV-Box ---------- */
let boxList = null;   // letztes Suchergebnis {devices, host, name}
function renderBoxCard() {
  const sel = $('#boxSel');
  const cur = boxList ? { host: boxList.host, name: boxList.name } : { host: lastHost, name: lastBoxName };
  const devs = boxList ? boxList.devices.slice() : [];
  if ((cur.host || cur.name) && !devs.some((d) => d.host === cur.host)) devs.unshift({ host: cur.host, name: cur.name || cur.host });
  sel.innerHTML = `<option value="">${esc(t('bx.none'))}</option>` +
    devs.map((d) => {
      const extra = [d.model, d.firmware ? `fw ${d.firmware}` : '', d.connection].filter(Boolean).join(', ');
      const label = extra ? `${d.name} · ${d.host} (${extra})` : `${d.name} · ${d.host}`;
      return `<option value="${esc(d.host)}" data-name="${esc(d.name)}">${esc(label)}</option>`;
    }).join('');
  sel.value = cur.host || '';
  $('#boxHint').textContent = cur.host || cur.name ? t('bx.current', { name: cur.name || '-', host: cur.host || '-' }) : t('bx.unset');
}
let lastHost = '', lastBoxName = '';
async function loadBoxCard() {
  try { const h = await api('/api/help'); lastHost = h.cast.host || ''; lastBoxName = h.cast.name || ''; } catch (_) { /* Hilfe zeigt den Fehler */ }
  try {
    const st = await api('/api/cast/status');
    $('#boxProfile').value = st.profile || 'auto';
    $('#boxProfileHint').textContent = t('bx.profActive', { prof: st.effective_profile === 'fmp4' ? 'fMP4' : 'Standard (MPEG-TS)' });
  } catch (_) { /* optional */ }
  renderBoxCard();
}
$('#boxProfile').addEventListener('change', async (e) => {
  try {
    const r = await api('/api/cast/profile', { mode: e.target.value });
    $('#boxProfileHint').textContent = t('bx.profActive', { prof: r.effective_profile === 'fmp4' ? 'fMP4' : 'Standard (MPEG-TS)' });
    say(t('bx.saved'));
  } catch (err) { say(err.message, true); }
});
$('#boxScan').onclick = async () => {
  const btn = $('#boxScan');
  btn.disabled = true;
  $('#boxHint').textContent = t('bx.scanning');
  try {
    boxList = await api('/api/cast/devices');
    renderBoxCard();
    $('#boxHint').textContent = boxList.devices.length ? t('bx.found', { n: boxList.devices.length }) : t('bx.nothing');
  } catch (e) { $('#boxHint').textContent = e.message; } finally { btn.disabled = false; }
};
$('#boxSel').addEventListener('change', async (e) => {
  const o = e.target.selectedOptions[0];
  const host = e.target.value, name = host ? (o.dataset.name || '') : '';
  try {
    await api('/api/cast/device', { host, name });
    lastHost = host; lastBoxName = name;
    if (boxList) { boxList.host = host; boxList.name = name; }
    say(t('bx.saved'));
    pollBoxNow();
  } catch (err) { say(err.message, true); }
  renderBoxCard();
});

/* ---------- Einstellungen: Protokolle ---------- */
let logCfg = null;
const fmtSize = (n) => `${(n / 1e6).toFixed(n < 1e7 ? 1 : 0)} MB`;
async function loadLogging() {
  try { logCfg = await api('/api/logging'); } catch (_) { logCfg = null; }
  renderLogging();
}
function renderLogging() {
  if (!logCfg) { $('#logHint').textContent = t('status.fail'); return; }
  $('#logLevel').value = logCfg.level;
  $('#logMax').value = logCfg.max_mb;
  $('#logFiles').value = logCfg.files;
  for (const id of ['#logLevel', '#logMax', '#logFiles', '#logFile', '#logPlugin', '#logShow']) $(id).disabled = !logCfg.this_pc;
  const plugins = logCfg.plugins || [];
  const sel = $('#logPlugin');
  const prev = sel.value;
  sel.innerHTML = '';
  const allOpt = document.createElement('option');
  allOpt.value = '';
  allOpt.textContent = t('log.p.all');
  sel.appendChild(allOpt);
  for (const p of plugins) {
    const opt = document.createElement('option');
    opt.value = p.id;
    opt.textContent = p.name && p.name !== p.id ? `${p.name} (${p.id})` : p.id;
    sel.appendChild(opt);
  }
  sel.value = plugins.some((p) => p.id === prev) ? prev : '';
  sel.hidden = !plugins.length;
  const total = logCfg.stored.reduce((a, f) => a + f.size, 0);
  $('#logHint').textContent = (logCfg.this_pc ? t('log.where', { folder: logCfg.folder, size: fmtSize(total) }) : t('net.pcOnly')) +
    (logCfg.level === 'debug' ? ' ' + t('log.debugNote') : '');
}
async function saveLogging() {
  try {
    logCfg = await api('/api/logging', { level: $('#logLevel').value, max_mb: Number($('#logMax').value), files: Number($('#logFiles').value) });
    say(t('log.saved'));
  } catch (err) { say(err.message, true); await loadLogging(); return; }
  renderLogging();
}
['#logLevel', '#logMax', '#logFiles'].forEach((id) => $(id).addEventListener('change', saveLogging));
async function loadLogTail() {
  const box = $('#logText');
  try {
    const plugin = $('#logPlugin').value;
    const qs = plugin ? `&plugin=${encodeURIComponent(plugin)}` : '';
    const r = await api(`/api/logging/tail?file=${$('#logFile').value}&lines=300${qs}`);
    box.textContent = r.text || t('log.empty');
    box.hidden = false;
    box.scrollTop = box.scrollHeight;
  } catch (err) { say(err.message, true); }
}
$('#logShow').onclick = loadLogTail;
['#logFile', '#logPlugin'].forEach((id) => $(id).addEventListener('change', () => {
  if (!$('#logText').hidden) loadLogTail();
}));

/* ---------- Einstellungen: Windows-Autostart ---------- */
let autostart = null;
async function loadAutostart() {
  try { autostart = await api('/api/autostart'); } catch (e) { autostart = { supported: true, error: e.message }; }
  renderAutostart();
}
function renderAutostart() {
  const a = autostart;
  $('#autostartCard').hidden = !a || a.supported === false;
  if (!a || a.supported === false) return;
  const on = !!a.enabled;
  $('#autoState').textContent = a.error ? a.error : t(on ? 'auto.on' : (a.exists ? 'auto.off' : 'auto.none'));
  $('#autoBtn').textContent = t(on ? 'auto.disable' : 'auto.enable');
  $('#autoBtn').disabled = !!a.error;
}
$('#autoBtn').onclick = async () => {
  $('#autoBtn').disabled = true;
  try {
    autostart = await api('/api/autostart', { enabled: !(autostart && autostart.enabled) });
    say(t(autostart.enabled ? 'auto.savedOn' : 'auto.savedOff'));
  } catch (e) { say(e.message, true); }
  renderAutostart();
  $('#autoBtn').disabled = false;
};

/* ---------- Einstellungen: Reat TV beenden ---------- */
$('#stopAppBtn').onclick = async () => {
  const ok = await askConfirm({ title: t('stopapp.confirmTitle'), message: t('stopapp.confirmMsg'), ok: t('stopapp.button') });
  if (!ok) return;
  $('#stopAppBtn').disabled = true;
  try {
    await api('/api/stop', {});
    say(t('stopapp.ok'));
  } catch (e) { say(e.message, true); $('#stopAppBtn').disabled = false; }
};

/* ---------- Einstellungen: Wiedergabe ---------- */
// Die Felder zeigen die Einstellung des gewählten Senders (ohne Auswahl den Standard). "Nur für ..." gilt für diesen Sender.
function updateScope() {
  const one = $('#scopeOne');
  one.disabled = !selected;
  if (!selected && one.checked) $('#scopeAll').checked = true;
  $('#scopeOneText').textContent = selected ? t('set.scopeOne', { name: selected.name }) : t('set.scopeOneNone');
}

/* ---------- Einstellungen: Programmdaten ---------- */
let epgTimer = 0;
let epgSources = [];
let epgSourcesShown = '';     // what the list shows: while loading it is polled every second, re-render only on change
let epgCountryLabels = {};
function renderEpgSources(d) {
  epgSources = d.sources;
  epgSourcesShown = JSON.stringify(d);
  $('#epgfolder').textContent = t('epgset.folder', { path: d.folder });
  $('#epgsources').innerHTML = epgSources.map((s, i) => {
    const state = s.error ? t('epgset.broken', { why: s.error }) : !s.enabled ? t('epgset.off') : s.message ? t('epgset.failed', { why: s.message }) : t('epgset.count', { n: s.channels });
    const kind = s.kind === 'built-in' ? t('epgset.builtin') : s.kind === 'python' ? 'Python' : 'JSON';
    return `<div class="lrow${s.enabled ? ' on' : ''}" data-id="${esc(s.id)}"><label class="lname epgsrc"><input type="checkbox" data-do="on"${s.enabled ? ' checked' : ''}${s.error ? ' disabled' : ''}><span><b>${esc(s.name)}</b><small>${esc(kind)} · ${esc(state)}</small></span></label><div class="lbtns">` +
      `<button class="ghost small" data-do="up" type="button"${i ? '' : ' disabled'} aria-label="${esc(t('epgset.up'))}" title="${esc(t('epgset.up'))}">↑</button>` +
      `<button class="ghost small" data-do="down" type="button"${i < epgSources.length - 1 ? '' : ' disabled'} aria-label="${esc(t('epgset.down'))}" title="${esc(t('epgset.down'))}">↓</button></div></div>`;
  }).join('');
}
async function saveEpgSources() {
  try {
    renderEpgSources(await api('/api/epg/sources', { order: epgSources.map((s) => s.id), enabled: epgSources.filter((s) => s.enabled).map((s) => s.id) }));
    refreshEpgStatus();
  } catch (e) { say(e.message, true); refreshEpgStatus(); }
}
$('#epgsources').addEventListener('change', (e) => {
  const row = e.target.closest('[data-id]');
  if (!row) return;
  epgSources.find((s) => s.id === row.dataset.id).enabled = e.target.checked;
  saveEpgSources();
});
$('#epgsources').addEventListener('click', (e) => {
  const btn = e.target.closest('button[data-do]');
  if (!btn) return;
  const i = epgSources.findIndex((s) => s.id === btn.closest('[data-id]').dataset.id);
  const j = i + (btn.dataset.do === 'up' ? -1 : 1);
  [epgSources[i], epgSources[j]] = [epgSources[j], epgSources[i]];
  saveEpgSources();
});
let epgWasRunning = false;
/** "epgshare:de" -> "epgshare01 · Deutschland", a plugin id -> its name. */
function epgSourceLabel(id) {
  if (!id) return '…';
  const m = /^epgshare:(.+)$/.exec(id);
  if (m) return `epgshare01 · ${epgCountryLabels[m[1]] || m[1]}`;
  const s = epgSources.find((x) => x.id === id);
  return s ? s.name : id;
}
async function refreshEpgStatus() {
  clearTimeout(epgTimer);
  let running = false;
  try {
    const box = $('#epgcountries');
    const [st, so, co] = await Promise.all([
      api('/api/epg/status'),
      api('/api/epg/sources'),
      box.dataset.ready && epgWasRunning ? Promise.resolve(null) : api('/api/epg/countries'),
    ]);
    if (JSON.stringify(so) !== epgSourcesShown) renderEpgSources(so);   // (re-rendering would eat a click in the list)
    if (co) co.available.forEach((a) => { epgCountryLabels[a.code] = a.code.length === 2 ? countryName(a.code) : a.label; });
    running = st.running;
    const p = running && st.progress;
    const age = st.updated ? Math.round((nowSec() - st.updated) / 60) : null;
    const head = p && p.total
      ? t('epgset.progress', { done: p.done, total: p.total, source: epgSourceLabel(p.current), n: p.mapped || 0 })
      : running ? t('epgset.loading')
      : (age == null ? t('epgset.never')
        : t('epgset.age', { age: age < 90 ? t('dur.min', { n: age }) : t('dur.h', { n: Math.round(age / 60) }), n: st.mapped }));
    const lines = [head];
    st.sources.filter((s) => !s.ok).forEach((s) => lines.push(`⚠ ${s.source}: ${serverMsg(s.message)}`));
    $('#epgstatus').textContent = lines.join('\n');
    const prog = $('#epgprog');
    if (p && p.total) {
      prog.hidden = false;
      $('#epgprogbar').style.width = `${Math.max(4, Math.round((p.done / p.total) * 100))}%`;
    } else {
      prog.hidden = true;
      $('#epgprogbar').style.width = '0%';
    }
    if (co && (!box.dataset.ready || box.dataset.sel !== co.selected.join(','))) {
      box.dataset.ready = '1';
      box.dataset.sel = co.selected.join(',');
      box.innerHTML = co.available.map((a) =>
        `<label class="chk"><input type="checkbox" value="${esc(a.code)}" ${co.selected.includes(a.code) ? 'checked' : ''}> ${esc(a.code.length === 2 ? countryName(a.code) : a.label)}</label>`).join('');
    }
    $('#epgRefresh').disabled = running;
    if (!running && epgWasRunning) { epgWasRunning = false; tickEpg(); }
    if (running) epgWasRunning = true;
  } catch (_) { $('#epgstatus').textContent = t('status.fail'); $('#epgprog').hidden = true; }
  epgTimer = setTimeout(refreshEpgStatus, running ? 1000 : 30000);
}

$('#epgcountries').addEventListener('change', async () => {
  const codes = [...document.querySelectorAll('#epgcountries input:checked')].map((i) => i.value);
  try { await api('/api/epg/countries', { countries: codes }); } catch (e) { say(e.message, true); }
  refreshEpgStatus();
});
$('#epgRefresh').onclick = async () => {
  try { await api('/api/epg/refresh', {}); } catch (e) { say(e.message, true); }
  refreshEpgStatus();
};

/* ---------- Gespeicherte Senderlisten ---------- */
let lists = null;
async function loadLists() {
  try { lists = await api('/api/lists'); } catch (_) { lists = null; }
  renderLists();
}
function listAge(sec) {
  const age = Date.now() / 1000 - sec;
  return age < 5400 ? t('dur.min', { n: Math.max(1, Math.round(age / 60)) }) : age < 172800 ? t('dur.h', { n: Math.round(age / 3600) }) : t('ls.days', { n: Math.round(age / 86400) });
}
function renderLists() {
  const box = $('#savedLists');
  if (!lists) { box.textContent = t('status.fail'); return; }
  const busy = testRunning;
  box.innerHTML = lists.lists.map((r, idx) => {
    const on = r.url === lists.active, base = r.url === lists.default;
    const parts = [r.count != null ? t('pl.info', { n: r.count }) : '', r.updated ? t('ls.updated', { age: listAge(r.updated) }) : '',
      r.tested ? t('ls.tested', { ok: r.ok, offline: r.offline, age: listAge(r.tested) }) : ''].filter(Boolean).join(' · ');
    const running = busy && lists.testing === r.url;
    return `<div class="lrow${on ? ' on' : ''}" data-url="${esc(r.url)}"><div class="lname"><code>${esc(r.url)}</code>${on ? `<em class="here">${esc(t('ls.active'))}</em>` : ''}` +
      `<small>${esc(running && testState ? t('test.running', testState) : parts)}</small></div><div class="lbtns">` +
      `<button class="ghost small" data-do="up" type="button" title="${esc(t('ls.up'))}" aria-label="${esc(t('ls.up'))}"${idx === 0 ? ' disabled' : ''}>▲</button>` +
      `<button class="ghost small" data-do="down" type="button" title="${esc(t('ls.down'))}" aria-label="${esc(t('ls.down'))}"${idx === lists.lists.length - 1 ? ' disabled' : ''}>▼</button>` +
      (on ? '' : `<button class="ghost small" data-do="load" type="button">${esc(t('pl.load'))}</button>`) +
      `<button class="ghost small" data-do="refresh" type="button">${esc(t('ls.refresh'))}</button>` +
      (running ? `<button class="ghost small" data-do="stop" type="button">${esc(t('test.stop'))}</button>`
        : `<button class="ghost small" data-do="test" type="button"${busy ? ' disabled' : ''}>${esc(t('ls.test'))}</button>`) +
      (on || base ? '' : `<button class="ghost small" data-do="remove" type="button" aria-label="${esc(t('ls.remove'))}" title="${esc(t('ls.remove'))}">✕</button>`) +
      '</div></div>';
  }).join('');
}
$('#savedLists').addEventListener('click', async (e) => {
  const btn = e.target.closest('[data-do]');
  if (!btn) return;
  const url = btn.closest('.lrow').dataset.url, what = btn.dataset.do;
  btn.disabled = true;
  try {
    if (what === 'load') {
      say(t('pl.loading'));
      await api('/api/playlist', { url });
      await loadAll();
      say(t('pl.loaded'));
    } else if (what === 'refresh') {
      say(t('pl.loading'));
      await api('/api/lists/refresh', { url });
      if (url === lists.active) await loadAll();
      say(t('pl.loaded'));
    } else if (what === 'test') {
      const row = lists.lists.find((r) => r.url === url);
      if (row.count > 50 && !(await askConfirm({ title: t('dlg.test'), message: t('test.confirm', { n: row.count, dur: fmtDur((row.count * 1.7) / 10) }), ok: t('dlg.testGo') }))) { renderLists(); return; }
      testSince = 0;
      await api('/api/lists/test', { url });
      pollTest();
    } else if (what === 'stop') {
      await api('/api/testrun/stop', {});
      setTimeout(pollTest, 400);
    } else if (what === 'up' || what === 'down') {
      const urls = lists.lists.map((r) => r.url);
      const idx = urls.indexOf(url);
      const to = what === 'up' ? idx - 1 : idx + 1;
      if (idx >= 0 && to >= 0 && to < urls.length) {
        [urls[idx], urls[to]] = [urls[to], urls[idx]];
        lists = await api('/api/lists/order', { urls });
      }
    } else if (what === 'remove') {
      await api('/api/lists/remove', { url });
    }
  } catch (err) { say(err.message, true); }
  await loadLists();
});

/* ---------- Einstellungen: DVR ---------- */
let dvrSettings = null;
async function loadDvrSettings() {
  try { dvrSettings = await api('/api/dvr/settings'); } catch (_) { dvrSettings = null; }
  renderDvrSettings();
}
function renderDvrSettings() {
  if (!dvrSettings) return;
  $('#dvrDir').value = dvrSettings.dvr_dir;
  $('#dvrSetPadStart').value = dvrSettings.pad_start_min;
  $('#dvrSetPadEnd').value = dvrSettings.pad_end_min;
  if ($('#dvrRetryThreshold')) $('#dvrRetryThreshold').value = dvrSettings.retry_threshold ?? 1;
  if ($('#dvrRetryMax')) $('#dvrRetryMax').value = dvrSettings.retry_max ?? 3;
  $('#dvrDetectAds').checked = dvrSettings.detect_ads !== false;
  if ($('#dvrDetectMarkers')) $('#dvrDetectMarkers').checked = dvrSettings.detect_markers !== false;
  if ($('#dvrCompressHevc')) $('#dvrCompressHevc').checked = !!dvrSettings.compress_hevc;
  if ($('#dvrAutoSkipAds')) $('#dvrAutoSkipAds').checked = !!dvrSettings.auto_skip_ads;
  if ($('#dvrAutoSkipPreroll')) $('#dvrAutoSkipPreroll').checked = !!dvrSettings.auto_skip_preroll;
  if ($('#dvrAutoSkipIntro')) $('#dvrAutoSkipIntro').checked = !!dvrSettings.auto_skip_intro;
  if ($('#dvrAutoSkipCredits')) $('#dvrAutoSkipCredits').checked = !!dvrSettings.auto_skip_credits;
  if ($('#dvrTmdbKey')) $('#dvrTmdbKey').value = dvrSettings.tmdb_api_key || '';
  if ($('#dvrThetvdbKey')) $('#dvrThetvdbKey').value = dvrSettings.thetvdb_api_key || '';
  $('#dvrPadStart').placeholder = String(dvrSettings.pad_start_min);
  $('#dvrPadEnd').placeholder = String(dvrSettings.pad_end_min);
}
$('#dvrOrganizeBtn')?.addEventListener('click', async () => {
  const btn = $('#dvrOrganizeBtn');
  btn.disabled = true;
  say(t('dvr.settings.organizing'));
  try {
    const r = await api('/api/dvr/organize', {});
    say(t('dvr.settings.organized', r), r.errors > 0);
  } catch (err) { say(err.message, true); }
  btn.disabled = false;
});
let compressTimer = 0;
async function pollCompress() {
  clearTimeout(compressTimer);
  const btn = $('#dvrCompressBtn');
  try {
    const st = await api('/api/dvr/compress');
    const savedMb = Math.round((st.saved_bytes || 0) / 1e6);
    if (st.running) {
      if (btn) btn.disabled = true;
      say(t('dvr.settings.compressing', { ...st, saved_mb: savedMb }));
      compressTimer = setTimeout(pollCompress, 3000);
    } else {
      if (btn) btn.disabled = false;
      say(t('dvr.settings.compressed', { ...st, saved_mb: savedMb }), st.errors > 0);
    }
  } catch (err) {
    if (btn) btn.disabled = false;
    say(err.message, true);
  }
}
$('#dvrCompressBtn')?.addEventListener('click', async () => {
  const btn = $('#dvrCompressBtn');
  btn.disabled = true;
  try {
    await api('/api/dvr/compress', {});
    pollCompress();
  } catch (err) {
    btn.disabled = false;
    say(err.message, true);
  }
});

