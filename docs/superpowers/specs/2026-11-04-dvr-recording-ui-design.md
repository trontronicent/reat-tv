# DVR-Aufnahme — UI (Plan B) — Design

## Kontext

Folge-Design zu `docs/superpowers/specs/2026-11-04-dvr-recording-design.md`. Das Backend (Plan A,
siehe `docs/superpowers/plans/2026-11-04-dvr-recording-backend.md`) ist fertig und bietet
`GET/POST /api/dvr/recordings`, `DELETE /api/dvr/recordings/{id}` und `GET /recordings/{id}.mp4`.
Dieser Durchgang baut die Bedienoberfläche darauf: einen Menüpunkt zum Planen/Verwalten von
Aufnahmen, einen "Aufnehmen"-Button im Guide-Detaildialog, und Settings-Felder für Speicherpfad und
Standard-Padding.

## Navigation

Neuer Top-Level-Tab **„Aufnahmen"** (`#tabDvr`), eingereiht neben den bestehenden Tabs „Alle Sender"/
„Favoriten"/„Programm"/„Hilfe"/„Einstellungen" in [`app/static/index.html`](../../../app/static/index.html)
(`<div class="tabs" role="tablist">`, siehe `#tabAll`/`#tabFav`/`#tabGuide`/`#tabHelp`/`#tabSettings`
dort). Die Tab-Umschaltung in [`app/static/app.js`](../../../app/static/app.js) (`setTab()`, Zeile ~421)
bekommt einen fünften Eintrag `['dvr', '#tabDvr']` in der Toggle-Liste und einen `main`-Modus
`dvr-mode` (analog zu `guide-mode`/`help-mode`/`settings-mode`). `mobile.js` verschiebt `.tabs`
automatisch in die Drawer-Navigation (`[$('.tabs'), '#drawerNav']`) — der neue Tab-Button braucht dafür
keine eigene Mobile-Anpassung.

Ein neuer Settings-Sub-Tab **„DVR"** (`data-sub="dvr"`) wird in die bestehende Sub-Tab-Leiste der
Einstellungen eingereiht (`<div class="subtabs" ... data-for="settings">`, neben `dash`/`play`/`src`/
`net`/`sys`).

## Das „Aufnahmen"-Formular (ein Formular, zwei Einstiege)

Ein einziges Formular bedient sowohl die manuelle Planung als auch die Übernahme aus dem Guide —
kein zweites, separates Planungsformular:

- **Felder:** Kanal (`<select>` mit allen Sendern aus der schon geladenen Playlist, wie die
  bestehende Senderliste sortiert), Titel (Text, vorbelegt bei Guide-Übernahme, sonst frei),
  Start/Ende (`<input type="datetime-local">` — kein Datepicker-Library-Zusatz, passt zum
  bisherigen minimalistischen Stil der App), Vor-/Nachlauf in Minuten (zwei Zahlenfelder,
  vorbelegt mit dem Settings-Default aus `GET /api/dvr/settings`, aber überschreibbar — die
  JSON-Felder `pad_start_min`/`pad_end_min` im `POST`-Body sind optional und werden nur gesendet,
  wenn das Feld vom Default abweicht oder generell immer mitgesendet, da der Server bei `null`
  ohnehin auf den Default zurückfällt).
- **Absenden:** `POST /api/dvr/recordings` mit `{channel_id, title, start, stop, source, pad_start_min,
  pad_end_min}` — `start`/`stop` als Unix-Sekunden aus den `datetime-local`-Werten umgerechnet
  (`new Date(value).getTime() / 1000`, lokale Zeitzone des Browsers). Bei Erfolg: Formular leeren,
  Liste neu laden, Toast „Aufnahme geplant".
- **Guide-Übernahme:** Der bestehende Show-Details-Dialog (`#showDlg` in `index.html`, befüllt von
  `showProgramme(c, p)` in `app.js`, siehe `docs/superpowers/plans/2026-11-03-guide-details-and-quickswitch.md`
  für dessen Herkunft) bekommt einen dritten Button neben `#showDlgWatch`/`#showDlgCast`:
  **„Aufnehmen"** (`#showDlgRecord`). Klick darauf: Dialog schließen, `source: "guide"` merken,
  Formular im „Aufnahmen"-Tab mit Kanal/Titel/Start/Ende aus der gerade offenen Sendung vorbelegen
  (dafür müssen `showProgramme` bzw. die Dialog-Dataset-Attribute auch `start`/`stop` der Sendung
  tragen, nicht nur die Kanal-Id wie bisher — kleine Erweiterung an bestehendem Code), zum
  „Aufnahmen"-Tab wechseln (`setTab('dvr')`). Der Nutzer sieht/bestätigt Padding und Titel dort,
  bevor etwas angelegt wird — kein Hintergrund-POST direkt aus dem Guide-Dialog.

## Die Aufnahmenliste

