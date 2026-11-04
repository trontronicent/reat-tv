# DVR-Aufnahme — Design

## Kontext

Aus `ideas.md`: "Record a channel on a schedule (ffmpeg segment to file)." Ziel dieses
Durchgangs: eine Sendung aus dem Guide oder einen Kanal/Zeitraum manuell aufnehmen
können, mit konfigurierbarem Vor-/Nachlauf und mindestens 60 Sekunden Prebuffer, bevor
die eigentliche Aufnahme beginnt. Retention/Speicherplatz-Management (Auto-Löschung) ist
bewusst **nicht** Teil dieses Designs — eigene, spätere Idee.

## Architektur

Neues Modul `app/dvr.py`:

- **`Recording`** — Datensatz: `id`, `channel_id`, `title`, `source` (`"guide" | "manual"`),
  `programme_start`/`programme_stop` (nur bei `source == "guide"`, informativ),
  `start_ts`/`stop_ts` (effektive Zeiten **inklusive** Padding — das, wonach der Scheduler
  tatsächlich handelt), `pad_start_min`/`pad_end_min` (die für diese Aufnahme verwendeten
  Werte, Default oder Override), `status` (`scheduled | warming | recording | remuxing |
  completed | failed`), `file_path` (gesetzt nach erfolgreichem Remux), `error` (Text bei
  `failed`), `created_at`.
- **`DvrScheduler`** — läuft alle ~10 s über `Background.every` (Muster aus
  [`app/tasks.py`](../../../app/tasks.py)), prüft alle nicht-abgeschlossenen `Recording`s
  und löst Zustandsübergänge aus (siehe Datenfluss unten).
- **`Recorder`** — eine Instanz pro aktiver Aufnahme, hält den ffmpeg-Subprozess
  (`asyncio.create_subprocess_exec`), kennt `stop()` (sauberes Beenden) und `poll()`
  (Status/Exitcode).

Persistenz über die bestehende `Store`-Klasse ([`app/store.py`](../../../app/store.py)),
analog zum Favoriten-Muster: neue Methoden `recordings() -> list[dict]`,
`add_recording(rec) -> None`, `update_recording(id, **fields) -> None`,
`remove_recording(id) -> None`. Neue globale Settings (generisch über
`get_setting`/`set_setting`, wie schon für `slate`/`quality` genutzt):
`recordings_dir` (Default `data/recordings`), `pad_start_min`, `pad_end_min`
(Default-Vor-/Nachlauf in Minuten).

Neues Routenmodul `app/routes/dvr.py`, registriert wie die anderen Module in
[`app/main.py`](../../../app/main.py) über `module.build(c)`.

## Datenfluss

### Anlegen

- **Aus dem Guide:** Der Show-Details-Dialog (aus dem Quick-Switch-Projekt) bekommt einen
  "Aufnehmen"-Button. `POST /api/dvr/recordings` mit `{channel_id, title, start, stop,
  source: "guide"}` — die Werte kommen direkt aus der schon im Browser geladenen
  Guide-Antwort (`EpgDb.channel_programmes`/`guide` liefern `start`/`stop`/`title` je
  Sendung, aber keine eigene Programm-ID — es gibt keine stabile ID zum Nachschlagen,
  darum reicht der Dialog die Werte direkt weiter statt eine ID zu übergeben).
- **Manuell:** Neue Planungsseite, auf der Kanal + Start-/Endzeit frei gewählt werden.
  Gleicher Endpunkt, `source: "manual"`, kein `programme_id`.
- In beiden Fällen: `pad_start_min`/`pad_end_min` optional im Body, sonst Default aus den
  Settings. `start_ts = start - pad_start_min*60`, `stop_ts = stop + pad_end_min*60`.
  Status `scheduled`.

### Scheduler-Tick (alle ~10 s)

1. `scheduled` → `warming`, sobald `now >= start_ts - 60`: Beginnt, die eigene
   `/stream/<channel_id>.m3u8` periodisch leise abzufragen (GET, Antwort verworfen). Das
   hält den bestehenden Relay für diesen Kanal warm (`last_used` bleibt aktuell, siehe
   [`app/relay.py`](../../../app/relay.py) `IDLE_SECONDS`) und lässt ihn seine normale
   Anlaufphase (Slate → echte Segmente, `LEAD`/`SLATE_AT`) **vor** dem eigentlichen
   Aufnahmestart durchlaufen. Kein Schreiben auf Platte in dieser Phase.
