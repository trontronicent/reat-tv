'use strict';
let ROW = 64;             // Zeilenhöhe der Senderliste: kommt aus --row in style.css (am Handy höher)
const readRow = () => { const v = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--row')); if (v > 0) ROW = v; };
const $ = (s) => document.querySelector(s);
const esc = (t) => String(t).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

let channels = [];
let byId = new Map();
let view = [];
let selected = null;
let state = null;
let hls = null;
let boxOnline = false;
let boxConfigured = true;   // false: noch keine TV-Box gewählt (Cast-Knöpfe führen dann zu den Einstellungen)
const castUsable = () => boxOnline || !boxConfigured;
let localId = null;       // Sender, der gerade im Browser läuft
let boxChan = null;       // Sender, der gerade auf der TV-Box läuft (aus dem Box-Status)
let plexMap = new Map();  // Sender -> Anzahl Plex-Streams, die gerade laufen (aus /api/activity)
let scaleList = [];        // laufende Hochrechnungen: [{ id, kind: 'lanczos' | 'ai', height }]
let browserMap = new Map(); // Sender -> Anzahl Browser-Fenster (alle Geräte), die ihn gerade abspielen
let boxPending = null;    // gerade gecastet, die Box meldet noch nicht PLAYING: { id, until }
let playingKey = '';
let tab = 'all';          // 'all' | 'fav' | 'guide'
let sortMode = 'custom';  // Sortierung der Favoriten: custom | name | country | group
let dragId = null;
let restored = false;     // gemerkten Sender nur beim ersten Laden wiederherstellen
let autoMuted = false;    // Browser hat Autoplay mit Ton blockiert -> stumm gestartet
let epgNow = {};          // Programmdaten: Sender-ID -> { now, next }
let regionNames = null;
const initRegionNames = () => {
  try { regionNames = new Intl.DisplayNames([LANG], { type: 'region' }); } catch (_) { regionNames = null; /* ältere Browser */ }
};
initRegionNames();
try { // nur Komfort pro Gerät, die Favoriten selbst liegen auf dem Server
  const savedTab = localStorage.getItem('tab');
  tab = ['all', 'fav', 'guide', 'dvr', 'settings', 'help'].includes(savedTab) ? savedTab : 'all';
  sortMode = localStorage.getItem('sortMode') || 'custom';
} catch (_) { /* Speicher gesperrt */ }
const remember = (k, v) => { try { localStorage.setItem(k, v); } catch (_) { /* egal */ } };

function countryName(code) {
  try { return regionNames ? regionNames.of(code.toUpperCase()) : code.toUpperCase(); } catch (_) { return code.toUpperCase(); }
}

async function api(path, body, method) {
  const opts = (body === undefined && !method) ? undefined : {
    method: method || 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  };
  const r = await fetch(path, opts);
  if (!r.ok) {
    let d = r.statusText;
    try { d = (await r.json()).detail || d; } catch (_) { /* kein JSON */ }
    throw new Error(serverMsg(d));
  }
  return r.json();
}

/* ---------- Dialoge im Look der App (statt prompt/confirm des Browsers) ---------- */
// askText: Eingabe -> Text oder null (abgebrochen). askConfirm: Frage -> true/false.
// askChoice: Auswahl aus choices [{value, label}] -> value oder null.
function dialog({ title, message, input, value, ok, cancel, choices }) {
  const d = $('#dlg');
  if (d.open) return Promise.resolve(input || choices ? null : false);
  const field = $('#dlgInput');
  const pick = $('#dlgSelect');
  pick.hidden = !choices;
  pick.innerHTML = (choices || []).map((o) => `<option value="${esc(o.value)}">${esc(o.label)}</option>`).join('');
  $('#dlgTitle').textContent = title;
  $('#dlgMsg').textContent = message || '';
  $('#dlgMsg').hidden = !message;
  field.hidden = !input;
  field.value = input ? value || '' : '';
  $('#dlgOk').textContent = ok || 'OK';
  $('#dlgCancel').textContent = cancel || t('dlg.cancel');
  return new Promise((resolve) => {
    let result = input || choices ? null : false;
    const finish = () => {
      d.removeEventListener('close', finish);
      d.removeEventListener('click', backdrop);
      $('#dlgForm').removeEventListener('submit', submit);
      $('#dlgCancel').removeEventListener('click', abort);
      resolve(result);
    };
    const submit = () => { result = choices ? pick.value : input ? field.value : true; };       // method="dialog" schließt selbst
    const abort = () => d.close();
    const backdrop = (e) => { if (e.target === d) d.close(); };           // Klick neben das Fenster
    d.addEventListener('close', finish);
    d.addEventListener('click', backdrop);
    $('#dlgForm').addEventListener('submit', submit);
    $('#dlgCancel').addEventListener('click', abort);
    d.showModal();
    if (input) { field.focus(); field.select(); } else if (choices) pick.focus(); else $('#dlgOk').focus();
  });
}
const askText = (opts) => dialog({ ...opts, input: true });
const askConfirm = (opts) => dialog({ ...opts, input: false });
const askChoice = (opts) => dialog({ ...opts, input: false });

function say(text, isErr) {
  const here = tab === 'settings' ? ['#msg', '#setmsg'] : tab === 'dvr' ? ['#msg', '#dvrmsg'] : ['#msg'];   // Hinweise zum Sender gehören zum Player, nicht in die Einstellungen/Aufnahmen
  for (const sel of here) {
    const m = $(sel);
    m.textContent = text || '';
    m.className = isErr ? 'err' : '';
  }
}

/* ---------- Was läuft wo? ---------- */
// Browser, TV-Box und Plex sind unabhängig und können gleichzeitig laufen, auch mit verschiedenen Sendern.
// Browser und Plex können außerdem mehrere Streams holen (mehrere Fenster, mehrere Tuner), auch vom selben Sender:
// dann steht die Anzahl am Abzeichen.
const browserCount = (id) => Math.max(browserMap.get(id) || 0, localId === id ? 1 : 0);
const plexCount = (id) => plexMap.get(id) || 0;
const pbBadge = (kind, sym, label, tip, n) =>
  `<span class="pb ${kind}" title="${esc(tip)}"><b>${sym}</b><i>${esc(label)}</i>${n > 1 ? `<em>×${n}</em>` : ''}</span>`;
const pbHere = (n) => pbBadge('here', '▶', t('pb.browser'), n > 1 ? t('pb.browserTipN', { n }) : t('pb.browserTip'), n);
const pbBox = () => pbBadge('box', '⎘', t('pb.box'), t('pb.boxTip'), 1);
const pbPlex = (n) => pbBadge('plex', '❯', t('pb.plex'), n > 1 ? t('pb.plexTipN', { n }) : t('pb.plexTip'), n);
const badgesFor = (id) => (browserCount(id) ? pbHere(browserCount(id)) : '') + (boxChan === id ? pbBox() : '') +
  (plexCount(id) ? pbPlex(plexCount(id)) : '');
const playingClasses = (id) => `${browserCount(id) ? ' on-here' : ''}${boxChan === id ? ' on-box' : ''}${plexCount(id) ? ' on-plex' : ''}`;
const isPlaying = (id) => !!id && (browserCount(id) > 0 || boxChan === id || plexCount(id) > 0);
const mapKey = (m) => [...m].sort().map(([k, v]) => `${k}:${v}`).join(',');
const resName = (h) => (h >= 2160 ? '4K' : `${h}p`);
const pbUp = (s) => `<span class="pb up" title="${esc(t(s.kind === 'ai' ? 'up.ai' : 'up.lanczos', { h: resName(s.height) }))}"><b>↑</b><i>${resName(s.height)}</i></span>`;
const upsFor = (id) => scaleList.filter((s) => s.id === id).map(pbUp).join('');

function refreshPlaying(force) {
  const onSel = !!selected && isPlaying(selected.id);
  $('#livetag').hidden = !onSel;
  $('#nowbadges').innerHTML = selected ? badgesFor(selected.id) + upsFor(selected.id) : '';
  // Übersicht: was läuft gerade wo (anklickbar, wählt den Sender aus)
  const cap = [];
  const chip = (id, badge) => { if (byId.get(id)) cap.push(`<button class="cap" data-id="${id}">${badge} ${esc(byId.get(id).name)}</button>`); };
  const here = new Set(browserMap.keys());
  if (localId) here.add(localId);
  here.forEach((id) => chip(id, pbHere(browserCount(id))));
  if (boxChan) chip(boxChan, pbBox());
  plexMap.forEach((n, id) => chip(id, pbPlex(n)));
  scaleList.forEach((s) => chip(s.id, pbUp(s)));
  $('#playcap').innerHTML = cap.join('');
  $('#playcap').hidden = !cap.length;
  $('#miniStop').style.display = localId ? '' : 'none';
  const key = `${localId}|${boxChan}|${mapKey(plexMap)}|${mapKey(browserMap)}|${scaleList.map((s) => s.id + s.kind + s.height).join(',')}`;
  reportViewing();
  if (key === playingKey && !force) return;
  playingKey = key;
  renderList();
  if (tab === 'guide') renderGuide();
}

/* Dieses Fenster meldet dem Server, was es abspielt, damit andere Fenster und Geräte es sehen (und mitzählen).
   Das Lebenszeichen kommt mit jeder Box-Abfrage (alle 4 s); der Server vergisst Fenster nach 30 s Stille. */
const clientId = (() => {
  let id = '';
  try { id = sessionStorage.getItem('clientId') || ''; } catch (_) { /* egal */ }
  if (!id) {
    id = (crypto.randomUUID ? crypto.randomUUID() : String(Math.random()).slice(2) + Date.now());
    try { sessionStorage.setItem('clientId', id); } catch (_) { /* egal */ }
  }
  return id;
})();
let reportedId;           // zuletzt gemeldeter Sender (undefined = noch nie)
let reportedAt = 0;
function reportViewing(beat) {
  if (reportedId === undefined && !localId) return;
  if (!beat && reportedId === localId) return;
  if (beat && !localId) return;
  reportedId = localId;
  reportedAt = Date.now();
  api('/api/viewing', { client: clientId, id: localId }).catch(() => { /* beim nächsten Lebenszeichen wieder */ });
}
window.addEventListener('pagehide', () => {
  try { navigator.sendBeacon('/api/viewing', new Blob([JSON.stringify({ client: clientId, id: null })], { type: 'application/json' })); } catch (_) { /* egal */ }
});

/* ---------- Sortierung der Favoriten ---------- */
const byName = (a, b) => a.name.localeCompare(b.name, LANG, { sensitivity: 'base' });
const countryKey = (c) => (c.country ? countryName(c.country) : '￿');
const SORTS = {
  custom: (a, b) => a.fav_pos - b.fav_pos,
  name: byName,
  country: (a, b) => countryKey(a).localeCompare(countryKey(b), LANG) || byName(a, b),
  group: (a, b) => (a.group || '￿').localeCompare(b.group || '￿', LANG) || byName(a, b),
};
const reorderable = () => tab === 'fav' && sortMode === 'custom';
const favIds = () => channels.filter((c) => c.favorite).sort(SORTS.custom).map((c) => c.id);

async function commitOrder(ids) {
  ids.forEach((id, i) => { byId.get(id).fav_pos = i; });
  applyFilters(true);
  try { await api('/api/favorites/order', { ids }); } catch (e) { say(t('say.orderFail', { err: e.message }), true); }
}

// Sender `id` direkt vor/nach `targetId` einordnen (Reihenfolge aller Favoriten, nicht nur der sichtbaren)
function moveNextTo(id, targetId, after) {
  const ids = favIds().filter((x) => x !== id);
  ids.splice(ids.indexOf(targetId) + (after ? 1 : 0), 0, id);
  return commitOrder(ids);
}

/* ---------- Liste ---------- */
function applyFilters(keepScroll) {
  const q = $('#q').value.trim().toLowerCase();
  const country = $('#country').value;
  const group = $('#group').value;
  const health = $('#health').value;
  const healthy = (c) => (health === 'ok' ? !c.offline && !!c.info : health === 'notoff' ? !c.offline : true);   // info: nur erfolgreich getestete Sender
  const matches = channels.filter((c) =>
    (tab === 'all' || c.favorite) && (!country || c.country === country) && (!group || c.group === group) && healthy(c) &&
    (!q || c.name.toLowerCase().includes(q) || c.original.toLowerCase().includes(q)));
  const favs = matches.filter((c) => c.favorite).sort(SORTS[sortMode]);
  view = favs.concat(matches.filter((c) => !c.favorite)); // Favoriten stehen immer oben
  if (!keepScroll) $('#list').scrollTop = 0;
  $('#count').textContent = t('f.count', { n: view.length, total: tab === 'fav' ? favIds().length : channels.length });
  $('#favcount').textContent = favIds().length ? `(${favIds().length})` : '';
  $('#hint').hidden = !reorderable();
  $('#testAll').textContent = t('test.all', { n: view.length });
  $('#testAll').disabled = testRunning || !view.length;
  renderList();
}

/* ---------- Programmdaten ---------- */
const nowSec = () => Math.floor(Date.now() / 1000);
const fmtTime = (s) => new Date(s * 1000).toLocaleTimeString(locale(), { hour: '2-digit', minute: '2-digit' });
const progress = (p) => Math.max(0, Math.min(100, ((nowSec() - p.start) / (p.stop - p.start)) * 100));

async function loadEpgNow() {
  try { epgNow = await api('/api/epg/now'); renderList(); } catch (_) { /* Programm ist optional */ }
}
function renderEpgCard(programmes) {
  const card = $('#epgcard');
  card.hidden = !selected;
  if (!selected) return;
  const n = nowSec();
  const cur = programmes.find((p) => p.start <= n && n < p.stop);
  const next = programmes.filter((p) => p.start >= (cur ? cur.stop : n)).slice(0, 6);
  if (!cur && !next.length) {
    $('#epgnow').innerHTML = `<div class="epgnone">${esc(t('epg.none'))}</div>`;
    $('#epgnext').innerHTML = '';
    return;
  }
  $('#epgnow').innerHTML = cur
    ? `<div class="epgcur"><span class="epgtime">${fmtTime(cur.start)}-${fmtTime(cur.stop)}</span> <b>${esc(cur.title)}</b>` +
      `${cur.category ? ` <span class="epgcat">${esc(cur.category)}</span>` : ''}` +
      `<i class="bar wide"><b style="width:${progress(cur).toFixed(0)}%"></b></i>` +
      `${cur.desc ? `<p class="epgdesc">${esc(cur.desc.replace(/\\r\\n|\\n|\\r/g, '\n'))}</p>` : ''}</div>`
    : `<div class="epgnone">${esc(t('epg.noneNow'))}</div>`;
  $('#epgnext').innerHTML = next.map((p) =>
    `<li><span class="epgtime">${fmtTime(p.start)}</span> ${esc(p.title)}</li>`).join('');
}

async function loadEpgCard() {
  const id = selected && selected.id;
  if (!id) return;
  try {
    const r = await api(`/api/epg/channel/${id}?hours=12`);
    if (selected && selected.id === id) renderEpgCard(r.programmes);
  } catch (_) { if (selected && selected.id === id) renderEpgCard([]); }
}

function tickEpg() { loadEpgNow(); loadEpgCard(); if (tab === 'guide') loadGuide(); }

const ICON_PLAY ='<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path d="M7 4.5v15l13-7.5z" fill="currentColor"/></svg>';
const ICON_CAST = '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">' +
  '<path d="M3 7V5.5A1.5 1.5 0 0 1 4.5 4h15A1.5 1.5 0 0 1 21 5.5v13a1.5 1.5 0 0 1-1.5 1.5H14"/>' +
  '<path d="M3 11a9 9 0 0 1 9 9M3 15.5A4.5 4.5 0 0 1 7.5 20"/><circle cx="3.6" cy="19.6" r=".9" fill="currentColor"/></svg>';

const OFF_ATTR = 'viewBox="0 0 24 24" width="14" height="14" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round"';
const ICON_OFF = `<svg ${OFF_ATTR}><circle cx="12" cy="12" r="8.5"/><path d="M6 6l12 12"/></svg>`;
const ICON_OFF_LOCK = `<svg ${OFF_ATTR}><rect x="5" y="11" width="14" height="9" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>`;
const ICON_OFF_BAN = `<svg ${OFF_ATTR}><path d="M12 3l8 3.5v5.5c0 4.5-3.4 7.8-8 9-4.6-1.2-8-4.5-8-9V6.5z"/><path d="M9.5 9.5l5 5m0-5l-5 5"/></svg>`;
const ICON_OFF_404 = `<svg ${OFF_ATTR}><path d="M10 13a5 5 0 0 0 7.5.5l2-2a5 5 0 0 0-7-7l-1.5 1.5"/><path d="M14 11a5 5 0 0 0-7.5-.5l-2 2a5 5 0 0 0 7 7l1.5-1.5"/><path d="M4 4l16 16"/></svg>`;
const ICON_OFF_PARK = `<svg ${OFF_ATTR}><rect x="4" y="4" width="16" height="16" rx="3"/><path d="M9.5 16V8h4a2.5 2.5 0 0 1 0 5h-4"/></svg>`;
const ICON_OFF_TIME = `<svg ${OFF_ATTR}><circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/></svg>`;
const ICON_OFF_WARN = `<svg ${OFF_ATTR}><path d="M12 3.5L2.5 19.5h19z"/><path d="M12 9.5v4.5"/><circle cx="12" cy="16.8" r=".7" fill="currentColor"/></svg>`;
const ICON_OFF_MEDIA = `<svg ${OFF_ATTR}><rect x="3" y="5" width="18" height="14" rx="2"/><path d="M9.5 9.5l5 5m0-5l-5 5"/></svg>`;

function offMeta(msg) {
  const s = String(msg || '');
  if (/DRM|verschlüsselt/i.test(s)) return { icon: ICON_OFF_LOCK, cls: 'offl-warn' };
  if (/Parking|Status 441\b/i.test(s)) return { icon: ICON_OFF_PARK, cls: 'offl-dead' };
  if (/Status (401|403)\b/i.test(s)) return { icon: ICON_OFF_BAN, cls: 'offl-dead' };
  if (/Status (404|410)\b/i.test(s)) return { icon: ICON_OFF_404, cls: 'offl-dead' };
  if (/Status (429|5\d\d)\b/i.test(s)) return { icon: ICON_OFF_WARN, cls: 'offl-warn' };
  if (/Keine Antwort|antwortet nicht/i.test(s)) return { icon: ICON_OFF_TIME, cls: 'offl-warn' };
  if (/leere Antwort|keine Videodaten|Manifest|ohne Inhalt|ohne Videostufe|ohne Stufen|keine Abschnitte/i.test(s)) {
    return { icon: ICON_OFF_MEDIA, cls: 'offl-dead' };
  }
  return { icon: ICON_OFF, cls: 'offl-dead' };
}

// kleines Offline-Symbol je nach Fehlerursache; verschwindet, sobald der Sender spielt oder ein Test gelingt
const offBadge = (c) => {
  if (!c.offline) return '';
  const { icon, cls } = offMeta(c.offline_msg);
  const tip = `${t('offline')}${c.offline_msg ? ': ' + serverMsg(c.offline_msg) : ''}`;
  return `<span class="offl ${cls}" title="${esc(tip)}" aria-label="${esc(tip)}">${icon}</span>`;
};
const fbBadge = (c) => {
  if (!c.fallback_active) return '';
  const info = c.fallback_active;
  const tip = t('fb.activeTip', { host: info.host || info.url, list: info.list || '' });
  return `<span class="fbbadge" title="${esc(tip)}" aria-label="${esc(tip)}">FB</span>`;
};

/* Stream-Eigenschaften aus dem Test: Auflösung, Bitrate, Codecs als kleine Chips hinter dem Namen */
const SVG_ATTR = 'viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linejoin="round" stroke-linecap="round"';
const ICON_VID = `<svg ${SVG_ATTR}><rect x="3" y="5" width="18" height="14" rx="2"/><path d="M10 9.5v5l4.5-2.5z" fill="currentColor"/></svg>`;
const ICON_AUD = `<svg ${SVG_ATTR}><path d="M4 9.5v5h4l5 4v-13l-5 4z" fill="currentColor"/><path d="M16.5 9a4.5 4.5 0 0 1 0 6"/></svg>`;
const fmtBr = (k) => (k >= 1000 ? (k / 1000).toFixed(1).replace(/\.0$/, '') + ' Mbit/s' : `${Math.round(k)} kbit/s`);
const fmtBrShort = (k) => (k >= 1000 ? (k / 1000).toFixed(1).replace(/\.0$/, '') + 'M' : `${Math.round(k)}k`);

function infoBadges(c) {
  const i = c.info;
  if (!i) return '';
  const fps = i.fps ? `${i.fps} fps` : '';
  const res = i.h ? `${i.h}p${i.fps > 30 ? Math.round(i.fps) : ''}` : '';
  const vb = i.vbr || i.tbr;                               // ohne Video-Wert: Gesamtbitrate (Video + Audio) mit Σ
  const out = [];
  if (res || i.vc || vb) {
    const tip = [t('info.video'), i.res, fps, i.vc, i.vbr ? fmtBr(i.vbr) : (i.tbr ? t('info.total', { br: fmtBr(i.tbr) }) : '')]
      .filter(Boolean).join(' · ') + (i.n > 1 ? `\n${t('info.best', { n: i.n })}` : '');
    out.push(`<span class="mi" title="${esc(tip)}">${ICON_VID}${res ? `<span>${esc(res)}</span>` : ''}` +
      `${i.vc ? `<span class="opt">${esc(i.vc)}</span>` : ''}` +
      `${vb ? `<span class="opt">${i.vbr ? '' : 'Σ'}${fmtBrShort(vb)}</span>` : ''}</span>`);
  }
  if (i.ac || i.abr) {
    const tip = [t('info.audio'), i.ac, i.abr ? fmtBr(i.abr) : ''].filter(Boolean).join(' · ');
    out.push(`<span class="mi" title="${esc(tip)}">${ICON_AUD}${i.ac ? `<span>${esc(i.ac)}</span>` : ''}` +
      `${i.abr ? `<span class="opt">${fmtBrShort(i.abr)}</span>` : ''}</span>`);
  }
  if (i.stab && i.stab.cat) {
    const cat = t(`stab.${i.stab.cat}`);
    const tip = t('stab.tip', { ...i.stab, cat });
    out.push(`<span class="stab ${esc(i.stab.cat)}" title="${esc(tip)}">${esc(cat)}</span>`);
  }
  return out.join('');
}

function rowHtml(c, i) {
  const rd = reorderable();
  const logo = c.logo
    ? `<img class="logo" loading="lazy" referrerpolicy="no-referrer" src="${esc(c.logo)}" alt="" onerror="this.style.visibility='hidden'">`
    : '<span class="logo"></span>';
  const sub = [c.country ? countryName(c.country) : '', c.group, c.kept ? t('row.kept') : ''].filter(Boolean).join(' · ');
  const e = epgNow[c.id];
  const epg = e
    ? `<div class="epg"><span class="epgt">${esc(t('row.now', { title: e.now.title }))}</span>` +
      `<i class="bar"><b style="width:${progress(e.now).toFixed(0)}%"></b></i></div>`
    : '';
  const grip = rd ? `<span class="grip" title="${esc(t('row.drag'))}">☰</span>` : '';
  const arrows = rd
    ? `<button class="ic" data-act="up" title="${esc(t('row.up'))}" aria-label="${esc(t('row.up'))}" ${i === 0 ? 'disabled' : ''}>▲</button>` +
      `<button class="ic" data-act="down" title="${esc(t('row.down'))}" aria-label="${esc(t('row.down'))}" ${i === view.length - 1 ? 'disabled' : ''}>▼</button>`
    : '';
  // Raster: Nummer | Logo | Zeilen: 1. Name + Badges (volle Breite), 2. Untertitel | Symbole, 3. "Jetzt" (volle Breite)
  return `<div class="row${selected && selected.id === c.id ? ' sel' : ''}${dragId === c.id ? ' dragging' : ''}` +
    `${playingClasses(c.id)}${c.offline ? ' off' : ''}" ` +
    `style="top:${i * ROW}px" data-id="${c.id}" tabindex="0"${rd ? ' draggable="true"' : ''}>` +
    `<div class="lead">${grip}<span class="num">${String(i + 1).padStart(3, '0')}</span></div>${logo}` +
    `<div class="nmrow"><span class="nm">${esc(c.name)}${c.renamed ? ' ✎' : ''}</span>${offBadge(c)}${fbBadge(c)}${infoBadges(c)}${badgesFor(c.id)}</div>` +
    `<div class="sub">${esc(sub)}</div>` +
    `<div class="acts">${arrows}<button class="ic play" data-act="watch" title="${esc(t('row.watch'))}" aria-label="${esc(t('row.watch'))}">${ICON_PLAY}</button>` +
    `<button class="ic cast" data-act="cast" title="${esc(!boxConfigured ? t('row.boxSetup') : boxOnline ? t('row.cast') : t('row.boxOff'))}" aria-label="${esc(t('row.cast'))}" ${castUsable() ? '' : 'disabled'}>${ICON_CAST}</button>` +
    `<button class="ic star${c.favorite ? ' on' : ''}" data-act="star" title="${esc(t('row.fav'))}" aria-label="${esc(t('row.fav'))}" aria-pressed="${!!c.favorite}">${c.favorite ? '★' : '☆'}</button>` +
    `<button class="ic" data-act="edit" title="${esc(t('row.rename'))}" aria-label="${esc(t('row.rename'))}">✎</button>` +
    (c.favorite ? `<button class="ic" data-act="fallbacks" title="${esc(t('row.fallbacks'))}" aria-label="${esc(t('row.fallbacks'))}">⤵</button>` : '') +
    (c.kept && c.favorite ? `<button class="ic" data-act="replace" title="${esc(t('row.replace'))}" aria-label="${esc(t('row.replace'))}">⇄</button>` : '') +
    `</div>${epg}</div>`;
}

function renderList() {
  const box = $('#list');
  if (!view.length && state) {
    box.innerHTML = `<div class="emptylist">${esc(t(tab === 'fav' && !$('#q').value && !$('#country').value && !$('#group').value ? 'list.noFavs' : 'list.noHits'))}</div>`;
    return;
  }
  const top = box.scrollTop;
  const first = Math.max(0, Math.floor(top / ROW) - 5);
  const last = Math.min(view.length, Math.ceil((top + box.clientHeight) / ROW) + 5);
  let html = `<div style="height:${view.length * ROW}px"></div>`;
  for (let i = first; i < last; i++) html += rowHtml(view[i], i);
  box.innerHTML = html;
}

let raf = 0;
$('#list').addEventListener('scroll', () => {
  if (!raf) raf = requestAnimationFrame(() => { raf = 0; if (!dragId) renderList(); });
});

$('#list').addEventListener('click', async (e) => {
  const row = e.target.closest('.row');
  if (!row) return;
  const c = byId.get(row.dataset.id);
  const act = e.target.closest('[data-act]')?.dataset.act;
  const i = view.indexOf(c);
  try {
    if (act === 'star') {
      if (!c.favorite) c.fav_pos = favIds().length; // neue Favoriten ans Ende
      await api('/api/favorite', { id: c.id, on: !c.favorite });
      c.favorite = !c.favorite;
      if (!c.favorite) c.fav_pos = null;
      applyFilters(true);
    } else if (act === 'watch') {
      await select(c);
      playHere();
    } else if (act === 'cast') {
      await select(c);
      await castHere();
    } else if (act === 'up' && i > 0) {
      await moveNextTo(c.id, view[i - 1].id, false);
    } else if (act === 'down' && i < view.length - 1) {
      await moveNextTo(c.id, view[i + 1].id, true);
    } else if (act === 'edit') {
      await renameChannel(c);
    } else if (act === 'fallbacks') {
      await openFallbacks(c);
    } else if (act === 'replace') {
      await replaceChannel(c);
    } else if (!act) {
      await select(c);
    }
  } catch (err) { say(err.message, true); }
});

/* Ein Favorit ist aus der Liste verschwunden (neue Adresse): alles (Platz, Plex-Nummer, Serien, geplante Aufnahmen)
   auf einen Sender der aktuellen Liste übertragen. Eindeutige Fälle erledigt der Server beim Listen-Update selbst. */
async function replaceChannel(c) {
  const cands = await api(`/api/channels/${encodeURIComponent(c.id)}/successors`);
  if (!cands.length) { say(t('replace.none', { name: c.name }), true); return; }
  const to = await askChoice({ title: t('replace.title', { name: c.name }), message: t('replace.msg'), ok: t('replace.ok'),
    choices: cands.map((x) => ({ value: x.id, label: `${x.name}${x.host ? ' · ' + x.host : ''}` })) });
  if (!to) return;
  const r = await api('/api/channels/replace', { old: c.id, new: to });
  say(t('replace.done', { rules: r.rules, recs: r.recordings }));
  await loadAll();
}

/* Fallback-Quellen pro Favorit: Reihenfolge und gesperrte Alternativen verwalten */
let fbState = null;
function renderFallbackDialog() {
  if (!fbState) return;
  const dlg = $('#fbDlg');
  $('#fbDlgTitle').textContent = t('fb.title', { name: fbState.name });
  $('#fbPrimary').textContent = t('fb.primary', { host: fbState.primary.host || fbState.primary.url });
  const activeRow = $('#fbActiveRow');
  if (fbState.active) {
    $('#fbActiveText').textContent = t('fb.activeTip', { host: fbState.active.host || fbState.active.url, list: fbState.active.list || '' });
    activeRow.hidden = false;
  } else {
    activeRow.hidden = true;
  }
  const box = $('#fbList');
  if (!fbState.candidates.length) {
    box.innerHTML = `<p class="hnote">${esc(t('fb.none'))}</p>`;
    return;
  }
  box.innerHTML = fbState.candidates.map((x, idx) => {
    const tags = [x.host, x.list, x.active ? t('fb.activeTag') : '', x.offline ? t('offline') : ''].filter(Boolean).join(' · ');
    return `<div class="fbrow${x.blocked ? ' blocked' : ''}" data-idx="${idx}">` +
      `<div class="fbinfo"><b>${esc(x.name)}</b><small>${esc(tags)}</small></div>` +
      `<div class="lbtns">` +
      `<button class="ghost small" data-fb="up" type="button"${idx === 0 ? ' disabled' : ''}>▲</button>` +
      `<button class="ghost small" data-fb="down" type="button"${idx === fbState.candidates.length - 1 ? ' disabled' : ''}>▼</button>` +
      `<button class="ghost small" data-fb="block" type="button" title="${esc(t(x.blocked ? 'fb.unblock' : 'fb.block'))}">${x.blocked ? '✓' : '✕'}</button>` +
      `</div></div>`;
  }).join('');
  if (!dlg.open) dlg.showModal();
}

async function openFallbacks(c) {
  fbState = await api(`/api/channels/${encodeURIComponent(c.id)}/fallbacks`);
  renderFallbackDialog();
}

$('#fbList')?.addEventListener('click', (e) => {
  const btn = e.target.closest('[data-fb]');
  if (!btn || !fbState) return;
  const idx = Number(btn.closest('.fbrow').dataset.idx);
  const what = btn.dataset.fb;
  const arr = fbState.candidates;
  if (what === 'up' && idx > 0) [arr[idx - 1], arr[idx]] = [arr[idx], arr[idx - 1]];
  else if (what === 'down' && idx < arr.length - 1) [arr[idx], arr[idx + 1]] = [arr[idx + 1], arr[idx]];
  else if (what === 'block') arr[idx].blocked = !arr[idx].blocked;
  renderFallbackDialog();
});
$('#fbReset')?.addEventListener('click', async () => {
  if (!fbState) return;
  try {
    fbState = await api(`/api/channels/${encodeURIComponent(fbState.channel_id)}/fallbacks/reset`, {});
    renderFallbackDialog();
    await loadAll();
    say(t('fb.resetDone'));
  } catch (err) { say(err.message, true); }
});
$('#fbSave')?.addEventListener('click', async () => {
  if (!fbState) return;
  const order = fbState.candidates.filter((x) => !x.blocked).map((x) => x.url);
  const blocked = fbState.candidates.filter((x) => x.blocked).map((x) => x.url);
  try {
    fbState = await api(`/api/channels/${encodeURIComponent(fbState.channel_id)}/fallbacks`, { order, blocked });
    $('#fbDlg').close();
    await loadAll();
    say(t('fb.saved'));
  } catch (err) { say(err.message, true); }
});
$('#fbCancel')?.addEventListener('click', () => $('#fbDlg').close());
$('#fbDlgClose')?.addEventListener('click', () => $('#fbDlg').close());

async function renameChannel(c) {
  const n = await askText({ title: t('dlg.rename'), message: t('row.renamePrompt', { orig: c.original }), value: c.name, ok: t('dlg.save') });
  if (n === null) return;
  await api('/api/rename', { id: c.id, name: n });
  c.renamed = n.trim() !== '';
  c.name = c.renamed ? n.trim() : c.original;
  if (selected && selected.id === c.id) $('#title').textContent = c.name;
  applyFilters(true);
}

/* Ziehen (Maus). Auf Touch-Geräten funktionieren die Pfeile ▲▼. */
const list = $('#list');
list.addEventListener('dragstart', (e) => {
  const row = e.target.closest('.row');
  if (!row || !reorderable()) return;
  dragId = row.dataset.id;
  e.dataTransfer.effectAllowed = 'move';
  e.dataTransfer.setData('text/plain', dragId);
  row.classList.add('dragging');
});
list.addEventListener('dragover', (e) => {
  if (!dragId) return;
  e.preventDefault();
  list.querySelectorAll('.drop').forEach((r) => r.classList.remove('drop'));
  const row = e.target.closest('.row');
  if (row) row.classList.add('drop');
  const r = list.getBoundingClientRect(); // am Rand automatisch scrollen
  if (e.clientY < r.top + 36) list.scrollTop -= 14;
  else if (e.clientY > r.bottom - 36) list.scrollTop += 14;
});
list.addEventListener('keydown', (e) => { if (e.key === 'Enter' && e.target.classList && e.target.classList.contains('row')) e.target.click(); });
list.addEventListener('drop', async (e) => {
  if (!dragId) return;
  e.preventDefault();
  const row = e.target.closest('.row');
  const src = dragId;
  dragId = null;
  if (!row || row.dataset.id === src) { renderList(); return; }
  const after = view.findIndex((c) => c.id === src) < view.findIndex((c) => c.id === row.dataset.id);
  await moveNextTo(src, row.dataset.id, after);
});
list.addEventListener('dragend', () => { dragId = null; renderList(); });

function setTab(t) {
  tab = t;
  $('#setmsg').textContent = '';
  remember('tab', t);
  for (const [key, id] of [['all', '#tabAll'], ['fav', '#tabFav'], ['guide', '#tabGuide'], ['help', '#tabHelp'], ['settings', '#tabSettings'], ['dvr', '#tabDvr']]) {
    $(id).classList.toggle('on', t === key);
    $(id).setAttribute('aria-selected', String(t === key));
  }
  $('main').classList.toggle('guide-mode', t === 'guide');
  $('main').classList.toggle('help-mode', t === 'help');
  $('main').classList.toggle('settings-mode', t === 'settings');
  $('main').classList.toggle('dvr-mode', t === 'dvr');
  if (window.dashTick) dashTick();
  if (t === 'guide') { gFrom = guideStart(); loadGuide(); }
  else if (t === 'help') loadHelp();
  else if (t === 'settings') { loadNetworks(); loadPlexAddr(); loadBoxCard(); loadLogging(); loadLists(); loadDvrSettings(); }
  else if (t === 'dvr') { setDvrView(dvrView, false); loadDvrSettings(); loadRecordings(); }
  else applyFilters(false);
}
// Unter-Tabs in Hilfe und Einstellungen: jede Karte trägt data-sub, sichtbar ist nur die der gewählten Seite
function setSub(root, sub, save = true) {
  const box = $('#' + root);
  const known = [...box.querySelectorAll('.subtab')].map((b) => b.dataset.sub);
  if (!known.includes(sub)) sub = known[0];
  box.querySelectorAll('.subtab').forEach((b) => {
    b.classList.toggle('on', b.dataset.sub === sub);
    b.setAttribute('aria-selected', String(b.dataset.sub === sub));
  });
  box.querySelectorAll('[data-sub]:not(.subtab)').forEach((el) => el.classList.toggle('sub-off', el.dataset.sub !== sub));
  if (save) remember('sub.' + root, sub);
  box.querySelector('.subtab.on')?.scrollIntoView({ inline: 'center', block: 'nearest' });   // am Handy steht die Leiste sonst halb draußen
  if (window.dashTick) dashTick();
}
for (const root of ['help', 'settings']) {
  $('#' + root).querySelectorAll('.subtab').forEach((b) => { b.onclick = () => setSub(root, b.dataset.sub); });
  let saved = '';
  try { saved = localStorage.getItem('sub.' + root) || ''; } catch (_) { /* egal */ }
  setSub(root, saved, false);
}
$('#tabGuide').onclick = () => setTab('guide');
$('#tabHelp').onclick = () => setTab('help');
$('#tabSettings').onclick = () => setTab('settings');
$('#tabDvr').onclick = () => setTab('dvr');
$('#tabAll').onclick = () => setTab('all');
$('#tabFav').onclick = () => setTab('fav');
$('#sort').addEventListener('change', (e) => { sortMode = e.target.value; remember('sortMode', sortMode); applyFilters(true); });
['#q', '#country', '#group', '#health'].forEach((s) => $(s).addEventListener('input', () => { applyFilters(false); markFilter(); }));
$('#health').addEventListener('change', () => remember('health', $('#health').value));

/* ---------- Eigene Filter ---------- */
let savedFilters = [];
const filterNow = () => ({ q: $('#q').value, country: $('#country').value, group: $('#group').value, health: $('#health').value });
function renderFilters() {
  const sel = $('#savedFilter'), cur = sel.value;
  sel.innerHTML = `<option value="">${esc(t('f.none'))}</option>` + savedFilters.map((f) => `<option value="${esc(f.name)}">${esc(f.name)}</option>`).join('');
  sel.value = savedFilters.some((f) => f.name === cur) ? cur : '';
  $('#filterDel').hidden = !sel.value;
}
function markFilter() {                      // von Hand geändert: der gespeicherte Filter gilt nicht mehr
  const f = savedFilters.find((x) => x.name === $('#savedFilter').value);
  if (f && JSON.stringify(filterNow()) !== JSON.stringify({ q: f.q, country: f.country, group: f.group, health: f.health })) { $('#savedFilter').value = ''; $('#filterDel').hidden = true; }
}
async function loadFilters() {
  try { savedFilters = await api('/api/filters'); } catch (_) { savedFilters = []; }
  renderFilters();
}
$('#savedFilter').addEventListener('change', (e) => {
  const f = savedFilters.find((x) => x.name === e.target.value);
  $('#filterDel').hidden = !f;
  if (!f) return;
  $('#q').value = f.q;
  $('#country').value = f.country;
  $('#group').value = f.group;
  $('#health').value = f.health;
  remember('health', f.health);
  applyFilters(false);
});
$('#filterSave').onclick = async () => {
  const name = await askText({ title: t('f.saveTitle'), message: t('f.saveMsg'), value: $('#savedFilter').value, ok: t('f.save') });
  if (!name || !name.trim()) return;
  try {
    savedFilters = await api('/api/filters', { name, ...filterNow() });
    renderFilters();
    $('#savedFilter').value = name.trim().slice(0, 60);
    $('#filterDel').hidden = false;
  } catch (e) { say(e.message, true); }
};
$('#filterDel').onclick = async () => {
  try {
    savedFilters = await api('/api/filters/remove', { name: $('#savedFilter').value });
    $('#savedFilter').value = '';
    renderFilters();
  } catch (e) { say(e.message, true); }
};

/* ---------- Hilfe ---------- */
const copyBtn = (text) => `<button class="copy ghost" data-copy="${esc(text)}" title="${esc(t('copyTip'))}">${esc(t('copy'))}</button>`;
const kvRow = (label, value, extra) =>
  `<div class="kv${extra || ''}"><span class="lbl">${esc(label)}</span><code>${esc(value)}</code>${copyBtn(value)}</div>`;

async function copyText(text) {
  try { await navigator.clipboard.writeText(text); return true; } catch (_) { /* unsicherer Kontext (http://192.168…): Ersatzweg */ }
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.style.cssText = 'position:fixed;opacity:0';
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch (_) { /* egal */ }
  ta.remove();
  return ok;
}
document.addEventListener('click', async (e) => {
  const b = e.target.closest('button.copy');
  if (!b) return;
  const old = b.textContent;
  b.textContent = (await copyText(b.dataset.copy)) ? t('copied') : t('copyFail');
  setTimeout(() => { b.textContent = old; }, 1300);
});

async function loadHelp() {
  let h;
  try { h = await api('/api/help'); } catch (e) { $('#helpAddrs').textContent = t('help.fail', { err: e.message }); return; }
  $('#helpPort').textContent = h.port;
  $('#helpYou').textContent = h.you || location.host;
  $('#helpAddrs').innerHTML = h.addresses.map((a) =>
    `<div class="kv${a.for_box ? ' box' : ''}"><code>${esc(a.url)}</code>${copyBtn(a.url)}` +
    `<small>${a.kind === 'hostname' ? t('addr.hostname') : `${esc(a.iface)} · ${esc(t('addr.' + a.kind))}`}` +
    `${a.for_box ? t('addr.forBox') : ''}</small></div>`).join('');
  const p = h.plex;
  $('#helpTag').textContent = p.tag;
  $('#helpPlex').innerHTML =
    kvRow(t('help.tunerAddr'), p.tuner) + kvRow(t('help.xmltv'), p.xmltv) +
    kvRow(t('help.discover'), p.discover) + kvRow(t('help.lineup'), p.lineup) +
    kvRow(t('help.stream'), p.stream) + kvRow(t('help.logo'), p.logo) + kvRow(t('help.devId'), p.device_id) +
    `<div class="kv"><span class="lbl">${esc(t('help.tuners'))}</span><code>${esc(t('help.tunersBusy', { busy: p.busy, tuners: p.tuners }))}</code></div>`;
  $('#helpNums summary').textContent = t('help.nums', { n: p.channels.length });
  $('#helpNumList').innerHTML = p.channels.length
    ? p.channels.map((c) => `<div><span>${c.nr}</span>${esc(c.name)}</div>`).join('')
    : `<div class="hnote">${esc(t('help.noFavs'))}</div>`;
  const c = h.cast;
  $('#helpCast').innerHTML = kvRow(t('help.boxName'), c.name) + kvRow(t('help.boxHost'), c.host || '-') +
    (c.pc_ip ? kvRow(t('help.pcIp'), c.pc_ip) + kvRow(t('help.castLink'), c.stream) : '');
  const s = h.system;
  $('#helpSys').innerHTML = kvRow(t('help.version'), s.version) + kvRow(t('help.dataDir'), s.data_dir) + kvRow('ffmpeg', s.ffmpeg) +
    `<div class="kv"><span class="lbl">${esc(t('help.ffprobe'))}</span><code>${esc(s.ffprobe ? t('help.found') : t('help.notFound'))}</code></div>` +
    `<div class="kv"><span class="lbl">${esc(t('help.pillow'))}</span><code>${esc(s.pillow ? t('help.found') : t('help.noPillow'))}</code></div>` +
    `<div class="kv"><span class="lbl">${esc(t('help.encoders'))}</span><code>${esc(s.encoders.join(', ') || '-')}</code></div>` +
    kvRow(t('help.playlist'), s.playlist_url) +
    `<div class="kv"><span class="lbl">${esc(t('help.channels'))}</span><code>${s.channels}</code></div>`;
}

/* ---------- TV-Guide ---------- */
const PX_H = 240;        // Pixel pro Stunde (30 min = 120 px)
const G_HOURS = 12;      // Breite des Fensters
let gFrom = 0;           // Fensterbeginn (Unix-Sekunden)
let gData = {};

const guideStart = () => { const n = nowSec(); return n - (n % 1800) - 1800; };
const guideChannels = () => channels.filter((c) => c.favorite).sort(SORTS[sortMode]).slice(0, 60);

async function loadGuide() {
  const list = guideChannels();
  if (!list.length) { gData = {}; renderGuide(); return; }
  const to = gFrom + G_HOURS * 3600;
  try {
    gData = await api(`/api/epg/guide?ids=${list.map((c) => c.id).join(',')}&from=${gFrom}&to=${to}`);
  } catch (e) { gData = {}; say(t('guide.loadFail', { err: e.message }), true); }
  renderGuide();
}

function renderGuide() {
  const list = guideChannels();
  const to = gFrom + G_HOURS * 3600;
  const W = G_HOURS * PX_H;
  const n = nowSec();
  $('#grange').textContent = `${new Date(gFrom * 1000).toLocaleString(locale(), { weekday: 'short', hour: '2-digit', minute: '2-digit' })} bis ${fmtTime(to)}`;
  if (!list.length) {
    $('#gcanvas').innerHTML = `<div class="epgnone gempty">${esc(t('guide.empty'))}</div>`;
    return;
  }
  let head = `<div class="grow ghead"><div class="gch"></div><div class="gline" style="width:${W}px">`;
  for (let t = 0; t < G_HOURS * 2; t += 1) {
    head += `<span class="gtick${t % 2 ? ' half' : ''}" style="left:${(t * PX_H) / 2}px">${t % 2 ? '' : fmtTime(gFrom + t * 1800)}</span>`;
  }
  head += '</div></div>';
  const nowLine = n >= gFrom && n < to ? `<div class="gnowline" style="left:${((n - gFrom) / 3600) * PX_H}px"></div>` : '';
  const rows = list.map((c) => {
    const items = gData[c.id] || [];
    const blocks = items.map((p) => {
      const a = Math.max(p.start, gFrom);
      const b = Math.min(p.stop, to);
      if (b <= a) return '';
      const left = ((a - gFrom) / 3600) * PX_H;
      const w = Math.max(2, ((b - a) / 3600) * PX_H - 2);
      const cur = p.start <= n && n < p.stop;
      return `<div class="gp${cur ? ' now' : ''}" data-id="${c.id}" data-start="${p.start}" data-stop="${p.stop}" style="left:${left.toFixed(0)}px;width:${w.toFixed(0)}px" ` +
        `title="${esc(p.title)} (${fmtTime(p.start)}-${fmtTime(p.stop)})"><b>${esc(p.title)}</b><small>${fmtTime(p.start)}</small></div>`;
    }).join('');
    const logo = c.logo ? `<img class="logo" loading="lazy" referrerpolicy="no-referrer" src="${esc(c.logo)}" alt="" onerror="this.style.visibility='hidden'">` : '<span class="logo"></span>';
    const playing = `${playingClasses(c.id)}${c.offline ? ' off' : ''}`;
    return `<div class="grow${playing}" data-id="${c.id}"><div class="gch" data-id="${c.id}"><span class="gbadges">${offBadge(c)}${badgesFor(c.id)}</span>${logo}<span class="gname">${esc(c.name)}</span>` +
      `<button class="ic play" data-act="watch" title="${esc(t('row.watch'))}" aria-label="${esc(t('row.watch'))}">${ICON_PLAY}</button>` +
      `<button class="ic cast" data-act="cast" title="${esc(t('row.cast'))}" aria-label="${esc(t('row.cast'))}" ${castUsable() ? '' : 'disabled'}>${ICON_CAST}</button></div>` +
      `<div class="gline" style="width:${W}px">${items.length ? '' : `<div class="gnone">${esc(t('guide.nodata'))}</div>`}${blocks}${nowLine}</div></div>`;
  });
  $('#gcanvas').innerHTML = head + rows.join('');
}

let showSeq = 0;   // guards against a stale description fetch landing on a dialog reopened for a different show meanwhile
async function showProgramme(c, p) {
  const seq = ++showSeq;
  $('#showDlgTitle').textContent = p.title;
  $('#showDlgChan').textContent = `${c.name} · ${fmtTime(p.start)}-${fmtTime(p.stop)}`;
  $('#showDlgBody').innerHTML = '';
  $('#showDlgWatch').textContent = t('row.watch');
  $('#showDlgCast').textContent = t('row.cast');
  $('#showDlgCast').disabled = !castUsable();
  $('#showDlgRecord').textContent = t('sd.record');
  $('#showDlgSeries').textContent = t('sd.series');
  $('#showDlgSeries').disabled = false;
  $('#showDlg').dataset.id = c.id;   // read by the dialog's Watch/Cast/Record buttons
  $('#showDlg').dataset.title = p.title;
  $('#showDlg').dataset.start = p.start;
  $('#showDlg').dataset.stop = p.stop;
  if (window.mq && window.mq.matches) history.pushState({ k: 'showDlg' }, '');
  $('#showDlg').showModal();
  try {
    const r = await api(`/api/epg/channel/${c.id}?from=${p.start - 1}&to=${p.stop + 1}`);
    if (seq !== showSeq || !$('#showDlg').open) return;   // dialog closed or reopened for another show meanwhile
    const full = r.programmes.find((x) => x.start === p.start && x.stop === p.stop);
    if (!full) return;
    const ep = epLabel(full);
    $('#showDlgBody').innerHTML =
      (ep || full.sub_title ? `<div class="epline">${ep ? `<span class="eplabel">${esc(ep)}</span> ` : ''}${esc(full.sub_title || '')}</div>` : '') +
      (full.category ? `<span class="epgcat">${esc(full.category)}</span>` : '') +
      (full.desc ? `<p class="epgdesc">${esc(full.desc.replace(/\\r\\n|\\n|\\r/g, '\n'))}</p>` : '');
  } catch (_) { /* Beschreibung ist optional: Dialog bleibt mit Titel/Zeit offen */ }
}

$('#guide').addEventListener('click', async (e) => {
  const el = e.target.closest('[data-id]');
  if (!el) return;
  const c = byId.get(el.dataset.id);
  const act = e.target.closest('[data-act]')?.dataset.act;
  try {
    if (el.classList.contains('gp')) {
      await showProgramme(c, { title: el.querySelector('b').textContent, start: Number(el.dataset.start), stop: Number(el.dataset.stop) });
      return;
    }
    await select(c);
    if (act === 'watch') playHere();
    else if (act === 'cast') await castHere();
    $('#right').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  } catch (err) { say(err.message, true); }
});
$('#showDlgClose').addEventListener('click', () => $('#showDlg').close());
// history.state.k alone says whether THIS dialog pushed the current entry: don't also gate on
// window.mq here, or resizing to desktop while the dialog is open would orphan that entry.
$('#showDlg').addEventListener('close', () => { if (history.state && history.state.k === 'showDlg') history.back(); });
$('#showDlgWatch').addEventListener('click', async () => {
  const c = byId.get($('#showDlg').dataset.id);
  if (!c) return;
  $('#showDlg').close();
  try { await select(c); playHere(); } catch (err) { say(err.message, true); }
});
$('#showDlgCast').addEventListener('click', async () => {
  const c = byId.get($('#showDlg').dataset.id);
  if (!c) return;
  $('#showDlg').close();
  try { await select(c); await castHere(); } catch (err) { say(err.message, true); }
});
$('#showDlgSeries').addEventListener('click', async () => {
  const d = $('#showDlg').dataset;
  $('#showDlgSeries').disabled = true;
  try {
    const rule = await api('/api/dvr/series', { channel_id: d.id, title: d.title });
    $('#showDlg').close();
    say(t('dvr.series.created', { title: rule.title, n: rule.scheduled }));
    if (document.querySelector('#dvr') && $('#dvr').offsetParent) await loadRecordings();
  } catch (err) { say(err.message, true); $('#showDlgSeries').disabled = false; }
});
$('#showDlgRecord').addEventListener('click', () => {
  const d = $('#showDlg').dataset;
  $('#showDlg').close();
  prefillDvrForm({ channelId: d.id, title: d.title, start: Number(d.start), stop: Number(d.stop) });
});
$('#gPrev').onclick = () => { gFrom -= 3 * 3600; loadGuide(); };
$('#gNext').onclick = () => { gFrom += 3 * 3600; loadGuide(); };
$('#gNow').onclick = () => { gFrom = guideStart(); loadGuide(); };

$('#playcap').addEventListener('click', (e) => {
  const c = byId.get(e.target.closest('[data-id]')?.dataset.id);
  if (c) select(c).catch((err) => say(err.message, true));
});

/* ---------- Auswahl und Wiedergabe ---------- */
async function select(c) {
  selected = c;
  remember('selected', c.id);
  $('#title').textContent = c.name;
  $('#title').removeAttribute('data-i18n');
  updateScope();
  document.body.classList.add('has-sel');
  $('#watchBtn').disabled = false;
  $('#testBtn').disabled = false;
  $('#extTestBtn').disabled = false;
  $('#castBtn').disabled = !castUsable();
  $('#retry').hidden = true;
  say('');
  loadEpgCard();
  refreshPlaying();
  renderList();
  const pb = await api(`/api/playback/${c.id}`);
  $('#mode').value = pb.mode;
  $('#encoder').value = pb.encoder || '';
  if (pb.forced === 'dash' && selected === c) say(t('say.dash'));
  else if (pb.forced === 'pipeline' && selected === c) say(t('say.pipeline'));
}

function stopLocal() {
  localId = null;
  refreshPlaying();
  if (hls) { hls.destroy(); hls = null; }
  const v = $('#video');
  v.pause();
  v.removeAttribute('src');
  v.load();
  $('#unwatchBtn').disabled = true;
  document.body.classList.remove('watching');   // ohne Stream kein leeres Bildfenster
}

// Ausdrücklich beenden: kein Pausieren, der Stream wird abgebaut und nach dem Neuladen nicht wieder aufgenommen.
$('#miniStop').onclick = () => $('#unwatchBtn').click();
$('#unwatchBtn').onclick = () => {
  stopLocal();
  remember('resume', '');
  $('#retry').hidden = true;
  say('');
};

// Nach dem Neuladen darf der Browser Autoplay mit Ton ablehnen: dann stumm starten statt gar nicht.
function startVideo(v) {
  v.play().catch(() => {
    v.muted = true;
    autoMuted = true;
    v.play().then(() => say(t('say.muted')))
      .catch(() => say(t('say.clickPlay')));
  });
}

function fatal(d) {
  localId = null;
  $('#unwatchBtn').disabled = true;
  document.body.classList.remove('watching');
  refreshPlaying();
  remember('resume', '');
  const net = d.type === Hls.ErrorTypes.NETWORK_ERROR && d.details !== Hls.ErrorDetails.MANIFEST_PARSING_ERROR;
  say(net ? t('say.netErr') : t('say.fmtErr'), true);
  $('#retry').hidden = net;
}

function playHere() {
  if (!selected) return;
  const playId = selected.id;
  stopLocal();
  remember('resume', playId); // nach Neuladen fortsetzen
  if (autoMuted) { $('#video').muted = false; autoMuted = false; }
  $('#retry').hidden = true;
  say(t('say.loading'));
  $('#unwatchBtn').disabled = false;                         // auch während des Ladens abbrechbar
  document.body.classList.add('watching');
  const src =`/stream/${selected.id}.m3u8?t=browser&sh=${Math.round(screen.height * (window.devicePixelRatio || 1))}`;
  const v = $('#video');
  if (window.Hls && Hls.isSupported()) {
    // Neukodieren braucht bis zum ersten Segment oft 10 s und mehr (Standard-Timeout von hls.js: 10 s)
    const slow = { maxTimeToFirstByteMs: 45000, maxLoadTimeMs: 45000,
      timeoutRetry: { maxNumRetry: 0, retryDelayMs: 0, maxRetryDelayMs: 0 },
      errorRetry: { maxNumRetry: 1, retryDelayMs: 1000, maxRetryDelayMs: 8000 } };
    hls = new Hls({ manifestLoadPolicy: { default: slow } });
    hls.on(Hls.Events.ERROR, (_e, d) => { if (d.fatal) fatal(d); });
    hls.on(Hls.Events.MANIFEST_PARSED, () => { say(''); localId = playId; refreshPlaying(); startVideo(v); });
    hls.loadSource(src);
    hls.attachMedia(v);
  } else {
    v.src = src;
    localId = playId;
    refreshPlaying();
    startVideo(v);
  }
}

// Der lokale Player bleibt dabei unberührt: Browser und Box laufen unabhängig voneinander.
function openBoxSettings() {
  setTab('settings');
  setSub('settings', 'net');
  loadNetworks(); loadPlexAddr(); loadBoxCard();
  say(t('box.none'), true);
  $('#boxCard').scrollIntoView({ block: 'start' });
}

async function castHere() {
  if (!selected) return;
  if (!boxConfigured) { openBoxSettings(); return; }
  const id = selected.id;
  say(t('say.sendingBox'));
  try {
    await api('/api/cast/play', { id });
    say(t('say.playing'));
    // Die Box braucht bis PLAYING oft 10 s und mehr: so lange gilt der gecastete Sender als aktiv.
    boxChan = id;
    boxPending = { id, until: Date.now() + 25000 };
    refreshPlaying();
  } catch (e) { say(t('say.castFail', { err: e.message }), true); }
}

async function retranscode() {
  await api('/api/playback', { id: selected.id, mode: 'transcode', encoder: $('#encoder').value || null, as_default: false });
  $('#mode').value = 'transcode';
  playHere();
}

/* ---------- Offline-Markierung ---------- */
function setOffline(id, off, msg) {
  const c = byId.get(id);
  if (!c || (!!c.offline === !!off && (c.offline_msg || '') === (off ? msg || '' : ''))) return false;
  c.offline = off || undefined;
  c.offline_msg = off ? (msg || '') : undefined;
  return true;
}
function setInfo(id, info) {
  const c = byId.get(id);
  const next = info && Object.keys(info).length ? info : undefined;
  if (!c || JSON.stringify(c.info) === JSON.stringify(next)) return false;
  c.info = next;
  return true;
}
function setFallbackActive(id, fb) {
  const c = byId.get(id);
  const next = fb || undefined;
  if (!c || JSON.stringify(c.fallback_active) === JSON.stringify(next)) return false;
  c.fallback_active = next;
  return true;
}
function applyResult(id, r) { // r: { ok, error, info, fallback_active? }
  return setOffline(id, !r.ok, r.error) | setInfo(id, r.ok ? r.info : null) | setFallbackActive(id, r.fallback_active);
}
function redrawMarks() { renderList(); if (tab === 'guide') renderGuide(); }

// Läuft ein Sender tatsächlich (Bild im Browser oder PLAYING auf der Box), ist er nicht offline.
function markOnline(id) {
  const c = byId.get(id);
  if (!c || !c.offline) return;
  setOffline(id, false);
  redrawMarks();
  api('/api/online', { id }).catch(() => { /* Markierung bleibt dann beim nächsten Laden */ });
}
$('#video').addEventListener('playing', () => { if (localId) markOnline(localId); });

/* ---------- Ganze Liste testen ---------- */
let testRunning = false;
let testState = null;   // letzter Stand des Listentests (für die Anzeige nach einem Sprachwechsel)
let testSince = 0;       // wie viele Ergebnisse des Laufs wir schon haben
let testTimer = 0;
const fmtDur = (s) => (s < 90 ? t('dur.s', { n: Math.round(s) }) : t('dur.min', { n: Math.round(s / 60) }));

function showTest(st) {
  testRunning = st.running;
  $('#testStop').hidden = !st.running;
  $('#testAll').disabled = st.running || !view.length;
  testState = st;
  $('#testinfo').textContent = st.running ? t('test.running', st)
    : (st.total ? t('test.last', st) : '');
}

async function pollTest() {
  clearTimeout(testTimer);
  let st;
  try { st = await api(`/api/testrun?since=${testSince}`); } catch (_) { testTimer = setTimeout(pollTest, 5000); return; }
  testSince = st.next;
  let touched = false;
  for (const r of st.changes) touched = !!applyResult(r.id, r) || touched;
  if (touched) redrawMarks();
  const was = testRunning;
  showTest(st);
  if (tab === 'settings') { if (was && !st.running) loadLists(); else renderLists(); }
  if (st.running) testTimer = setTimeout(pollTest, 1500);
}

$('#testAll').onclick = async () => {
  const ids = view.map((c) => c.id);
  if (!ids.length) return;
  if (ids.length > 50 && !(await askConfirm({ title: t('dlg.test'), message: t('test.confirm', { n: ids.length, dur: fmtDur((ids.length * 1.7) / 10) }), ok: t('dlg.testGo') }))) return;
  try {
    testSince = 0;
    await api('/api/testrun', { ids });
    pollTest();
  } catch (e) { say(e.message, true); }
};
$('#testStop').onclick = () => api('/api/testrun/stop', {}).then(() => setTimeout(pollTest, 400)).catch((e) => say(e.message, true));

// Schonend: ein Aufruf = Playlist + wenige KB eines Abschnitts der kleinsten Stufe; der Server prüft nie mehrere zugleich.
async function testStream() {
  if (!selected) return;
  const btn = $('#testBtn');
  const name = selected.name;
  btn.disabled = true;
  say(t('say.testing'));
  const id = selected.id;
  try {
    const r = await api('/api/test', { id });
    if (applyResult(id, r)) redrawMarks();
    if (r.ok) {
      const parts = [r.kind, r.media, r.detail].filter(Boolean).join(' · ');
      say(t('say.testOk', { name, parts, sec: (r.ms / 1000).toFixed(1), kb: Math.round(r.bytes / 1024) }));
    } else say(t('say.testBad', { name, err: serverMsg(r.error) }), true);
  } catch (e) { say(t('say.testFail', { err: e.message }), true); }
  btn.disabled = !selected;
}
$('#testBtn').onclick = testStream;
async function testStreamExtended() {
  if (!selected) return;
  const btn = $('#extTestBtn');
  const testBtn = $('#testBtn');
  const name = selected.name;
  btn.disabled = true;
  testBtn.disabled = true;
  say(t('say.extTesting', { name }));
  const id = selected.id;
  try {
    const r = await api('/api/test/extended', { id });
    if (applyResult(id, r)) redrawMarks();
    if (r.ok) {
      const cat = t(`stab.${r.stability}`);
      say(t('say.extTestOk', {
        name, cat, stalls: r.stalls, stall_s: r.stall_seconds, err: r.errors,
        mb: (r.bytes / 1048576).toFixed(1), sec: (r.ms / 1000).toFixed(0),
      }), r.stability === 'unusable');
    } else say(t('say.testBad', { name, err: serverMsg(r.error) }), true);
  } catch (e) { say(t('say.testFail', { err: e.message }), true); }
  btn.disabled = !selected;
  testBtn.disabled = !selected;
}
$('#extTestBtn').onclick = testStreamExtended;
$('#watchBtn').onclick = playHere;
$('#castBtn').onclick = castHere;
$('#retry').onclick = () => retranscode().catch((e) => say(e.message, true));
$('#applyPb').onclick = async () => {
  try {
    const one = $('#scopeOne').checked && selected;
    await api('/api/playback', {
      id: one ? selected.id : null, mode: $('#mode').value,
      encoder: $('#encoder').value || null, as_default: !one,
    });
    say(t('pbs.saved'));
  } catch (e) { say(e.message, true); }
};

/* ---------- TV-Box ---------- */
// Die Box hängt oft im WLAN-Hotspot des PCs: einzelne Abfragen schlagen kurz fehl, obwohl der Stream weiterläuft.
// Erst nach BOX_GRACE leeren Antworten in Folge (je 4 s) verschwindet die Markierung.
const BOX_GRACE = 3;
let boxMisses = 0;
let lastBox = null;       // letzter Status der Box (für die Anzeige nach einem Sprachwechsel)
function showBoxText() {
  const b = lastBox;
  $('#boxtext').textContent = !b ? t('box.unknown') : b.configured === false ? t('box.none')
    : t('box.line', { name: b.name, online: b.online ? t('box.online') : t('box.offline') }) +
      (b.state ? ` · ${b.state}` : '') + (b.title ? ` · ${b.title}` : '');
}

function settleBoxChan(chan) {
  if (boxPending && Date.now() < boxPending.until) {
    if (chan === boxPending.id) boxPending = null;  // Box hat umgeschaltet: ab jetzt zählt ihr Status
    else chan = boxPending.id;                      // noch der alte Stand, IDLE oder offline: gecasteten Sender zeigen
  } else boxPending = null;
  if (!chan && boxChan && ++boxMisses < BOX_GRACE) chan = boxChan;
  else if (chan || !boxChan) boxMisses = 0;
  boxChan = chan;
}

// Was läuft gerade wo: Plex-Streams und Browser-Fenster (alle Geräte), je Sender mit Anzahl.
// Was dort läuft, ist nicht offline (wie bei der Box).
async function pollActivity() {
  try {
    const a = await api('/api/activity');
    const nextPlex = new Map(Object.entries(a.plex || {}));
    const nextBrowser = new Map(Object.entries(a.browser || {}));
    const nextScale = a.scaling || [];
    const sk = (l) => l.map((s) => s.id + s.kind + s.height).join(',');
    const changed = mapKey(nextPlex) !== mapKey(plexMap) || mapKey(nextBrowser) !== mapKey(browserMap) || sk(nextScale) !== sk(scaleList);
    scaleList = nextScale;
    plexMap = nextPlex;
    browserMap = nextBrowser;
    plexMap.forEach((_n, id) => markOnline(id));
    browserMap.forEach((_n, id) => markOnline(id));
    if (changed) refreshPlaying(); // sofort anzeigen, nicht erst nach dem (langsameren) Box-Status
  } catch (_) { /* bei Fehlern bleibt der letzte Stand */ }
}

async function pollBox() {
  await pollActivity();
  reportViewing(true);
  try {
    const b = await api('/api/cast/status');
    const configured = b.configured !== false;
    const changed = boxOnline !== b.online || boxConfigured !== configured;
    boxOnline = b.online;
    boxConfigured = configured;
    if (changed) renderList(); // Cast-Knöpfe in den Zeilen (de)aktivieren
    settleBoxChan(b.online ? (b.channel_id || null) : null);
    if (b.online && b.state === 'PLAYING' && b.channel_id) markOnline(b.channel_id);
    refreshPlaying();
    $('#boxbar').className = (b.online ? 'on' : 'off') + (configured ? '' : ' unset');
    lastBox = b;
    showBoxText();
    $('#castBtn').disabled = !castUsable() || !selected;
    $('#castBtn').title = configured ? '' : t('row.boxSetup');
    if (b.volume != null && document.activeElement !== $('#vol')) $('#vol').value = Math.round(b.volume * 100);
    checkCastBuffering(b);
  } catch (_) {
    boxOnline = false;
    settleBoxChan(null);
    refreshPlaying();
    $('#boxbar').className = 'off';
    lastBox = null;
    showBoxText();
  }
  boxTimer = setTimeout(pollBox, 4000);
}
let boxTimer = 0;
let castStallChan = null;
let castStallCount = 0;
const castPrompted = new Set();

async function checkCastBuffering(b) {
  const cid = b.online ? b.channel_id : null;
  if (!cid || b.smooth) { castStallChan = null; castStallCount = 0; return; }
  if (cid !== castStallChan) { castStallChan = cid; castStallCount = 0; }
  const stalled = b.state === 'BUFFERING' || (b.state === 'PLAYING' && b.media && b.media.playback_rate === 0);
  if (!stalled) { castStallCount = 0; return; }
  castStallCount += 1;
  if (castStallCount < 3 || castPrompted.has(cid)) return;
  castPrompted.add(cid);
  const name = (byId.get(cid) && byId.get(cid).name) || b.title || cid;
  if (!(await askConfirm({ title: t('dlg.castTitle'), message: t('dlg.castMsg', { name }), ok: t('dlg.castOk') }))) return;
  try {
    await api('/api/cast/optimize', { id: cid });
    say(t('say.castOptimized'));
    castStallCount = 0;
  } catch (e) { say(e.message, true); }
}
function pollBoxNow() { clearTimeout(boxTimer); pollBox(); }
$('#stopBtn').onclick = () => api('/api/cast/stop', {}).then(() => { say(t('box.stopped')); boxChan = null; boxPending = null; boxMisses = 0; refreshPlaying(); }).catch((e) => say(e.message, true));
$('#vol').addEventListener('change', (e) => api('/api/cast/volume', { level: e.target.value / 100 }).catch((err) => say(err.message, true)));

/* ---------- Start / Playlist ---------- */
function showPlaylistInfo() {
  if (!state) return;
  $('#plurl').placeholder = t('pl.phUrl', { url: state.default_playlist_url });
  const age = state.playlist.age_seconds;
  $('#plinfo').textContent = t('pl.info', { n: state.playlist.count }) +
    (age != null ? t('pl.age', { age: age < 5400 ? t('dur.min', { n: Math.round(age / 60) }) : t('dur.h', { n: Math.round(age / 3600) }) }) : '') +
    (state.playlist.error ? t('pl.error', { err: serverMsg(state.playlist.error) }) : '');
}

let diskDismissedKey = '';
let lastDiskStorage = null;

function renderDiskBanner(storage) {
  if (storage !== undefined) lastDiskStorage = storage;
  const el = $('#diskBanner');
  if (!el) return;
  const warns = (lastDiskStorage && Array.isArray(lastDiskStorage.warnings)) ? lastDiskStorage.warnings : [];
  if (!warns.length) {
    diskDismissedKey = '';
    el.innerHTML = '';
    el.hidden = true;
    el.classList.remove('crit');
    return;
  }
  const key = warns.map((w) => `${w.drive}:${w.level}`).join('|');
  if (diskDismissedKey === key) {
    el.hidden = true;
    return;
  }
  const crit = lastDiskStorage.level === 'critical';
  const multi = warns.length > 1;
  const titleKey = crit ? (multi ? 'dvr.disk.critTitleMulti' : 'dvr.disk.critTitle')
                        : (multi ? 'dvr.disk.lowTitleMulti' : 'dvr.disk.lowTitle');
  const fmt = (n) => Number(n).toLocaleString(LANG, { minimumFractionDigits: 1, maximumFractionDigits: 1 });
  const items = warns.map((w) => `<code>${esc(t('dvr.disk.item', { drive: w.drive, free: fmt(w.free_gb), total: fmt(w.total_gb) }))}</code>`).join(' ');
  el.classList.toggle('crit', crit);
  el.innerHTML = `<div class="disk-banner-body"><strong>${esc(t(titleKey))}</strong> ${items}</div>` +
    `<button type="button" class="ghost small disk-banner-close" aria-label="${esc(t('dvr.disk.dismiss'))}" title="${esc(t('dvr.disk.dismiss'))}">×</button>`;
  el.hidden = false;
  el.querySelector('.disk-banner-close').onclick = () => {
    diskDismissedKey = key;
    el.hidden = true;
  };
}

async function refreshDvrStorage() {
  try {
    renderDiskBanner(await api('/api/dvr/storage'));
  } catch (_) { /* bei vorübergehenden Fehlern ignorieren */ }
}

// Hinweis über der Senderliste: was fehlt, damit überhaupt etwas läuft (ffmpeg, Senderliste)
function renderNotice() {
  const msgs = [];
  if (state && state.ffmpeg_ok === false) msgs.push(`<p>${t('nt.ffmpeg')}</p>`);
  if (state && !channels.length) {
    const err = state.playlist.error;
    msgs.push(`<p>${esc(err ? t('nt.emptyErr', { err: serverMsg(err) }) : t('nt.empty'))} <button id="ntReload" class="ghost small" type="button">${esc(t('nt.reload'))}</button></p>`);
  }
  const box = $('#notice');
  box.innerHTML = msgs.join('');
  box.hidden = !msgs.length;
  const b = $('#ntReload');
  if (b) b.onclick = async () => { b.disabled = true; try { await api('/api/playlist', { url: state.playlist.url === state.default_playlist_url ? '' : state.playlist.url }); } catch (e) { say(e.message, true); } await loadAll(); };
}

async function loadAll() {
  [state, channels] = await Promise.all([api('/api/state'), api('/api/channels')]);
  byId = new Map(channels.map((c) => [c.id, c]));
  if (selected) selected = byId.get(selected.id) || selected; // läuft weiter, auch wenn die neue Liste den Sender nicht kennt
  const fill = (sel, items) => {
    const el = $(sel);
    const cur = el.value;
    el.innerHTML = el.options[0].outerHTML + items.map((i) => `<option value="${esc(i.v)}">${esc(i.t)}</option>`).join('');
    el.value = cur;
  };
  fill('#country', state.countries.map((c) => ({ v: c, t: countryName(c) })).sort((a, b) => a.t.localeCompare(b.t, LANG)));
  fill('#group', state.groups.map((g) => ({ v: g, t: g })));
  fillChannelOptions();
  $('#encoder').innerHTML = state.encoders.map((e) => `<option value="${esc(e.id)}">${esc(e.label)}</option>`).join('');
  if (!selected) { $('#mode').value = state.defaults.mode; $('#encoder').value = state.defaults.encoder || ''; }
  showPlaylistInfo();
  renderNotice();
  renderDiskBanner(state.dvr_storage);
  $('#sort').value = sortMode;
  setTab(tab);
  if (!restored) { restored = true; await restoreSession(); }
}

// Nach dem Neuladen den zuletzt gewählten Sender wieder auswählen und, falls er lokal lief, fortsetzen.
async function restoreSession() {
  let id = '', resume = '';
  try { id = localStorage.getItem('selected') || ''; resume = localStorage.getItem('resume') || ''; } catch (_) { return; }
  const sel = byId.get(id);
  const res = byId.get(resume);
  // Lief im Browser ein anderer Sender als der gewählte, wird er trotzdem fortgesetzt.
  if (res && res !== sel) { await select(res); playHere(); }
  if (!sel) return;
  await select(sel);
  const i = view.indexOf(sel);
  if (i >= 0) { $('#list').scrollTop = Math.max(0, (i - 2) * ROW); renderList(); }
  if (res === sel) playHere();
}

$('#plLoad').onclick = async () => {
  try {
    say(t('pl.loading'));
    await api('/api/playlist', { url: $('#plurl').value });
    $('#plurl').value = '';
    await loadAll();
    await loadLists();
    say(t('pl.loaded'));
  } catch (e) { say(e.message, true); }
};

/* ---------- Sprache ---------- */
function setLang(lang, save) {
  LANG = lang;
  if (save) remember('lang', lang);
  $('#lang').value = LANG;
  applyStatic();
  renderNotice();
  renderDiskBanner();
  renderBoxCard();
  initRegionNames();
  if (!selected) {
    $('#title').setAttribute('data-i18n', 'now.none');
    $('#title').textContent = t('now.none');
  }
  readRow();
  if (state) {
    const pick = (id, key) => { const el = $(id); el.options[0].textContent = t(key); };
    pick('#country', 'f.allCountries');
    pick('#group', 'f.allGroups');
    const sel = $('#country').value;
    const opts = [...$('#country').options].slice(1);
    opts.forEach((o) => { o.textContent = countryName(o.value); });
    opts.sort((a, b) => a.textContent.localeCompare(b.textContent, LANG)).forEach((o) => $('#country').appendChild(o));
    $('#country').value = sel;
    showPlaylistInfo();
    applyFilters(true);
  }
  if (testState) showTest(testState);
  if (tab === 'guide') renderGuide();
  if (tab === 'help') loadHelp();
  renderDvrViews();
  if (selected) loadEpgCard();
  showBoxText();
  refreshPlaying(true);
  updateScope();
  renderQuality();
  renderAutostart();
  renderNetworks();
  renderPlexAddr();
  renderSlate();
  renderLogging();
  renderLists();
  renderFilters();
  if (typeof loadBoxProfile === 'function') loadBoxProfile();
  if (window.dashRender) dashRender();
  if (typeof epgSourcesShown !== 'undefined') epgSourcesShown = '';
  delete $('#epgcountries').dataset.ready;   // Ländernamen in der neuen Sprache
  refreshEpgStatus();
}
$('#lang').addEventListener('change', (e) => setLang(e.target.value, true));
window.addEventListener('resize', () => { const old = ROW; readRow(); if (old !== ROW) renderList(); });

/* ---------- DVR: Aufnahmen-Tab (Planen + Liste) ---------- */
function fillChannelOptions() {
  const sel = $('#dvrChannel');
  const cur = sel.value;
  sel.innerHTML = [...channels].sort((a, b) => a.name.localeCompare(b.name, LANG))
    .map((c) => `<option value="${esc(c.id)}">${esc(c.name)}</option>`).join('');
  if (cur) sel.value = cur;
}

function toLocalInput(sec) {
  const d = new Date(sec * 1000);
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function prefillDvrForm({ channelId, title, start, stop }) {
  setTab('dvr');
  setDvrView('plan');
  loadDvrSettings();
  loadRecordings();
  $('#dvrChannel').value = channelId;
  $('#dvrTitle').value = title;
  $('#dvrStart').value = toLocalInput(start);
  $('#dvrStop').value = toLocalInput(stop);
}

const DVR_GROUPS = [
  { key: 'active', statuses: ['warming', 'recording', 'remuxing'] },
  { key: 'scheduled', statuses: ['scheduled'] },
  { key: 'done', statuses: ['completed'] },
  { key: 'failed', statuses: ['failed'] },
];
let recordings = [];
let seriesRules = [];
let dvrShows = [];
let dvrLoaded = false;
let dvrView = 'shows';
let selectedShowKey = null;
const seriesSeason = new Map();     // show key -> chosen season
let selectedMovieId = null;
let dvrEnrichTriggered = false;
try {
  const sv = localStorage.getItem('dvr.view');
  if (['shows', 'movies', 'unclassified', 'plan'].includes(sv)) dvrView = sv;
  selectedShowKey = localStorage.getItem('dvr.show') || null;
  selectedMovieId = localStorage.getItem('dvr.movie') || null;
} catch (_) { /* egal */ }
function saveDvrNav() {
  remember('dvr.view', dvrView);
  remember('dvr.show', selectedShowKey || '');
  remember('dvr.movie', selectedMovieId || '');
}

/** 'S03E07', 'E4123', 'S03E07 (Teil 2)' from season/episode/part (the server's label if it has one). */
function epLabel(r) {
  if (r.ep_label) return r.ep_label;
  if (r.episode == null && r.season == null) return '';
  const p = (n) => String(n).padStart(2, '0');
  return (r.season != null ? `S${p(r.season)}` : '') + (r.episode != null ? `E${p(r.episode)}` : '') + (r.part ? ` (${t('dvr.series.part', { n: r.part })})` : '');
}

function setDvrView(view, save = true) {
  dvrView = view;
  if (view !== 'shows') selectedShowKey = null;
  if (view !== 'movies') selectedMovieId = null;
  if (save) saveDvrNav();
  for (const btn of document.querySelectorAll('.dvrhub-btn')) {
    btn.classList.toggle('on', btn.dataset.dvrview === view);
  }
  $('#dvrViewShows').hidden = view !== 'shows';
  $('#dvrViewMovies').hidden = view !== 'movies';
  $('#dvrViewUnclassified').hidden = view !== 'unclassified';
  $('#dvrViewPlan').hidden = view !== 'plan';
  renderDvrViews();
}

document.querySelector('.dvrhub')?.addEventListener('click', (e) => {
  const btn = e.target.closest('.dvrhub-btn');
  if (!btn) return;
  if (btn.dataset.dvrview === 'shows') selectedShowKey = null;
  if (btn.dataset.dvrview === 'movies') selectedMovieId = null;
  setDvrView(btn.dataset.dvrview);
});

let dvrPollTimer = null;

async function loadRecordings() {
  if (dvrPollTimer) { clearTimeout(dvrPollTimer); dvrPollTimer = null; }
  try {
    [recordings, seriesRules, dvrShows] = await Promise.all([
      api('/api/dvr/recordings'),
      api('/api/dvr/series'),
      api('/api/dvr/shows').catch(() => null),
    ]);
    dvrLoaded = true;
  } catch (_) { recordings = []; seriesRules = []; dvrShows = []; }
  if (!Array.isArray(dvrShows)) dvrShows = [];
  for (const r of recordings) {
    if (!r.media_type) {
      r.media_type = (r.series_id || r.season != null || r.episode != null) ? 'show' : 'unclassified';
    }
  }
  renderDvrViews();
  const busy = recordings.some((r) =>
    r.ads_status === 'pending' || r.ads_status === 'running' ||
    r.markers_status === 'pending' || r.markers_status === 'running'
  );
  if (busy) dvrPollTimer = setTimeout(loadRecordings, 2500);
  if (!dvrEnrichTriggered && dvrShows.some((s) => !s.poster_key && !s.overview)) {
    dvrEnrichTriggered = true;
    api('/api/dvr/shows/enrich', {}).then((enriched) => {
      if (Array.isArray(enriched)) { dvrShows = enriched; renderDvrViews(); }
    }).catch(() => {});
  }
}

function recButtons(r, { showEdit = true } = {}) {
  const cancelable = r.status !== 'completed' && r.status !== 'failed';
  const live = r.status === 'recording' || r.status === 'remuxing';     // watch while it records (from the start)
  const analyzing = r.ads_status === 'pending' || r.ads_status === 'running';
  return (r.status === 'completed' || live ? `<button class="primary small dvrplay" data-do="play" type="button"><svg viewBox="0 0 16 16"><path d="M4 2l10 6-10 6z"/></svg>${esc(live ? t('dvr.watchLive') : t('dvr.play'))}</button>` : '') +
    (r.status === 'completed' ? `<button class="ghost small" data-do="reanalyze" type="button"${analyzing ? ' disabled' : ''} title="${esc(t('dvr.reanalyze'))}">${esc(analyzing ? t('dvr.analyzing') : t('dvr.reanalyze'))}</button>` : '') +
    (r.retry && (r.retry.state === 'searching' || (r.retry.state === 'planned' && r.status === 'completed'))
      ? `<button class="ghost small" data-do="keep" type="button" title="${esc(t('dvr.retry.keepTip'))}">${esc(t('dvr.retry.keep'))}</button>` : '') +
    (r.retry && r.retry.state === 'off'
      ? `<button class="ghost small" data-do="retryon" type="button" title="${esc(t('dvr.retry.againTip'))}">${esc(t('dvr.retry.again'))}</button>` : '') +
    (showEdit ? `<button class="ghost small" data-do="edit" type="button">${esc(t('meta.edit'))}</button>` : '') +
    `<button class="ghost small" data-do="del" type="button">${esc(cancelable ? t('dvr.cancel') : t('dvr.delete'))}</button>`;
}

function markerBadgesHtml(r) {
  if (!r) return '';
  const items = [];
  if (r.replaces_id) items.push(`<span class="mbadge mbadge-retry">${esc(t('dvr.int.replaces'))}</span>`);
  const hasInt = r.interruptions != null || r.stalls != null || r.restarts != null;
  if (hasInt && ['recording', 'remuxing', 'completed', 'failed'].includes(r.status)) {
    const stalls = Number(r.stalls || 0);
    const restarts = Number(r.restarts || 0);
    const n = r.interruptions != null ? Number(r.interruptions) : stalls + restarts;
    const tip = t('dvr.int.detail', { stalls, restarts });
    if (n > 0) {
      const label = n === 1 ? t('dvr.int.one') : t('dvr.int.many', { n });
      items.push(`<span class="mbadge mbadge-warn" title="${esc(tip)}">${esc(label)}</span>`);
    } else if (r.status === 'completed') {
      items.push(`<span class="mbadge mbadge-ok" title="${esc(tip)}">${esc(t('dvr.int.none'))}</span>`);
    }
  }
  const rs = r.retry;
  if (rs) {
    const when = rs.start ? fmtDateTime(rs.start) : '';
    const vars = { when, channel: rs.channel_name || '', n: rs.tries ?? 0, max: rs.max ?? 0 };
    const key = rs.state === 'planned' && r.status === 'failed' ? 'later' : rs.state;
    const cls = rs.state === 'planned' || rs.state === 'searching' ? 'mbadge-retry' : 'mbadge-ok';
    items.push(`<span class="mbadge ${cls}" title="${esc(t('dvr.retry.' + key + 'Tip', vars))}">${esc(t('dvr.retry.' + key, vars))}</span>`);
  }
  if (r.status === 'completed') {
    if (r.preroll && r.preroll.end > r.preroll.start) items.push(`<span class="mbadge mbadge-preroll">${esc(t('dvr.seg.preroll'))}</span>`);
    if (r.intro && r.intro.end > r.intro.start) items.push(`<span class="mbadge mbadge-intro">${esc(t('dvr.seg.intro'))}</span>`);
    if (Array.isArray(r.ads) && r.ads.length) items.push(`<span class="mbadge mbadge-ad">${esc(t('dvr.seg.ad'))} (${r.ads.length})</span>`);
    if (r.credits && r.credits.end > r.credits.start) items.push(`<span class="mbadge mbadge-credits">${esc(t('dvr.seg.credits'))}</span>`);
  }
  return items.length ? `<div class="mbadges">${items.join('')}</div>` : '';
}

function posterHtml(posterKey, title, fallbackSub = '') {
  if (posterKey) {
    return `<img class="poster-img" loading="lazy" src="/api/dvr/artwork/${encodeURIComponent(posterKey)}" alt="${esc(title)}" onerror="this.remove()">`;
  }
  const initials = (title || '?').split(/\s+/).slice(0, 2).map((w) => w[0] || '').join('').toUpperCase();
  return `<div class="poster-fallback"><span>${esc(initials)}</span>${fallbackSub ? `<small>${esc(fallbackSub)}</small>` : ''}</div>`;
}

function renderDvrViews() {
  const movies = recordings.filter((r) => r.media_type === 'movie');
  const unclassified = recordings.filter((r) => !r.media_type || r.media_type === 'unclassified');
  const planned = recordings.filter((r) => ['scheduled', 'warming', 'recording', 'remuxing'].includes(r.status));
  if ($('#dvrCntShows')) $('#dvrCntShows').textContent = String(dvrShows.length);
  if ($('#dvrCntMovies')) $('#dvrCntMovies').textContent = String(movies.length);
  if ($('#dvrCntUnclassified')) $('#dvrCntUnclassified').textContent = String(unclassified.length);
  if ($('#dvrCntPlan')) $('#dvrCntPlan').textContent = String(planned.length);

  renderShowsView();
  renderMoviesView(movies);
  renderUnclassifiedView(unclassified);
  renderPlanView(planned);
}

function renderShowsView() {
  const grid = $('#dvrShowsGrid');
  const detail = $('#dvrShowDetail');
  const activeShow = selectedShowKey ? dvrShows.find((s) => s.key === selectedShowKey) : null;
  if (!activeShow) {
    if (dvrLoaded) { selectedShowKey = null; saveDvrNav(); }
    grid.hidden = false;
    detail.hidden = true;
    if (!dvrShows.length) {
      grid.innerHTML = `<div class="hcard"><p class="hnote">${esc(t('dvr.shows.empty'))}</p></div>`;
      return;
    }
    grid.innerHTML = `<div class="poster-grid">${dvrShows.map((s) => {
      const sub = [s.year, t('dvr.series.have', { n: s.completed }), s.scheduled ? t('dvr.series.planned', { n: s.scheduled }) : ''].filter(Boolean).join(' · ');
      return `<button type="button" class="poster-card" data-show-key="${esc(s.key)}">
        <div class="poster-media">${posterHtml(s.poster_key, s.title)}</div>
        <div class="poster-meta"><b>${esc(s.title)}</b><small>${esc(sub)}</small></div>
      </button>`;
    }).join('')}</div>`;
    return;
  }

  grid.hidden = true;
  detail.hidden = false;
  const eps = recordings.filter((r) => r.media_type === 'show' && (r.series_title || r.title || '').trim().toLowerCase().replace(/\s+/g, ' ') === activeShow.key)
    .sort((a, b) => (a.season ?? 9999) - (b.season ?? 9999) || (a.episode ?? 1e9) - (b.episode ?? 1e9) || a.start - b.start);
  const seasons = [...new Set(eps.map((r) => r.season ?? -1))];
  let cur = seriesSeason.get(activeShow.key);
  if (cur === undefined) {
    try {
      const raw = localStorage.getItem('dvr.season.' + activeShow.key);
      if (raw !== null && raw !== '') cur = Number(raw);
    } catch (_) { /* egal */ }
  }
  if (!seasons.includes(cur)) cur = seasons.length ? Math.max(...seasons) : null;
  const rule = activeShow.rule;
  const stats = [activeShow.year, t('dvr.series.have', { n: activeShow.completed }), activeShow.scheduled ? t('dvr.series.planned', { n: activeShow.scheduled }) : '',
    activeShow.recording ? t('dvr.status.recording') : '', rule?.paused ? t('dvr.series.paused') : ''].filter(Boolean).join(' · ');
  const seasonBtns = seasons.length
    ? `<div class="subtabs stabs">${seasons.map((s) => `<button type="button" class="subtab${s === cur ? ' on' : ''}" data-season="${s}">${esc(s === -1 ? t('dvr.series.noSeason') : t('dvr.series.season', { n: s }))}</button>`).join('')}</div>`
    : '';
  const rows = eps.filter((r) => (r.season ?? -1) === cur).map((r) =>
    `<div class="dvrrow eprow" data-id="${esc(r.id)}"><div class="dvrname">${epLabel(r) ? `<span class="eplabel">${esc(epLabel(r))}</span> ` : ''}<b>${esc(r.sub_title || r.title)}</b>` +
    `<small>${fmtDateTime(r.start)} · ${esc(t('dvr.status.' + r.status))}${r.ep_source === 'tvmaze' ? ' · TVmaze' : ''}${r.repeat ? ' · ' + esc(t('dvr.series.repeat')) : ''}</small>` +
    markerBadgesHtml(r) +
    (r.desc ? `<details><summary>${esc(t('dvr.series.desc'))}</summary><p class="epgdesc">${esc(r.desc)}</p></details>` : '') +
    `</div><div class="dvrbtns">${recButtons(r)}</div></div>`).join('');

  detail.innerHTML = `<section class="hcard show-detail" data-show-key="${esc(activeShow.key)}" data-rule="${esc(rule?.id || '')}">
    <div class="detail-top">
      <button type="button" class="ghost small" data-show-back="1"><svg class="svgic" viewBox="0 0 24 24" aria-hidden="true"><path d="M15 6l-6 6 6 6"/></svg>${esc(t('dvr.nav.shows'))}</button>
      <div class="dvrbtns">
        ${activeShow.completed > 0 ? `<button type="button" class="ghost small" data-show-markers="1">${esc(t('dvr.detectShowMarkers'))}</button>` : ''}
        <button type="button" class="ghost small" data-show-edit="1">${esc(t('meta.edit'))}</button>
        ${rule ? `<button class="ghost small" data-sdo="pause" type="button">${esc(rule.paused ? t('dvr.series.resume') : t('dvr.series.pause'))}</button>
        <button class="ghost small" data-sdo="del" type="button">${esc(t('dvr.series.remove'))}</button>` : ''}
      </div>
    </div>
    <div class="detail-hero">
      <div class="detail-poster">${posterHtml(activeShow.poster_key, activeShow.title)}</div>
      <div class="detail-info">
        <h3>${esc(activeShow.title)}</h3>
        <p class="detail-sub">${esc(stats)}</p>
        ${activeShow.genres?.length ? `<p class="detail-genres">${esc(activeShow.genres.join(' · '))}</p>` : ''}
        ${activeShow.overview ? `<p class="epgdesc">${esc(activeShow.overview)}</p>` : ''}
      </div>
    </div>
    ${seasonBtns}
    <div class="seps">${rows || `<p class="hnote">${esc(t('dvr.series.none'))}</p>`}</div>
  </section>`;
}

function renderMoviesView(movies) {
  const grid = $('#dvrMoviesGrid');
  const detail = $('#dvrMovieDetail');
  const activeMovie = selectedMovieId ? movies.find((m) => m.id === selectedMovieId) : null;
  if (!activeMovie) {
    if (dvrLoaded) { selectedMovieId = null; saveDvrNav(); }
    grid.hidden = false;
    detail.hidden = true;
    if (!movies.length) {
      grid.innerHTML = `<div class="hcard"><p class="hnote">${esc(t('dvr.movies.empty'))}</p></div>`;
      return;
    }
    grid.innerHTML = `<div class="poster-grid">${movies.map((m) => {
      const n = Number(m.interruptions ?? ((m.stalls || 0) + (m.restarts || 0)));
      const intText = n > 0 ? (n === 1 ? t('dvr.int.one') : t('dvr.int.many', { n })) : '';
      const sub = [m.year, t('dvr.status.' + m.status), intText].filter(Boolean).join(' · ');
      return `<button type="button" class="poster-card" data-movie-id="${esc(m.id)}">
        <div class="poster-media">${posterHtml(m.poster_key, m.title)}</div>
        <div class="poster-meta"><b>${esc(m.title)}</b><small>${esc(sub)}</small></div>
      </button>`;
    }).join('')}</div>`;
    return;
  }

  grid.hidden = true;
  detail.hidden = false;
  const chan = byId.get(activeMovie.channel_id);
  const sub = [activeMovie.year, chan ? chan.name : activeMovie.channel_name, fmtDateTime(activeMovie.start), t('dvr.status.' + activeMovie.status)].filter(Boolean).join(' · ');
  detail.innerHTML = `<section class="hcard show-detail" data-id="${esc(activeMovie.id)}">
    <div class="detail-top">
      <button type="button" class="ghost small" data-movie-back="1"><svg class="svgic" viewBox="0 0 24 24" aria-hidden="true"><path d="M15 6l-6 6 6 6"/></svg>${esc(t('dvr.nav.movies'))}</button>
      <div class="dvrbtns">${recButtons(activeMovie)}</div>
    </div>
    <div class="detail-hero">
      <div class="detail-poster">${posterHtml(activeMovie.poster_key, activeMovie.title)}</div>
      <div class="detail-info">
        <h3>${esc(activeMovie.title)}</h3>
        <p class="detail-sub">${esc(sub)}</p>
        ${markerBadgesHtml(activeMovie)}
        ${activeMovie.desc ? `<p class="epgdesc">${esc(activeMovie.desc)}</p>` : ''}
      </div>
    </div>
  </section>`;
}

function renderUnclassifiedView(list) {
  const box = $('#dvrUnclassifiedList');
  const groups = DVR_GROUPS.map(({ key, statuses }) => {
    const rows = list.filter((r) => statuses.includes(r.status));
    if (!rows.length) return '';
    const items = rows.map((r) => {
      const chan = byId.get(r.channel_id);
      return `<div class="dvrrow" data-id="${esc(r.id)}"><div class="dvrname"><b>${esc(r.title)}</b>` +
        `<small>${esc(chan ? chan.name : r.channel_name || r.channel_id)} · ${fmtDateTime(r.start_ts)} - ${fmtDateTime(r.stop_ts)} · ${esc(t('dvr.status.' + r.status))}</small>${markerBadgesHtml(r)}</div>` +
        `<div class="dvrbtns">${recButtons(r)}</div></div>`;
    }).join('');
    return `<h4>${esc(t('dvr.group.' + key))}</h4>${items}`;
  }).join('');
  box.innerHTML = groups || `<p class="hnote">${esc(t('dvr.list.empty'))}</p>`;
}

function renderPlanView(planned) {
  const sCard = $('#dvrPlanSeriesCard');
  const sBox = $('#dvrPlanSeriesList');
  if (sCard && sBox) {
    sCard.hidden = !seriesRules.length;
    sBox.innerHTML = seriesRules.map((rule) => {
      const chan = byId.get(rule.channel_id);
      const stats = [
        t('dvr.series.have', { n: rule.completed }),
        rule.scheduled ? t('dvr.series.planned', { n: rule.scheduled }) : '',
        rule.recording ? t('dvr.status.recording') : '',
        rule.paused ? t('dvr.series.paused') : '',
      ].filter(Boolean).join(' · ');
      return `<div class="dvrrow" data-rule="${esc(rule.id)}"><div class="dvrname"><b>${esc(rule.title)}</b>` +
        `<small>${esc(chan ? chan.name : rule.channel_name)} · ${esc(stats)}</small></div><div class="dvrbtns">` +
        `<button class="ghost small" data-sdo="pause" type="button">${esc(rule.paused ? t('dvr.series.resume') : t('dvr.series.pause'))}</button>` +
        `<button class="ghost small" data-sdo="del" type="button">${esc(t('dvr.series.remove'))}</button>` +
        `</div></div>`;
    }).join('');
  }
  const box = $('#dvrPlanList');
  if (!box) return;
  if (!planned.length) {
    box.innerHTML = `<p class="hnote">${esc(t('dvr.plan.empty'))}</p>`;
    return;
  }
  box.innerHTML = planned.map((r) => {
    const chan = byId.get(r.channel_id);
    return `<div class="dvrrow" data-id="${esc(r.id)}"><div class="dvrname"><b>${esc(r.title)}</b>` +
      `<small>${esc(chan ? chan.name : r.channel_name || r.channel_id)} · ${fmtDateTime(r.start_ts)} - ${fmtDateTime(r.stop_ts)} · ${esc(t('dvr.status.' + r.status))}</small>${markerBadgesHtml(r)}</div>` +
      `<div class="dvrbtns">${recButtons(r)}</div></div>`;
  }).join('');
}

async function handleRecAction(doAct, recId) {
  const rec = recordings.find((r) => r.id === recId);
  if (doAct === 'play') return openRecording(recId);
  if (doAct === 'edit' && rec) return openMetaEditor({ mode: 'recording', rec });
  if (doAct === 'reanalyze') {
    await api(`/api/dvr/recordings/${recId}/detect-ads`, {});
    say(t('dvr.reanalyzeStarted'));
  } else if (doAct === 'keep') {
    await api(`/api/dvr/recordings/${recId}/keep`, {});
    say(t('dvr.retry.kept'));
  } else if (doAct === 'retryon') {
    await api(`/api/dvr/recordings/${recId}/retry`, {});
  } else if (doAct === 'del') {
    await api(`/api/dvr/recordings/${recId}`, undefined, 'DELETE');
    refreshDvrStorage();
  }
  await loadRecordings();
}

$('#dvrViewShows').addEventListener('click', async (e) => {
  const card = e.target.closest('[data-show-key]');
  if (card && !e.target.closest('#dvrShowDetail')) {
    selectedShowKey = card.dataset.showKey;
    saveDvrNav();
    renderShowsView();
    return;
  }
  if (e.target.closest('[data-show-back]')) { selectedShowKey = null; saveDvrNav(); renderShowsView(); return; }
  if (e.target.closest('[data-show-edit]')) {
    const s = dvrShows.find((x) => x.key === selectedShowKey);
    if (s) openMetaEditor({ mode: 'show', show: s });
    return;
  }
  const showMarkersBtn = e.target.closest('[data-show-markers]');
  if (showMarkersBtn && selectedShowKey) {
    showMarkersBtn.disabled = true;
    try {
      const res = await api(`/api/dvr/shows/${encodeURIComponent(selectedShowKey)}/detect-markers`, {});
      say(t('dvr.detectShowMarkersDone', { n: res.updated ?? 0 }));
      await loadRecordings();
    } catch (err) {
      say(err.message, true);
      showMarkersBtn.disabled = false;
    }
    return;
  }
  const tab = e.target.closest('[data-season]');
  if (tab) {
    const sNum = Number(tab.dataset.season);
    seriesSeason.set(selectedShowKey, sNum);
    remember('dvr.season.' + selectedShowKey, String(sNum));
    renderShowsView();
    return;
  }
  const sdo = e.target.closest('[data-sdo]')?.dataset.sdo;
  const rdo = e.target.closest('[data-do]');
  const ruleId = e.target.closest('[data-rule]')?.dataset.rule;
  try {
    if (sdo === 'pause' && ruleId) {
      const rule = seriesRules.find((r) => r.id === ruleId);
      await api(`/api/dvr/series/${ruleId}`, { paused: !rule.paused });
      await loadRecordings();
    } else if (sdo === 'del' && ruleId) {
      const rule = seriesRules.find((r) => r.id === ruleId);
      if (!(await askConfirm({ title: t('dvr.series.remove'), message: t('dvr.series.confirmRemove', { title: rule.title }),
                               ok: t('dvr.series.remove') }))) return;
      await api(`/api/dvr/series/${ruleId}`, undefined, 'DELETE');
      selectedShowKey = null;
      saveDvrNav();
      await loadRecordings();
    } else if (rdo) {
      await handleRecAction(rdo.dataset.do, rdo.closest('[data-id]').dataset.id);
    }
  } catch (err) { say(err.message, true); }
});

$('#dvrViewMovies').addEventListener('click', async (e) => {
  const card = e.target.closest('[data-movie-id]');
  if (card && !e.target.closest('#dvrMovieDetail')) {
    selectedMovieId = card.dataset.movieId;
    saveDvrNav();
    renderMoviesView(recordings.filter((r) => r.media_type === 'movie'));
    return;
  }
  if (e.target.closest('[data-movie-back]')) {
    selectedMovieId = null;
    saveDvrNav();
    renderMoviesView(recordings.filter((r) => r.media_type === 'movie'));
    return;
  }
  const rdo = e.target.closest('[data-do]');
  if (!rdo) return;
  try { await handleRecAction(rdo.dataset.do, rdo.closest('[data-id]').dataset.id); } catch (err) { say(err.message, true); }
});

for (const sel of ['#dvrViewUnclassified', '#dvrViewPlan']) {
  $(sel)?.addEventListener('click', async (e) => {
    const sdo = e.target.closest('[data-sdo]')?.dataset.sdo;
    const ruleId = e.target.closest('[data-rule]')?.dataset.rule;
    if (sdo && ruleId) {
      try {
        const rule = seriesRules.find((r) => r.id === ruleId);
        if (sdo === 'pause' && rule) {
          await api(`/api/dvr/series/${ruleId}`, { paused: !rule.paused });
        } else if (sdo === 'del' && rule) {
          if (!(await askConfirm({ title: t('dvr.series.remove'), message: t('dvr.series.confirmRemove', { title: rule.title }),
                                   ok: t('dvr.series.remove') }))) return;
          await api(`/api/dvr/series/${ruleId}`, undefined, 'DELETE');
        }
        await loadRecordings();
      } catch (err) { say(err.message, true); }
      return;
    }
    const rdo = e.target.closest('[data-do]');
    if (!rdo) return;
    try { await handleRecAction(rdo.dataset.do, rdo.closest('[data-id]').dataset.id); } catch (err) { say(err.message, true); }
  });
}

/* ---------- Metadaten-Editor ---------- */
let metaCtx = null;
function syncMetaShowVisibility() {
  const isShowMode = metaCtx?.mode === 'show' || $('#metaType').value === 'show';
  $('#metaShowFields').hidden = metaCtx?.mode === 'show' || !isShowMode;
  $('#metaSubTitleRow').hidden = metaCtx?.mode === 'show' || !isShowMode;
}
function openMetaEditor(ctx) {
  metaCtx = ctx;
  const dlg = $('#metaDlg');
  $('#metaSearchResults').hidden = true;
  $('#metaSearchResults').innerHTML = '';
  if (ctx.mode === 'show') {
    const s = ctx.show;
    $('#metaDlgTitle').textContent = t('meta.titleShow');
    $('#metaTypeRow').hidden = false;
    $('#metaType').value = 'show';
    $('#metaType').disabled = true;
    $('#metaTitle').value = s.title || '';
    $('#metaYear').value = s.year || '';
    $('#metaPosterUrl').value = s.poster_url || '';
    $('#metaOverview').value = s.overview || '';
    $('#metaSearchQ').value = s.title || '';
  } else {
    const r = ctx.rec;
    $('#metaDlgTitle').textContent = t('meta.title');
    $('#metaTypeRow').hidden = false;
    $('#metaType').disabled = false;
    $('#metaType').value = r.media_type || 'unclassified';
    $('#metaTitle').value = r.title || '';
    $('#metaSeriesTitle').value = r.series_title || r.title || '';
    $('#metaSeason').value = r.season ?? '';
    $('#metaEpisode').value = r.episode ?? '';
    $('#metaSubTitle').value = r.sub_title || '';
    $('#metaYear').value = r.year || '';
    $('#metaPosterUrl').value = r.poster_url || '';
    $('#metaOverview').value = r.desc || '';
    $('#metaSearchQ').value = r.series_title || r.title || '';
  }
  syncMetaShowVisibility();
  dlg.showModal();
}
$('#metaType').addEventListener('change', syncMetaShowVisibility);
$('#metaDlgClose').onclick = () => $('#metaDlg').close();
$('#metaCancel').onclick = () => $('#metaDlg').close();
$('#metaSearchBtn').onclick = async () => {
  const q = $('#metaSearchQ').value.trim();
  if (!q) return;
  const type = metaCtx?.mode === 'show' ? 'show' : ($('#metaType').value === 'movie' ? 'movie' : $('#metaType').value === 'show' ? 'show' : 'multi');
  const prov = $('#metaSearchProv').value;
  const box = $('#metaSearchResults');
  box.hidden = false;
  box.innerHTML = `<p class="hnote">${esc(t('meta.searching'))}</p>`;
  try {
    const hits = await api(`/api/dvr/metadata/search?q=${encodeURIComponent(q)}&type=${encodeURIComponent(type)}&provider=${encodeURIComponent(prov)}`);
    if (!hits.length) {
      box.innerHTML = `<p class="hnote">${esc(t('meta.noResults'))}</p>`;
      return;
    }
    box._hits = hits;
    box.innerHTML = hits.map((h, i) => `<button type="button" class="meta-hit" data-hit="${i}">
      ${h.poster_url ? `<img src="${esc(h.poster_url)}" alt="">` : '<div class="meta-hit-ph"></div>'}
      <div><b>${esc(h.title)}</b><small>${esc([h.provider.toUpperCase(), h.media_type, h.year].filter(Boolean).join(' · '))}</small><p>${esc((h.overview || '').slice(0, 140))}</p></div>
    </button>`).join('');
  } catch (err) { box.innerHTML = `<p class="hnote">${esc(err.message)}</p>`; }
};
$('#metaSearchResults').addEventListener('click', (e) => {
  const btn = e.target.closest('[data-hit]');
  if (!btn) return;
  const hit = $('#metaSearchResults')._hits?.[Number(btn.dataset.hit)];
  if (!hit) return;
  if (metaCtx?.mode === 'show') {
    $('#metaTitle').value = hit.title || $('#metaTitle').value;
  } else {
    $('#metaType').value = hit.media_type === 'movie' ? 'movie' : 'show';
    if (hit.media_type === 'show') $('#metaSeriesTitle').value = hit.title || $('#metaSeriesTitle').value;
    else $('#metaTitle').value = hit.title || $('#metaTitle').value;
    syncMetaShowVisibility();
  }
  if (hit.year) $('#metaYear').value = hit.year;
  if (hit.poster_url) $('#metaPosterUrl').value = hit.poster_url;
  if (hit.overview) $('#metaOverview').value = hit.overview;
  $('#metaSearchResults').hidden = true;
});
$('#metaDlgForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  try {
    if (metaCtx?.mode === 'show') {
      await api('/api/dvr/shows/meta', {
        key: metaCtx.show.key,
        title: $('#metaTitle').value.trim(),
        year: $('#metaYear').value.trim(),
        poster_url: $('#metaPosterUrl').value.trim(),
        overview: $('#metaOverview').value.trim(),
      });
    } else if (metaCtx?.mode === 'recording') {
      const mtype = $('#metaType').value;
      const body = {
        media_type: mtype,
        title: $('#metaTitle').value.trim(),
        year: $('#metaYear').value.trim(),
        poster_url: $('#metaPosterUrl').value.trim(),
        desc: $('#metaOverview').value.trim(),
      };
      if (mtype === 'show') {
        body.series_title = $('#metaSeriesTitle').value.trim() || body.title;
        body.season = $('#metaSeason').value === '' ? null : Number($('#metaSeason').value);
        body.episode = $('#metaEpisode').value === '' ? null : Number($('#metaEpisode').value);
        body.sub_title = $('#metaSubTitle').value.trim();
      }
      await api(`/api/dvr/recordings/${metaCtx.rec.id}`, body, 'PATCH');
    }
    $('#metaDlg').close();
    await loadRecordings();
  } catch (err) { say(err.message, true); }
});

