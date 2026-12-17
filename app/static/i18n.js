'use strict';
/* Texte der Oberfläche auf Deutsch und Englisch. Sprache: gemerkte Wahl, sonst Deutsch, wenn der Browser Deutsch
   anbietet, sonst Englisch. Statische Texte stehen im HTML mit data-i18n / data-i18n-html / data-i18n-attr.
   Die Wörterbücher liegen in i18n.de.js und i18n.en.js. */
const I18N = {};

/* Meldungen des Servers sind deutsch. Bekannte Meldungen werden hier in die gewählte Sprache übersetzt. */
const SERVER_MSG = [
  [/^Sender nicht gefunden$/, 'srv.noChannel'],
  [/^Nur http\(s\)(?:-URLs)? erlaubt$/, 'srv.httpOnly'],
  [/^Nur http\(s\)-Adressen oder der volle Pfad einer \.m3u-Datei$/, 'srv.listSource'],
  [/^Unbekannte Quelle$/, 'srv.badSource'],
  [/^Plugin ist fehlerhaft$/, 'srv.badPlugin'],
  [/^Playlist nicht ladbar$/, 'srv.playlistFail'],
  [/^Playlist nicht ladbar \((.*)\)$/, 'srv.playlistFailed'],
  [/^Keine Sender in der Playlist gefunden$/, 'srv.playlistEmpty'],
  [/^Zugriff über dieses Netzwerk gesperrt$/, 'srv.netBlocked'],
  [/^Ungültiger Modus$/, 'srv.badMode'],
  [/^Encoder '(.*)' ist auf diesem PC nicht verfügbar$/, 'srv.noEncoderNamed'],
  [/^Kein Encoder verfügbar$/, 'srv.noEncoder'],
  [/^ffmpeg beendet: ([\s\S]*)$/, 'srv.ffmpegEnded'],
  [/^Stream startet nicht \(Zeitüberschreitung\)$/, 'srv.txTimeout'],
  [/^Es läuft bereits ein Test$/, 'srv.testBusy'],
  [/^Keine Sender zum Testen$/, 'srv.noneToTest'],
  [/^Alle Tuner belegt$/, 'srv.tunersBusy'],
  [/^Quelle liefert keine Daten$/, 'srv.noData'],
  [/^Keine lokale Adresse im Netz der TV-Box gefunden$/, 'srv.noLocalAddr'],
  [/^TV-Box nicht erreichbar$/, 'srv.boxGone'],
  [/^Name fehlt$/, 'srv.noName'],
  [/^Server antwortet nicht \(im Test übersprungen\)$/, 'srv.skipped'],
  [/^Keine TV-Box eingerichtet \(Einstellungen, Netzwerk\)$/, 'srv.boxNone'],
  [/^Suche nach TV-Boxen fehlgeschlagen: ([\s\S]*)$/, 'srv.boxSearch'],
  [/^Dieses Ziel wird nicht durchgereicht$/, 'srv.blocked'],
  [/^Verbindung zur TV-Box fehlgeschlagen: ([\s\S]*)$/, 'srv.boxConnect'],
  [/^Cast fehlgeschlagen: ([\s\S]*)$/, 'srv.castFail'],
  [/^Autostart nicht möglich: ([\s\S]*)$/, 'srv.autoFail'],
  [/^Nur an diesem PC möglich$/, 'srv.localOnly'],
  [/^Unbekanntes Netzwerk$/, 'srv.badNet'],
  [/^Unbekannte Adresse$/, 'srv.badAddr'],
  [/^Ungültiger Modus$/, 'srv.badMode'],
  [/^Dieser PC lässt sich nicht sperren$/, 'srv.netLocked'],
  [/^Unbekanntes Ziel$/, 'srv.badTarget'],
  [/^Ungültige Stufe$/, 'srv.badTier'],
  [/^Ungültige Auflösung$/, 'srv.badHeight'],
  [/^Höchste Stufe nicht verfügbar$/, 'srv.noBest'],
  [/^Höchstens 60 Sender pro Aufruf$/, 'srv.max60'],
  [/^Zeitraum muss zwischen 1 Sekunde und 24 Stunden liegen$/, 'srv.badRange'],
  [/^Unbekannter Ländercode$/, 'srv.badCountry'],
  [/^Quelle antwortet nicht \((.*)\)$/, 'srv.srcDown'],
  [/^Quelle antwortet mit Status (\d+)$/, 'srv.srcStatus'],
  [/^Quelle antwortet mit Status (\d+) \[(.*)\]$/, 'srv.srcStatusInfo'],
  [/^Keine Antwort innerhalb von (\d+) s$/, 'srv.noReply'],
  [/^Test fehlgeschlagen \((.*)\)$/, 'srv.testErr'],
  [/^Master-Playlist ohne Stufen$/, 'srv.noVariants'],
  [/^Playlist enthält keine Abschnitte$/, 'srv.noSegments'],
  [/^Manifest nicht lesbar$/, 'srv.badManifest'],
  [/^DASH-Manifest nicht lesbar$/, 'srv.badDash'],
  [/^Stream ist DRM-geschützt \(nicht abspielbar\)$/, 'srv.drm'],
  [/^DASH-Manifest ohne Inhalt$/, 'srv.dashEmpty'],
  [/^DASH-Manifest ohne Videostufe$/, 'srv.dashNoVideo'],
  [/^Quelle liefert eine leere Antwort \(Sender evtl\. abgeschaltet\)$/, 'srv.emptyReply'],
  [/^DASH-Segment liefert keine Videodaten$/, 'srv.dashSeg'],
  [/^Playlist der Qualitätsstufe ungültig$/, 'srv.badVariant'],
  [/^Schlüssel des verschlüsselten Streams ungültig$/, 'srv.badKey'],
  [/^Quelle liefert keine Videodaten \(Fehlerseite\?\)$/, 'srv.noVideoPage'],
  [/^Quelle liefert keine Videodaten$/, 'srv.noVideo'],
  [/^Ende muss nach dem Start liegen$/, 'srv.dvrBadRange'],
  [/^Aufnahme nicht gefunden$/, 'srv.dvrNotFound'],
  [/^Kein Favorit$/, 'srv.notFavorite'],
  [/^Sender nicht in der aktuellen Liste$/, 'srv.notInList'],
  [/^Aufnahme ist noch nicht abgeschlossen$/, 'srv.dvrNotDone'],
  [/^Aufnahme läuft nicht$/, 'srv.dvrNotRunning'],
  [/^Bild nicht gefunden$/, 'srv.imgNotFound'],
  [/^Metadaten-Dienst nicht verfügbar$/, 'srv.noMetadata'],
  [/^PC-Bildschirm ist nicht freigegeben \(Bildschirm-Helfer läuft nicht\)$/, 'srv.noScreen'],
  [/^Segment nicht gefunden$/, 'srv.segNotFound'],
  [/^Serie nicht gefunden$/, 'srv.seriesNotFound'],
  [/^Titel fehlt$/, 'srv.noTitle'],
  [/^match: exact oder prefix$/, 'srv.badMatch'],
  [/^media_type: show, movie oder unclassified$/, 'srv.badMediaType'],
];

