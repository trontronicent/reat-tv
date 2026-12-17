'use strict';
/* Start: läuft zuletzt, wenn alle Skripte geladen sind. */
applyStatic();
$('#lang').value = LANG;
try { $('#health').value = localStorage.getItem('health') || ''; } catch (_) { /* egal */ }
loadFilters();
readRow();
loadQuality();
loadAutostart();
loadNetworks();
loadPlexAddr();
loadSlate();
loadAll().then(pollTest).catch((e) => say(t('say.loadFail', { err: e.message }), true));
pollBox();
tickEpg();
setInterval(tickEpg, 60000);
setInterval(refreshDvrStorage, 60000);
refreshEpgStatus();

