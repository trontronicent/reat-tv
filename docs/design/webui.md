# IPTV Cast Web UI — Design

Datum: 2026-10-30

## Ziel

Ein Webinterface, erreichbar von allen Adressen des PCs, das die Senderliste
`https://iptv-org.github.io/iptv/index.m3u` lädt. Sender lassen sich im Browser
ansehen oder auf die Xiaomi TV-Box (Google Cast) weiterstreamen.

## Umgebung (geprüft am 2026-10-30)

- PC mit mehreren Netzen, z. B. WLAN (`192.168.1.x`) und Windows-Hotspot/Internetfreigabe (`192.168.137.1`, Netz der Box).
- Box: Google-Cast-Gerät (Xiaomi TV-Box), Port 8009 offen, Adresse z. B. `192.168.137.x`.
- ffmpeg 8.1 (WinGet), Python 3.12.
- Windows ist deutschsprachig: Tool-Ausgaben nie auf englische Strings prüfen.

## Entscheidungen

- Casting serverseitig (`pychromecast`, Default Media Receiver). Jeder Browser/jedes Gerät kann steuern.
- Feste Playlist-URL, täglich aktualisiert, Cache lokal; optional andere M3U-URL.
- Favoriten und eigene Anzeigenamen serverseitig gespeichert (gelten für alle Geräte).
- Kein Login (Heimnetz). Server lauscht auf `0.0.0.0`.
- Streams laufen über einen Proxy im Server (CORS, Pfad-Umschreibung).
- Neukodierung optional mit Hardware-Auswahl (NVENC, QuickSync, AMF, CPU/x264).
- Totprüfung nur beim Abspielen, kein Hintergrundscan.

## Fakten über die Liste (geprüft am 2026-10-30)

11.379 Sender. Pro Sender nur `tvg-id`, `tvg-logo`, `group-title` (+ bei ~600 ein
`http-user-agent`, bei wenigen `#EXTVLCOPT:http-referrer`). Es gibt **kein**
`tvg-country`/`tvg-language`; das Land steckt im `tvg-id`-Suffix, eine Sprache gibt es
nicht (daher kein Sprachfilter). Der Proxy und ffmpeg müssen User-Agent/Referrer
mitsenden, sonst liefern diese Sender Fehler.

## Architektur

Ein FastAPI-Prozess, Port 8200 (konfigurierbar).

| Baustein | Aufgabe | Abhängigkeit |
|---|---|---|
| `playlist` | M3U laden, parsen, cachen, täglich erneuern, Cache-Alter melden | Netz |
| `store` | Favoriten + Anzeigenamen in JSON; Original bleibt, Override nur in der Anzeige | Dateisystem |
| `proxy` | Streams durchreichen, `.m3u8`-Pfade umschreiben, pro Sender User-Agent/Referrer aus der Liste setzen | Netz |
| `transcode` | ffmpeg pro Sender → H.264/AAC-HLS; startet nur bei Nutzung, stoppt ohne Client | ffmpeg |
| `cast` | Box per mDNS finden, laden/stoppen/Lautstärke/Status | pychromecast |
| `api` + Web-UI | REST-Endpunkte und statische Oberfläche | alle |

### Datenfluss

- **Ansehen:** UI lädt `/stream/<id>.m3u8`, hls.js spielt ab; Server holt den Originalstream.
- **Auf Box:** `POST /cast/play {channel}`. Server weist die Box an,
  `http://<PC-IP im Netz der Box>:8200/stream/<id>.m3u8` zu laden. Die PC-IP wird
  anhand des Subnetzes der Box gewählt (z. B. `192.168.137.1`), nicht die WLAN-IP.

### Wiedergabemodi

- **Durchleiten** (Standard): keine Neukodierung.
- **Neu kodieren:** ffmpeg, Encoder wählbar (NVENC, QuickSync, AMF, x264). Beim Start
  wird per Testlauf ermittelt, welche Encoder funktionieren; nur diese erscheinen.
- **Auto:** bei Fehlschlag bietet die UI Neukodieren mit dem zuletzt gewählten Encoder
  an; nie ohne Zutun des Nutzers.

Modus und Encoder gelten global als Standard und sind pro Sender überschreibbar.

## Oberfläche

Responsive (auch Handy).

- **Links:** Suche; Filter Land (aus dem Suffix der `tvg-id`, z. B. `ZDF.de@SD` → `de`) und
  Kategorie (`group-title`); Schalter "Nur Favoriten"; virtualisierte Liste (>10.000 Einträge)
  mit Logo, Anzeigename, Land; Stern (Favorit), Stift (Umbenennen, Originalname als
  Hinweis, "Zurücksetzen"). Favoriten stehen oben.
- **Rechts:** hls.js-Player; Knöpfe "Hier ansehen" / "Auf TV-Box streamen"; Box-Leiste
  (Name, online/offline, aktueller Sender, Stopp, Lautstärke); Menü "Wiedergabe"
  (Modus, Encoder, "Als Standard speichern"). Läuft ein Cast, spielt der lokale Player nicht.
- **Kopf:** Feld "Andere Playlist-URL".

## Fehlerverhalten

- Toter/nicht abspielbarer Sender: klare Meldung ("Stream antwortet nicht",
  "Format wird nicht unterstützt"); bei Letzterem Knopf "Neu kodieren".
- Box nicht erreichbar: "Auf TV-Box streamen" deaktiviert, Grund in der Leiste.
- Playlist-URL nicht erreichbar: letzter Cache, Alter wird angezeigt.

## Tests

- pytest: M3U-Parser (echte iptv-org-Zeilen, Sonderzeichen, fehlende Felder); `store`
  (Umbenennen, Zurücksetzen, Favoriten); `.m3u8`-Umschreibung; Encoder-Auswahl mit
  gefakter ffmpeg-Ausgabe; Wahl der PC-IP passend zum Box-Subnetz.
- Echttest: Sender im Browser abspielen, auf die Box schicken (Box-Status/Log prüfen;
  ob das Bild erscheint, bestätigt der Nutzer), NVENC mit einem Sender testen, der
  Durchleiten nicht schafft.

## Betrieb

- Eigenes venv `J:\stream-googlecast\venv` mit Python 3.12 (voller Pfad). Pakete:
  `fastapi`, `uvicorn`, `pychromecast`, `httpx`, `pytest`. Keine globalen Installs.
- Start über `start.ps1`; Port wird vor dem Start auf Verfügbarkeit geprüft.
- Windows-Firewall-Regel für den Port (nur lokale Subnetze, `-RemoteAddress LocalSubnet`); braucht einmalig Admin,
  vorher nachfragen.
- Autostart beim Login nur auf Wunsch.
- Daten in `J:\stream-googlecast\data` (Cache, Favoriten, Namen).

## Nicht enthalten

Login, Hintergrund-Scan auf tote Sender, Aufnahmen, EPG.