function detectLang() {
  try {
    const saved = localStorage.getItem('lang');
    if (saved === 'de' || saved === 'en') return saved;
  } catch (_) { /* Speicher gesperrt */ }
  const prefs = (navigator.languages && navigator.languages.length) ? navigator.languages : [navigator.language || ''];
  return prefs.some((l) => /^de(-|_|$)/i.test(l)) ? 'de' : 'en';
}

let LANG = detectLang();

function t(key, vars) {
  let s = (I18N[LANG] && I18N[LANG][key]) ?? I18N.de[key] ?? key;
  if (vars) s = s.replace(/\{(\w+)\}/g, (m, k) => (k in vars ? vars[k] : m));
  return s;
}

function serverMsg(msg) {
  const text = String(msg ?? '');
  if (LANG === 'de') return text;
  for (const [re, key] of SERVER_MSG) {
    const m = re.exec(text);
    if (m) return t(key, Object.fromEntries(m.slice(1).map((v, i) => [i, v])));
  }
  return text;
}

/* Statische Texte im HTML setzen:
   data-i18n="key" (Text), data-i18n-html="key" (HTML aus dem Wörterbuch), data-i18n-attr="placeholder:key;title:key" */
function applyStatic() {
  document.documentElement.lang = LANG;
  document.title = t('doc.title');
  document.querySelectorAll('[data-i18n]').forEach((el) => { el.textContent = t(el.dataset.i18n); });
  document.querySelectorAll('[data-i18n-html]').forEach((el) => { el.innerHTML = t(el.dataset.i18nHtml); });
  document.querySelectorAll('[data-i18n-attr]').forEach((el) => {
    for (const pair of el.dataset.i18nAttr.split(';')) {
      const [attr, key] = pair.split(':');
      if (attr && key) el.setAttribute(attr.trim(), t(key.trim()));
    }
  });
}

const locale = () => (LANG === 'de' ? 'de-DE' : 'en-GB');