Unter dem Formular: alle Einträge aus `GET /api/dvr/recordings`, gruppiert nach Status in dieser
Reihenfolge: **läuft** (`warming`, `recording`), **geplant** (`scheduled`), **fertig** (`completed`),
**fehlgeschlagen** (`failed`); `remuxing` zählt zu „läuft". Jede Zeile zeigt Sender, Titel,
Start–Ende (lokale Zeit), Status-Badge; bei `completed` ein Abspiel-Link (`<a href="/recordings/{id}.mp4">`,
öffnet im bestehenden Player-Mechanismus oder schlicht als Browser-Download/-Stream — kein neuer
Player-Code nötig, `<video>`-Tag oder direkter Link reicht, siehe Testing-Abschnitt); bei allen
nicht-abgeschlossenen Status ein „Abbrechen"-Button (`DELETE /api/dvr/recordings/{id}`), bei
`completed`/`failed` ein „Löschen"-Button (gleicher Endpunkt — das Backend löscht serverseitig
ohnehin bei `cancel()` die Datei, falls vorhanden). Die Liste wird beim Tab-Wechsel zu „Aufnahmen"
und nach jeder Aktion neu geladen (kein Live-Polling in dieser Version — YAGNI, der Nutzer kann den
Tab neu öffnen).

## Settings-Karte „DVR"

Neue `<section data-sub="dvr" class="hcard">` mit drei Feldern: Speicherpfad (Text, Platzhalter zeigt
den aktuellen Default), Vorlauf/Nachlauf in Minuten (zwei Zahlenfelder). Lädt via neuem
`GET /api/dvr/settings` (`{dvr_dir, pad_start_min, pad_end_min}`), speichert via
`POST /api/dvr/settings` mit demselben Shape. Dieser Endpunkt existiert noch nicht — Plan A hat die
Werte nur als rohe `Store`-Settings ohne HTTP-Zugriff angelegt (siehe `app/routes/dvr.py`: liest
`dvr_pad_start_min`/`dvr_pad_end_min` nur serverseitig als Default beim Anlegen). Neu in `app/routes/dvr.py`:

```python
@router.get("/api/dvr/settings")
def get_dvr_settings():
    return {"dvr_dir": store.get_setting("dvr_dir") or str(c.dvr.recordings_dir()),
            "pad_start_min": store.get_setting("dvr_pad_start_min", 0),
            "pad_end_min": store.get_setting("dvr_pad_end_min", 0)}


@router.post("/api/dvr/settings")
def set_dvr_settings(body: DvrSettingsBody):
    if body.dvr_dir is not None:
        store.set_setting("dvr_dir", body.dvr_dir)
    if body.pad_start_min is not None:
        store.set_setting("dvr_pad_start_min", body.pad_start_min)
    if body.pad_end_min is not None:
        store.set_setting("dvr_pad_end_min", body.pad_end_min)
    return get_dvr_settings()
```

(genaue Signatur/Body-Schema wird im Implementierungsplan festgezurrt — das Muster folgt den
bestehenden Endpunkten wie `/api/slate` in `app/routes/preferences.py`.) Kein Validierungsfehler
geplant, der eine neue übersetzbare Servermeldung bräuchte (Pfad wird erst beim nächsten
Aufnahmestart verwendet, nicht sofort geprüft) — falls beim Implementieren doch einer entsteht, muss
er wie in Plan A in `i18n.js`/`i18n.de.js`/`i18n.en.js` ergänzt werden (siehe `test_i18n.py`).

## i18n

Neue Schlüssel (Namensraum `dvr.*` für UI-Texte, passend zu bestehenden Namensräumen wie `pbs.*`,
`epgset.*`): Tab-Label (`tab.dvr`), Sub-Tab-Label (`ss.dvr`), Formular-Beschriftungen (Kanal, Titel,
Start, Ende, Vorlauf, Nachlauf, „Planen"-Button), Status-Badges (`dvr.status.scheduled` etc.),
Listen-Überschriften je Gruppe, Abbrechen/Löschen/Abspielen-Buttons, Toast-Texte. Jeder Schlüssel
braucht einen Eintrag in **beiden** `i18n.de.js` und `i18n.en.js` (siehe
`test_both_languages_have_the_same_keys` in `tests/test_i18n.py`) und muss tatsächlich im
HTML/JS referenziert werden (siehe `test_every_key_used_in_page_and_script_exists`).

## Testing

- Playwright-UI-Test (neue Datei oder Erweiterung von `tests/test_guide_ui.py` — Entscheidung im
  Implementierungsplan) nach den in `TASK13-HANDOFF.md` festgehaltenen Konventionen dieses Projekts:
  `live_server`-Fixture, `wait_app_ready(page)`, `page.clock.set_fixed_time(NOW)`, `open_guide(page,
  live_server, env)`. Deckt ab: Klick auf „Aufnehmen" im Show-Dialog füllt das Formular im
  „Aufnahmen"-Tab vor und wechselt den Tab; Anlegen über das Formular zeigt den Eintrag in der Liste;
  „Abbrechen" entfernt ihn wieder.
- Routen-Test für `GET/POST /api/dvr/settings` nach Muster der bestehenden `/api/slate`-Tests in
  `tests/test_dvr_api.py`.
- `tests/test_i18n.py` deckt automatisch ab, dass alle neuen Schlüssel/Servermeldungen vollständig
  übersetzt und tatsächlich referenziert sind — keine zusätzlichen manuellen Tests dafür nötig.

## Bewusst außerhalb des Scopes

- Live-Polling der Aufnahmenliste (Status-Updates nur per manuellem Neuladen/Tab-Wechsel).
- Eigener Videoplayer für Aufnahmen (ein Link/`<video>`-Tag auf `/recordings/{id}.mp4` reicht).
- Bearbeiten einer schon angelegten Aufnahme (nur Anlegen/Abbrechen/Löschen).
- Mobile-spezifisches Layout jenseits der automatischen Tab→Drawer-Verschiebung durch `mobile.js`.
