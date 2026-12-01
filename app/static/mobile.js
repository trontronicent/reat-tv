'use strict';
/* Handy-Oberfläche (bis 820 px Breite): Menü als ausklappbare Seitenleiste, getrennte Ansichten statt einer langen Seite
   (Liste, Player, Programm, Hilfe, Einstellungen) und eine Mini-Leiste für den laufenden Sender.
   Am Desktop tut dieses Skript nichts außer zuhören: alle Elemente bleiben dort, wo sie im HTML stehen. */
(() => {
  window.mq = window.matchMedia('(max-width: 820px)');
  const mq = window.mq;
  const body = document.body;
  const menuBtn = $('#menuBtn'), backBtn = $('#backBtn'), drawer = $('#drawer'), scrim = $('#scrim');
  const miniBtn = $('#miniPlay'), video = $('#video');
  const view_ = () => (typeof view === 'object' ? view : []);   // die Senderliste aus app.js (die sichtbare Ansicht heißt hier pane)
  const inertTargets = () => [$('main'), $('.top'), $('#mini')];
  let pane = 'list';
  let navOpen = false;
  let localChainActive = false;   // laeuft ein lokaler Wechsel, auch wenn localId das noch nicht bestätigt hat
  let castChainActive = false;    // laeuft ein Cast-Wechsel, auch wenn boxChan das noch nicht bestätigt hat
  let zapSeq = 0;                 // jeder zap()-Aufruf bekommt eine neue Nummer: nur der juengste darf noch wirken
  let castQueue = Promise.resolve();   // reiht castHere()-Aufrufe aus zap() hintereinander, nie zwei gleichzeitig

  /* ---- Elemente zwischen Seite und Menü umziehen ---- */
  const moving = [
    [$('.tabs'), '#drawerNav'],
    [$('.langbox'), '#drawerFoot'],
    [$('.banner'), '#drawerFoot'],
  ].map(([el, target]) => ({ el, target, parent: el.parentNode, next: el.nextSibling }));
  function place() {
    for (const m of moving) {
      if (mq.matches) $(m.target).appendChild(m.el);
      else m.parent.insertBefore(m.el, m.next && m.next.parentNode === m.parent ? m.next : null);
    }
  }

  /* ---- Ansichten ---- */
  const tabView = (tb) => (tb === 'fav' || tb === 'all' ? 'list' : tb);
  const titles = () => ({ all: t('tab.all'), fav: t('tab.favName'), guide: t('tab.guide'), dvr: t('tab.dvr'), help: t('tab.help'), settings: t('tab.settings') });

  function chrome() {
    const inPlayer = pane === 'player';
    body.dataset.view = pane;
    backBtn.hidden = !mq.matches || !inPlayer;
    $('#viewTitle').textContent = inPlayer ? t('m.player') : titles()[tab] || '';
    const hasLocal = typeof localId !== 'undefined' && selected && localId === selected.id;
    const playing = hasLocal && !video.paused;
    $('#mini').classList.toggle('playing', playing);
    miniBtn.classList.toggle('is-playing', playing);
    $('#miniTitle').textContent = selected ? selected.name : '';
    $('#renameBtn').disabled = !selected;
    const at = selected ? view_().findIndex((c) => c.id === selected.id) : -1;
    $('#prevCh').disabled = !selected || at === 0;
    $('#nextCh').disabled = !selected || (at >= 0 && at === view_().length - 1);
    $('#miniPrev').disabled = $('#prevCh').disabled;
    $('#miniNext').disabled = $('#nextCh').disabled;
  }

  function setView(v) {
    pane = v;
    chrome();
    if (mq.matches) window.scrollTo(0, 0);
  }

  /* Der Verlauf macht die Zurück-Taste des Handys brauchbar: erst Menü zu, dann Player zu */
  const pushed = (kind) => history.state && history.state.k === kind;
  function openPlayer() {
    if (!mq.matches || pane === 'player') return;
    history.pushState({ k: 'player' }, '');
    setView('player');
  }
  function leavePlayer() {
    if (pane !== 'player') return;
    if (pushed('player')) history.back(); else setView(tabView(tab));
  }
  window.addEventListener('popstate', () => {
    if ($('#showDlg').open) { $('#showDlg').close(); return; }
    if (navOpen) setNav(false);
    else if (pane === 'player') setView(tabView(tab));
  });

  /* ---- Menü ---- */
  function setNav(open) {
    navOpen = open;
    body.classList.toggle('nav-open', open);
    menuBtn.setAttribute('aria-expanded', String(open));
    for (const el of inertTargets()) el.inert = open;
    drawer.setAttribute('aria-hidden', String(!open));
    if (open) drawer.focus({ preventScroll: true });
    else if (document.activeElement && drawer.contains(document.activeElement)) menuBtn.focus({ preventScroll: true });
  }
  function openNav() {
    if (!mq.matches || navOpen) return;
    history.pushState({ k: 'drawer' }, '');
    setNav(true);
  }
  function closeNav() {
    if (!navOpen) return;
    if (pushed('drawer')) history.back(); else setNav(false);
  }
  menuBtn.addEventListener('click', openNav);
  $('#drawerClose').addEventListener('click', closeNav);
  scrim.addEventListener('click', closeNav);
  backBtn.addEventListener('click', leavePlayer);
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && navOpen) closeNav(); });

  /* Wischen: vom linken Rand auf, im Menü nach links zu */
  let sw = null;
  document.addEventListener('touchstart', (e) => {
    if (!mq.matches || e.touches.length !== 1) { sw = null; return; }
    const x = e.touches[0].clientX, y = e.touches[0].clientY;
    // showDlg now pushes a history entry (see app.js showProgramme()), so an edge swipe while
    // it's open must not also open the drawer on top of it and stack a second entry.
    const edge = !navOpen && !$('#showDlg').open && x < 18 && !e.target.closest('.gscroll');
    sw = (edge || navOpen) ? { x, y, open: edge } : null;
  }, { passive: true });
  document.addEventListener('touchend', (e) => {
    if (!sw) return;
    const t0 = e.changedTouches[0];
    const dx = t0.clientX - sw.x, dy = Math.abs(t0.clientY - sw.y);
    if (sw.open && dx > 70 && dy < 50) openNav();
    else if (!sw.open && dx < -70 && dy < 60) closeNav();
    sw = null;
  }, { passive: true });

  /* Ein Tipp im Menü wählt die Ansicht und schließt es. setTab gehört app.js: hier nur umhängen. */
  const baseSetTab = setTab;
  setTab = (tb) => {
    baseSetTab(tb);
    if (!mq.matches) return;
    if (pane === 'player') history.replaceState(null, '');
    pane = tabView(tb);
    chrome();
    window.scrollTo(0, 0);
    if (navOpen) closeNav();
  };
  const baseSetLang = setLang;
  setLang = (...a) => { baseSetLang(...a); chrome(); };

  /* ---- Auswahl öffnet den Player ---- */
  $('#list').addEventListener('click', (e) => {
    const row = e.target.closest('.row');
    if (!row || !mq.matches) return;
    const act = e.target.closest('[data-act]')?.dataset.act;
    if (!act || act === 'watch') openPlayer();
  });
  $('#guide').addEventListener('click', (e) => {
    const el = e.target.closest('[data-id]');
    if (!el || el.classList.contains('gp') || !mq.matches) return;
    openPlayer();
  });
  $('#playcap').addEventListener('click', () => { if (mq.matches) openPlayer(); });
  $('#miniOpen').addEventListener('click', openPlayer);
  miniBtn.addEventListener('click', () => {
    const hasLocal = typeof localId !== 'undefined' && selected && localId === selected.id;
    if (hasLocal) { if (video.paused) video.play().catch(() => {}); else video.pause(); } else playHere();
  });
  $('#renameBtn').addEventListener('click', () => { if (selected) renameChannel(selected).catch((err) => say(err.message, true)); });

  /* ---- Umschalten: vorheriger / nächster Sender der angezeigten Liste ---- */
  // select() setzt das globale `selected` synchron, bevor es selbst wartet: ein zweiter, schneller
  // Tipp sieht also schon den neuen Sender, waehrend der erste noch unterwegs ist. Ohne Absicherung
  // wuerde castHere() (das ebenfalls das globale `selected` liest) dann fuer den falschen Sender
  // gerufen, und zwei castHere()-Aufrufe koennten in beliebiger Reihenfolge ankommen und sich
  // gegenseitig ueberschreiben. Jeder zap()-Aufruf bekommt daher eine Nummer (seq); nur der Aufruf,
  // dessen Nummer beim Aufwachen noch die aktuelle ist, darf ueberhaupt etwas bewirken - jeder
  // ueberholte Aufruf bricht vorher ab, bevor er lokale Wiedergabe oder Cast anfasst. castHere()
  // selbst laeuft ueber eine Warteschlange, damit nie zwei Aufrufe gleichzeitig unterwegs sind.
  // *ChainActive haelt "ein Wechsel laeuft" auch fest, solange localId/boxChan das noch nicht
  // bestätigt haben - sonst wuerde ein zweiter, schneller Tipp faelschlich "laeuft nicht" lesen.
  async function zap(dir) {
    const list = view_();
    if (!list.length) return;
    const wasLocal = selected && typeof localId !== 'undefined' && (localId === selected.id || localChainActive);
    const wasCast = selected && (boxChan === selected.id || castChainActive);
    const at = selected ? list.findIndex((c) => c.id === selected.id) : -1;
    const next = list[at < 0 ? 0 : at + dir];
    if (!next) return;
    const seq = ++zapSeq;
    if (wasLocal) localChainActive = true;
    if (wasCast) castChainActive = true;
    try {
      await select(next);
      if (seq !== zapSeq) return;   // ein neuerer Tipp hat schon uebernommen: dem ueberlassen
      if (wasLocal) playHere();
      if (wasCast) {
        castQueue = castQueue.then(() => (seq === zapSeq ? castHere() : null))
          .catch((err) => { if (seq === zapSeq) say(err.message, true); });   // nie die Kette fuer spaetere Tipps vergiften
        await castQueue;
      }
    } catch (err) { say(err.message, true); }
    finally { if (seq === zapSeq) { localChainActive = false; castChainActive = false; } }
    if (seq === zapSeq) chrome();
  }
  $('#prevCh').addEventListener('click', () => zap(-1));
  $('#nextCh').addEventListener('click', () => zap(1));
  $('#miniPrev').addEventListener('click', () => zap(-1));
  $('#miniNext').addEventListener('click', () => zap(1));

  /* ---- Meldungen: außerhalb des Players als kurze Einblendung, sonst sieht man sie nicht ---- */
  const baseSay = say;
  let toastTimer = 0;
  say = (text, isErr) => {
    baseSay(text, isErr);
    if (!mq.matches || !text || pane === 'player' || pane === 'settings') return;
    const el = $('#toast');
    el.textContent = text;
    el.classList.toggle('err', !!isErr);
    el.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove('show'), isErr ? 5000 : 3000);
  };

  /* ---- Filter ---- */
  const fbtn = $('#filterBtn');
  fbtn.addEventListener('click', () => {
    const open = !body.classList.contains('filters-open');
    body.classList.toggle('filters-open', open);
    fbtn.setAttribute('aria-expanded', String(open));
  });
  const filterCount = () => ['#country', '#group'].filter((s) => $(s).value).length;
  const markFilters = () => { fbtn.dataset.count = String(filterCount()); };
  ['#country', '#group'].forEach((s) => $(s).addEventListener('input', markFilters));
  markFilters();

  /* ---- Zustand nachziehen ---- */
  new MutationObserver(chrome).observe($('#title'), { childList: true, characterData: true, subtree: true });
  for (const ev of ['play', 'pause', 'ended', 'emptied', 'loadstart']) video.addEventListener(ev, chrome);
  setInterval(chrome, 1500);                      // localId ändert sich in app.js ohne Ereignis
  new ResizeObserver(() => { if (typeof renderList === 'function') renderList(); }).observe($('#list'));

  mq.addEventListener('change', () => {
    place();
    if (!mq.matches) { body.classList.remove('nav-open', 'filters-open'); for (const el of inertTargets()) el.inert = false; navOpen = false; }
    pane = tabView(tab);
    chrome();
  });
  place();
  pane = tabView(tab);
  chrome();
})();