2. `warming` → `recording`, sobald `now >= start_ts`: Startet
   `ffmpeg -i http://127.0.0.1:<app_port>/stream/<channel_id>.m3u8 -c copy
   <recordings_dir>/<id>.ts` als Subprozess. Aufnahme läuft als **HTTP-Client der eigenen
   Relay-URL** — exakt derselbe Endpunkt, den Browser/Cast auch benutzen, keine Änderung
   an `relay.py` nötig. `.ts` statt direkt `.mp4`: eine abgebrochene `.ts`-Datei bleibt
   immer abspielbar (kein Trailer/moov-Atom nötig), eine abgebrochene `.mp4` kann es nicht.
3. `recording` → `remuxing`, sobald `now >= stop_ts` **oder** der ffmpeg-Prozess
   unerwartet beendet ist: ffmpeg wird sauber gestoppt (`q` auf stdin, nach Timeout
   SIGTERM), dann Remux `ffmpeg -c copy -metadata comment="<Sender> – <Titel>"
   <id>.ts → <id>.mp4`.
4. `remuxing` → `completed` (Normalfall) oder `failed` (ffmpeg-Exitcode ≠ 0, oder die
   fertige `.mp4` ist unterhalb eines trivialen Größen-Schwellwerts — z. B. Quelle war die
   ganze Zeit down). Bei `completed`: `.ts` gelöscht, `file_path` auf die `.mp4` gesetzt.

### Wiedergabe

`recordings_dir` wird per `StaticFiles`-Mount ausgeliefert (Starlette unterstützt Range-
Requests für lokale Dateien nativ — nötig für Seeking im Player). Neuer Menüpunkt
„Aufnahmen" listet alle `Recording`s nach Status gruppiert (geplant/läuft/fertig/
fehlgeschlagen), mit Abbrechen (bei `scheduled`/`warming`/`recording`) bzw. Löschen (bei
`completed`/`failed`, entfernt auch die Datei).

## Fehlerfälle

- **ffmpeg fehlt** (`shutil.which` schlägt fehl, wie schon in `state()` in
  [`library.py`](../../../app/routes/library.py) geprüft): Aufnahme wird nie gestartet,
  sofort `failed` mit entsprechender `error`-Meldung.
- **Quelle down beim Start:** ffmpeg läuft trotzdem an (gegen die eigene, dann
  dauer-Slate-zeigende Relay-URL), liefert aber am Ende eine (fast) leere Datei → nach
  Remux als `failed` erkannt (Größen-Schwellwert).
- **Festplatte voll:** ffmpeg bricht mit Fehler-Exitcode ab → `failed`, `error` aus
  ffmpeg-stderr (letzte Zeile).
- **App-Neustart während einer Aufnahme:** Beim Hochfahren werden verwaiste
  `warming`/`recording`-Einträge (Prozess existiert nicht mehr) als `failed` markiert.
  Kein automatisches Fortsetzen in dieser Version — bekannte Einschränkung.
- **App-Shutdown:** laufende `Recorder` werden beim Herunterfahren geordnet gestoppt
  (Hook analog zu `Background.stop()`) und noch remuxt, statt den bis dahin
  aufgenommenen Inhalt zu verlieren.

## Testing

- `Recording`-Zustandsübergänge als reine Logik testbar mit Fake-Clock und einem
  Fake-Subprocess-Runner (Muster: `tests/test_relay.py`, `tests/test_cast.py` — die
  Fakes in `tests/fakes.py` erweitern).
- Routen (`POST`/`GET`/`DELETE /api/dvr/recordings`) nach Muster `tests/test_api.py`.
- Kein echter ffmpeg-Aufruf in Tests — Subprocess-Erzeugung wird injiziert/gefaked.

## Bewusst außerhalb des Scopes

- Retention/Auto-Löschung nach Alter oder Speicherplatz-Limit.
- Automatisches Fortsetzen einer Aufnahme nach App-Neustart.
- Konflikterkennung bei überlappenden/doppelten Aufnahmen desselben Kanals.