function fmtDateTime(s) { return new Date(s * 1000).toLocaleString(locale(), { dateStyle: 'short', timeStyle: 'short' }); }
let recHls = null;
let recAds = [];
let recMarkers = [];
let activeMarker = null;
let recNextEp = null;
let recAutoSkipped = new Set();
let recNextTimer = null;
let recNextCountdown = 0;
let recIdleTimer = null;
let recDragging = false;
let currentRecId = null;
function buildRecMarkers(r) {
  const out = [];
  if (r.preroll && r.preroll.end > r.preroll.start) {
    out.push({ kind: 'preroll', start: r.preroll.start, end: r.preroll.end, key: `preroll:${r.preroll.start}:${r.preroll.end}` });
  }
  if (r.intro && r.intro.end > r.intro.start) {
    out.push({ kind: 'intro', start: r.intro.start, end: r.intro.end, key: `intro:${r.intro.start}:${r.intro.end}` });
  }
  for (const a of (Array.isArray(r.ads) ? r.ads : [])) {
    if (a && a.end > a.start) {
      out.push({ kind: 'ad', start: a.start, end: a.end, key: `ad:${a.start}:${a.end}` });
    }
  }
  if (r.credits && r.credits.end > r.credits.start) {
    out.push({ kind: 'credits', start: r.credits.start, end: r.credits.end, key: `credits:${r.credits.start}:${r.credits.end}` });
  }
  return out;
}
function cancelRecNextCountdown() {
  if (recNextTimer) { clearInterval(recNextTimer); recNextTimer = null; }
  recNextCountdown = 0;
  if ($('#recSkipCancel')) $('#recSkipCancel').hidden = true;
}
function startRecNextEpisode() {
  cancelRecNextCountdown();
  const next = recNextEp;
  if (!next || !$('#recDlg').open) return;
  const idx = recordings.findIndex((x) => x.id === next.id);
  if (idx >= 0) recordings[idx] = next;
  else recordings.push(next);
  openRecording(next.id);
}
function findActiveMarker(tSec) {
  // Priority on overlap: ad > preroll > intro > credits
  for (const kind of ['ad', 'preroll', 'intro', 'credits']) {
    const m = recMarkers.find((x) => x.kind === kind && tSec >= x.start && tSec < x.end - 1);
    if (m) return m;
  }
  return null;
}
function markerLabel(m) {
  if (m.kind === 'preroll') return `${t('dvr.skipPreroll')} ▶▶`;
  if (m.kind === 'intro') return `${t('dvr.skipIntro')} ▶▶`;
  if (m.kind === 'credits') {
    if (recNextEp) {
      const ep = epLabel(recNextEp);
      const base = recNextCountdown > 0 ? t('dvr.nextEpIn', { s: recNextCountdown }) : t('dvr.nextEp');
      return `${ep ? `${base} (${ep})` : base} ▶▶`;
    }
    return `${t('dvr.skipCredits')} ▶▶`;
  }
  return `${t('dvr.skipAd')} ▶▶`;
}
function shouldAutoSkip(kind) {
  if (!dvrSettings) return false;
  if (kind === 'ad') return !!dvrSettings.auto_skip_ads;
  if (kind === 'preroll') return !!dvrSettings.auto_skip_preroll;
  if (kind === 'intro') return !!dvrSettings.auto_skip_intro;
  if (kind === 'credits') return !!dvrSettings.auto_skip_credits;
  return false;
}
function executeSkipMarker(m) {
  if (!m) return;
  recAutoSkipped.add(m.key);
  cancelRecNextCountdown();
  if (m.kind === 'credits' && recNextEp) {
    startRecNextEpisode();
    return;
  }
  const v = $('#recVideo');
  const dur = v.duration;
  v.currentTime = Number.isFinite(dur) ? Math.min(dur, m.end) : m.end;
  activeMarker = null;
  $('#recSkipAd').hidden = true;
  if ($('#recSkipBar')) $('#recSkipBar').hidden = true;
}
function fmtRecTime(sec) {
  if (!Number.isFinite(sec) || sec < 0) return '0:00';
  const s = Math.floor(sec), h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  return h ? `${h}:${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}` : `${m}:${String(r).padStart(2, '0')}`;
}
function recTouchControls() {
  const wrap = $('#recWrap'), v = $('#recVideo');
  wrap.classList.remove('idle');
  clearTimeout(recIdleTimer);
  if (!v.paused && !recDragging) recIdleTimer = setTimeout(() => wrap.classList.add('idle'), 2500);
}
function renderRecTimeline() {
  const adsEl = $('#recTimeAds'), dur = $('#recVideo').duration;
  if (!recMarkers.length || !Number.isFinite(dur) || dur <= 0) {
    adsEl.innerHTML = '';
    return;
  }
  adsEl.innerHTML = recMarkers.map((m) => {
    const left = Math.max(0, Math.min(100, (m.start / dur) * 100));
    const width = Math.max(0.4, Math.min(100 - left, ((m.end - m.start) / dur) * 100));
    return `<span class="rectime-${m.kind}" style="left:${left.toFixed(2)}%;width:${width.toFixed(2)}%"></span>`;
  }).join('');
}
function updateRecVolUI() {
  const v = $('#recVideo');
  const muted = v.muted || v.volume === 0;
  $('#recMute').classList.toggle('muted', muted);
  $('#recVol').value = muted ? '0' : String(v.volume);
}
function updateRecBuf() {
  const v = $('#recVideo'), dur = v.duration;
  if (!Number.isFinite(dur) || dur <= 0 || !v.buffered.length) return;
  const end = v.buffered.end(v.buffered.length - 1);
  $('#recTimeBuf').style.width = `${Math.min(100, Math.max(0, (end / dur) * 100)).toFixed(2)}%`;
}
function updateSkipAd() {
  const v = $('#recVideo');
  const tSec = v.currentTime || 0, dur = v.duration;
  if (Number.isFinite(dur) && dur > 0) {
    const pct = Math.min(100, Math.max(0, (tSec / dur) * 100));
    $('#recTimeFill').style.width = `${pct.toFixed(2)}%`;
    $('#recTimeThumb').style.left = `${pct.toFixed(2)}%`;
    $('#recTimeline').setAttribute('aria-valuenow', String(Math.round(pct)));
    $('#recTime').textContent = `${fmtRecTime(tSec)} / ${fmtRecTime(dur)}`;
  } else {
    $('#recTime').textContent = `${fmtRecTime(tSec)} / 0:00`;
  }
  const m = findActiveMarker(tSec);
  if (!m) {
    if (activeMarker) cancelRecNextCountdown();
    activeMarker = null;
    $('#recSkipAd').hidden = true;
    if ($('#recSkipBar')) $('#recSkipBar').hidden = true;
    return;
  }
  if (!recDragging && !v.paused && shouldAutoSkip(m.kind) && !recAutoSkipped.has(m.key)) {
    if (m.kind === 'credits' && recNextEp) {
      if (!recNextTimer) {
        recNextCountdown = 5;
        if ($('#recSkipCancel')) $('#recSkipCancel').hidden = false;
        recNextTimer = setInterval(() => {
          recNextCountdown -= 1;
          if (recNextCountdown <= 0) {
            recAutoSkipped.add(m.key);
            startRecNextEpisode();
          } else if (activeMarker) {
            $('#recSkipAd').textContent = markerLabel(activeMarker);
          }
        }, 1000);
      }
    } else {
      executeSkipMarker(m);
      return;
    }
  }
  activeMarker = m;
  const btn = $('#recSkipAd');
  btn.dataset.kind = m.kind;
  btn.textContent = markerLabel(m);
  btn.hidden = false;
  if ($('#recSkipBar')) $('#recSkipBar').hidden = false;
}
function toggleRecPlay() {
  const v = $('#recVideo');
  if (v.paused) v.play().catch(() => {}); else v.pause();
}
function toggleRecFs() {
  const wrap = $('#recWrap');
  if (document.fullscreenElement === wrap) document.exitFullscreen().catch(() => {});
  else wrap.requestFullscreen?.().catch(() => {});
}
function seekRecFromClientX(clientX) {
  const v = $('#recVideo'), dur = v.duration;
  if (!Number.isFinite(dur) || dur <= 0) return;
  const r = $('#recTimeline').getBoundingClientRect();
  const frac = Math.max(0, Math.min(1, (clientX - r.left) / r.width));
  v.currentTime = frac * dur;
}
$('#recVideo').addEventListener('loadedmetadata', () => { renderRecTimeline(); updateSkipAd(); updateRecVolUI(); });
$('#recVideo').addEventListener('durationchange', () => { renderRecTimeline(); updateSkipAd(); });
$('#recVideo').addEventListener('timeupdate', updateSkipAd);
$('#recVideo').addEventListener('seeked', updateSkipAd);
$('#recVideo').addEventListener('progress', updateRecBuf);
$('#recVideo').addEventListener('volumechange', updateRecVolUI);
$('#recVideo').addEventListener('play', () => { $('#recPlay').classList.add('playing'); recTouchControls(); });
$('#recVideo').addEventListener('pause', () => { $('#recPlay').classList.remove('playing'); recTouchControls(); });
$('#recVideo').addEventListener('click', toggleRecPlay);
$('#recVideo').addEventListener('dblclick', toggleRecFs);
$('#recVideo').addEventListener('ended', async () => {
  const cur = currentRecId;
  if (!cur || !$('#recDlg').open) return;
  try {
    const data = await api(`/api/dvr/recordings/${encodeURIComponent(cur)}/next`);
    if (!data?.next || currentRecId !== cur || !$('#recDlg').open) return;
    const idx = recordings.findIndex((x) => x.id === data.next.id);
    if (idx >= 0) recordings[idx] = data.next;
    else recordings.push(data.next);
    openRecording(data.next.id);
  } catch {
    // ignore if next lookup fails
  }
});
$('#recWrap').addEventListener('mousemove', recTouchControls);
$('#recWrap').addEventListener('pointerdown', recTouchControls);
$('#recPlay').onclick = toggleRecPlay;
$('#recFs').onclick = toggleRecFs;
$('#recMute').onclick = () => {
  const v = $('#recVideo');
  v.muted = !v.muted;
  if (!v.muted && v.volume === 0) v.volume = 0.5;
};
$('#recVol').addEventListener('input', (e) => {
  const v = $('#recVideo');
  v.volume = Number(e.target.value);
  v.muted = v.volume === 0;
});
$('#recTimeline').addEventListener('pointerdown', (e) => {
  recDragging = true;
  $('#recTimeline').classList.add('dragging');
  $('#recTimeline').setPointerCapture(e.pointerId);
  seekRecFromClientX(e.clientX);
  recTouchControls();
});
$('#recTimeline').addEventListener('pointermove', (e) => {
  const dur = $('#recVideo').duration, r = $('#recTimeline').getBoundingClientRect();
  const frac = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width));
  if (Number.isFinite(dur) && dur > 0) {
    const tip = $('#recTimeTip');
    const sec = frac * dur;
    const hit = findActiveMarker(sec);
    tip.hidden = false;
    tip.style.left = `${(frac * 100).toFixed(2)}%`;
    tip.textContent = hit ? `${fmtRecTime(sec)} · ${t(`dvr.seg.${hit.kind}`)}` : fmtRecTime(sec);
  }
  if (recDragging) seekRecFromClientX(e.clientX);
});
$('#recTimeline').addEventListener('pointerup', (e) => {
  if (!recDragging) return;
  recDragging = false;
  $('#recTimeline').classList.remove('dragging');
  $('#recTimeline').releasePointerCapture(e.pointerId);
  recTouchControls();
});
$('#recTimeline').addEventListener('pointerleave', () => { $('#recTimeTip').hidden = true; });
$('#recSkipAd').onclick = () => {
  if (!activeMarker) return;
  executeSkipMarker(activeMarker);
};
if ($('#recSkipCancel')) {
  $('#recSkipCancel').onclick = () => {
    if (activeMarker) recAutoSkipped.add(activeMarker.key);
    cancelRecNextCountdown();
    if (activeMarker) $('#recSkipAd').textContent = markerLabel(activeMarker);
  };
}
function openRecording(id) {
  const r = recordings.find((x) => x.id === id);
  if (!r) return;
  if (r.status === 'recording' || r.status === 'remuxing') return openLiveRecording(r);
  stopRecHls();
  cancelRecNextCountdown();
  currentRecId = r.id;
  recAds = Array.isArray(r.ads) ? r.ads : [];
  recMarkers = buildRecMarkers(r);
  recAutoSkipped = new Set();
  recNextEp = null;
  activeMarker = null;
  $('#recSkipAd').hidden = true;
  if ($('#recSkipBar')) $('#recSkipBar').hidden = true;
  $('#recTimeFill').style.width = '0%';
  $('#recTimeThumb').style.left = '0%';
  $('#recTimeBuf').style.width = '0%';
  renderRecTimeline();
  updateRecVolUI();
  const url = `/recordings/${encodeURIComponent(id)}.mp4`;
  $('#recDlgTitle').textContent = r.series_id ? [r.title, epLabel(r), r.sub_title].filter(Boolean).join(' · ') : r.title;
  $('#recVideo').src = url;
  $('#recDownload').href = url;
  $('#recDlg').showModal();
  recTouchControls();
  $('#recVideo').play().catch(() => {});
  // Preload next episode for series credits skip
  if (r.series_id || r.media_type === 'show') {
    const curId = r.id;
    api(`/api/dvr/recordings/${encodeURIComponent(curId)}/next`).then((data) => {
      if (currentRecId === curId && data?.next) {
        recNextEp = data.next;
        if (activeMarker?.kind === 'credits') $('#recSkipAd').textContent = markerLabel(activeMarker);
      }
    }).catch(() => {});
  }
}
/** A running recording: its HLS event playlist, from the start, seekable up to now (hls.js, or native in Safari). */
function openLiveRecording(r) {
  stopRecHls();
  cancelRecNextCountdown();
  currentRecId = r.id;
  recAds = [];
  recMarkers = [];
  recNextEp = null;
  recAutoSkipped = new Set();
  activeMarker = null;
  $('#recSkipAd').hidden = true;
  if ($('#recSkipBar')) $('#recSkipBar').hidden = true;
  $('#recTimeAds').innerHTML = '';
  const url = `/recordings/${encodeURIComponent(r.id)}/live.m3u8`;
  const v = $('#recVideo');
  $('#recDlgTitle').textContent = (r.series_id ? [r.title, epLabel(r), r.sub_title].filter(Boolean).join(' · ') : r.title) + ' · ' + t('dvr.status.recording');
  $('#recDownload').removeAttribute('href');
  $('#recDlg').showModal();
  recTouchControls();
  if (window.Hls && Hls.isSupported()) {
    recHls = new Hls({ startPosition: 0 });
    recHls.on(Hls.Events.ERROR, (_e, d) => { if (d.fatal) say(t('dvr.liveFailed'), true); });
    recHls.loadSource(url);
    recHls.attachMedia(v);
  } else {
    v.src = url;
  }
  v.play().catch(() => {});
}
function stopRecHls() { if (recHls) { recHls.destroy(); recHls = null; } }
function closeRecording() {
  currentRecId = null;
  stopRecHls();
  cancelRecNextCountdown();
  clearTimeout(recIdleTimer);
  recAds = [];
  recMarkers = [];
  recNextEp = null;
  recAutoSkipped = new Set();
  activeMarker = null;
  $('#recSkipAd').hidden = true;
  if ($('#recSkipBar')) $('#recSkipBar').hidden = true;
  $('#recTimeAds').innerHTML = '';
  if (document.fullscreenElement === $('#recWrap')) document.exitFullscreen().catch(() => {});
  const v = $('#recVideo');
  v.pause(); v.removeAttribute('src'); v.load();
  if ($('#recDlg').open) $('#recDlg').close();
}
$('#recDlgClose').onclick = closeRecording;
$('#recDlg').addEventListener('close', () => { currentRecId = null; cancelRecNextCountdown(); clearTimeout(recIdleTimer); stopRecHls(); const v = $('#recVideo'); v.pause(); v.removeAttribute('src'); v.load(); });
$('#recDlg').addEventListener('click', (e) => { if (e.target === $('#recDlg')) closeRecording(); });
document.addEventListener('keydown', (e) => {
  if (!$('#recDlg').open) return;
  const v = $('#recVideo');
  if (e.key === 'ArrowUp' || e.key === 'ArrowDown') {
    e.preventDefault();
    v.muted = false;
    v.volume = Math.max(0, Math.min(1, +(v.volume + (e.key === 'ArrowUp' ? 0.05 : -0.05)).toFixed(2)));
    recTouchControls();
  } else if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
    e.preventDefault();
    if (Number.isFinite(v.duration)) v.currentTime = Math.max(0, Math.min(v.duration, v.currentTime + (e.key === 'ArrowRight' ? 10 : -10)));
    recTouchControls();
  } else if (e.key === ' ' || e.key === 'k') {
    if (document.activeElement?.tagName === 'BUTTON') return;
    e.preventDefault();
    toggleRecPlay();
  } else if (e.key === 'm' || e.key === 'M') {
    e.preventDefault();
    v.muted = !v.muted;
    recTouchControls();
  } else if (e.key === 'f' || e.key === 'F') {
    e.preventDefault();
    toggleRecFs();
  }
});
$('#dvrForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  try {
    const start = Math.round(new Date($('#dvrStart').value).getTime() / 1000);
    const stop = Math.round(new Date($('#dvrStop').value).getTime() / 1000);
    await api('/api/dvr/recordings', {
      channel_id: $('#dvrChannel').value, title: $('#dvrTitle').value, start, stop,
      pad_start_min: $('#dvrPadStart').value === '' ? null : Number($('#dvrPadStart').value),
      pad_end_min: $('#dvrPadEnd').value === '' ? null : Number($('#dvrPadEnd').value),
    });
    $('#dvrForm').reset();
    say(t('dvr.plan.saved'));
    await loadRecordings();
  } catch (err) { say(err.message, true); }
});
$('#dvrSettingsSave').onclick = async () => {
  try {
    dvrSettings = await api('/api/dvr/settings', {
      dvr_dir: $('#dvrDir').value,
      pad_start_min: $('#dvrSetPadStart').value === '' ? null : Number($('#dvrSetPadStart').value),
      pad_end_min: $('#dvrSetPadEnd').value === '' ? null : Number($('#dvrSetPadEnd').value),
      retry_threshold: !$('#dvrRetryThreshold') || $('#dvrRetryThreshold').value === '' ? null : Number($('#dvrRetryThreshold').value),
      retry_max: !$('#dvrRetryMax') || $('#dvrRetryMax').value === '' ? null : Number($('#dvrRetryMax').value),
      detect_ads: $('#dvrDetectAds').checked,
      detect_markers: $('#dvrDetectMarkers')?.checked ?? true,
      compress_hevc: $('#dvrCompressHevc')?.checked ?? false,
      auto_skip_ads: $('#dvrAutoSkipAds')?.checked ?? false,
      auto_skip_preroll: $('#dvrAutoSkipPreroll')?.checked ?? false,
      auto_skip_intro: $('#dvrAutoSkipIntro')?.checked ?? false,
      auto_skip_credits: $('#dvrAutoSkipCredits')?.checked ?? false,
      tmdb_api_key: $('#dvrTmdbKey')?.value ?? '',
      thetvdb_api_key: $('#dvrThetvdbKey')?.value ?? '',
    });
    renderDvrSettings();
    refreshDvrStorage();
    say(t('dvr.settings.saved'));
  } catch (e) { say(e.message, true); }
};
