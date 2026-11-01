# Programmdaten (EPG) und TV-Guide — Design

Datum: 2026-10-30

## Ziel

Für die Sender der iptv-org-Liste Programmdaten anzeigen: pro Sender "Jetzt" und
"Danach", eine Detailkarte beim gewählten Sender und ein TV-Guide-Reiter mit
Zeitleiste für die Favoriten. Die Daten kommen aus fertigen XMLTV-Dateien. Ein
Grabber (`iptv-org/epg`) ist ausdrücklich **später** und nur für Lücken bei den
Favoriten vorgesehen, nicht Teil dieses Umfangs.

## Messungen (2026-10-30, echte Dateien, 11.379 Sender)

- `guides.json` der iptv-org-API ordnet 4.784 Sendern (42 %) eine Guide-Quelle zu; das
  nutzt nur der spätere Grabber.
- Pluto TV über `https://i.mjh.nz/PlutoTV/all.xml.gz` (7,5 MB): 2.591 Kanäle, 73.130
  Sendungen; Zuordnung über die 24-stellige Kanal-ID in der Stream-URL ergibt
  **1.128 Sender**.
- `epgshare01` pro Land `https://epgshare01.online/epgshare01/epg_ripper_<LAND>1.xml.gz`
  (1–9 MB; vorhanden: AT1 AU1 BR1 CH1 DE1 ES1 FR1 IT1 NL1 PL1 TR1 UK1 US2; **404:** US1 CA1
  RU1). Exakte `tvg-id`-Treffer nur ~120 Sender; bei DE1 steigen die Treffer von 19 auf 43,
  wenn IDs normalisiert verglichen werden (`ARDalpha.de` ↔ `ARD.alpha.de`).
- Die Welt-Datei `epg_ripper_ALL_SOURCES1.xml.gz` hat 208 MB und ist ausgeschlossen.
- `mjh.nz` Plex (0 Treffer) und SamsungTVPlus (12 Treffer) sind kaum nützlich und
  vorerst nicht eingebunden.
- Realistische Abdeckung mit den leichten Quellen: ~12–15 % aller Sender, in
  Deutschland ~50 % (218 von 424). Viele deutsche Sender sind kleine Regional- und
  Spartenkanäle, für die kein kostenloser Anbieter Daten hat.
- XMLTV-Zeitformat: `20261030040000 +0000`.

## Entscheidungen

- Quellen: Pluto (immer) + `epgshare01` für gewählte Länder, Standard **DE, AT, CH**.
- Anzeige: Zeile + Detailkarte + eigener Reiter "Programm" (TV-Guide).
- Grabber später, nur für Favoriten ohne Daten.
- Nicht enthalten: Erinnerungen, Aufnahmen, Suche im Programm.

## Architektur

Neues Modul `app/epg.py` (Laden, Zuordnen, Speichern, Abfragen). Es bleibt unabhängig
von FastAPI und bekommt Download-Funktion und Zeit injiziert (testbar).

### Quellen und Zuordnung

- **Pluto:** Aus der Stream-URL eines Senders die 24-stellige Hex-ID ziehen
  (`[0-9a-f]{24}`) und gegen die Kanal-IDs der Pluto-Datei prüfen.
- **epgshare01:** Normalisieren heißt: Kleinbuchstaben, alle Zeichen außer `a-z0-9` entfernen.
  Erst die `tvg-id` ohne `@…`-Suffix (inklusive Länderendung, z. B. `ZDFinfo.de` →
  `zdfinfode`) gegen die normalisierten Kanal-IDs der Datei; wenn kein Treffer, der
  Anzeigename ohne Klammerzusätze wie `(1080p)` gegen die normalisierten `display-name`-Werte
  der Datei. Bei mehreren Treffern gewinnt der, dessen Kanal-ID auf dieselbe Länderendung
  (letztes Segment der `tvg-id` nach dem Punkt) endet, sonst gibt es keine Zuordnung
  (lieber keine Daten als falsche).
- Ergebnis je Sender: höchstens eine Programmquelle (`source`, `epg_id`). Pluto hat
  Vorrang vor `epgshare01`.

### Laden

- Download per Stream (httpx), Obergrenze **80 MB komprimiert** pro Quelle (größer →
  abgelehnt und gemeldet), gzip entpacken, XMLTV mit `iterparse` lesen; Elemente nach dem
  Verarbeiten freigeben.
- Behalten werden nur Sendungen zugeordneter Sender im Fenster **jetzt − 2 h bis jetzt + 48 h**.
- Zeiten als UTC-Sekunden (Integer). Fehlendes Ende → Start der nächsten Sendung des
  Senders; fehlt auch die → Sendung verwerfen.
- Pro Quelle eine Transaktion: erst nach vollständigem Lesen werden die alten Daten dieser
  Quelle ersetzt. Fehler (Netz, 404, kaputte Datei, zu groß) lassen die alten Daten
  stehen und stehen im Status.
- Aktualisierung täglich im Hintergrund und per Knopf; läuft in einem Thread und
  blockiert nichts. Nie zwei Läufe gleichzeitig.

### Speicher

SQLite `data/epg.sqlite` (nur Standardbibliothek):
- `mapping(channel_id TEXT PRIMARY KEY, source TEXT, epg_id TEXT)`
- `programme(source TEXT, epg_id TEXT, start INTEGER, stop INTEGER, title TEXT, desc TEXT, category TEXT)`
  mit Index auf `(source, epg_id, start)`
- `source_status(source TEXT PRIMARY KEY, ok INTEGER, checked INTEGER, message TEXT, channels INTEGER)`

Die Länderwahl liegt wie die Favoriten im `Store` (`settings.epg_countries`, Standard
`["de","at","ch"]`).

### Schnittstellen

- `GET /api/epg/now` → `{ "<channel_id>": { "now": {title,start,stop}, "next": {title,start} | null } }`
  für alle Sender mit laufender Sendung.
- `GET /api/epg/channel/<id>?hours=12` → `{ "programmes": [{title,desc,category,start,stop}] }`
  (laufende und folgende Sendungen); unbekannter Sender → 404; Sender ohne Daten → leere Liste.
- `GET /api/epg/guide?ids=a,b,c&from=<s>&to=<s>` → `{ "<channel_id>": [{title,start,stop}] }`,
  höchstens 60 Sender und 24 Stunden pro Aufruf.
- `GET /api/epg/status` → Stand, Anzahl Sender mit Daten, Quellen mit ok/Meldung, läuft ein Update.
- `POST /api/epg/refresh` → startet ein Update (202), wenn nicht schon eins läuft.
- `GET /api/epg/countries`, `POST /api/epg/countries {countries:[...]}` → Länder aus der
  festen Liste der verfügbaren Dateien (`at au br ch de es fr it nl pl tr uk us2`); andere
  Werte → 400. Änderung löst ein Update aus.

Alle Zeiten in der API sind UTC-Sekunden (Unix); die Oberfläche rechnet in Ortszeit um.

## Oberfläche

- **Senderliste:** zweite Zeile `Jetzt: Titel` mit dünnem Fortschrittsbalken, nur wo Daten
  da sind; die Zeilenhöhe bleibt fest (virtuelle Liste), die Zeile ersetzt nichts
  Wichtiges (Land/Kategorie bleiben). Abruf von `/api/epg/now` einmal pro Minute.
- **Detailkarte** unter dem Player: *Jetzt* (Titel, von–bis, Fortschritt, Beschreibung),
  dazu die nächsten 6 Sendungen; ohne Daten "Keine Programmdaten für diesen Sender".
- **Reiter "Programm"** (dritter Reiter): Zeitleiste für die Favoriten in eigener
  Reihenfolge. Links feste Senderspalte (Logo, Name, ▶, Cast), rechts Zeit; 30 min = feste
  Breite, rote Jetzt-Linie, ◀ ▶ in 3-Stunden-Schritten, "Jetzt". Klick auf eine Sendung
  wählt den Sender. Favoriten ohne Daten stehen als leere Zeile mit "keine Daten" da.
  Handy: schmale Senderspalte (Logo + ▶), Zeitleiste scrollt seitlich.
- **Einstellungen "Programmdaten"** (aufklappbar): Länder zum Ankreuzen, "Jetzt
  aktualisieren", Status ("Stand vor X Min · N Sender mit Daten", Fehler je Quelle,
  "Programmdaten werden geladen …").

## Fehlerverhalten

- Quelle weg/404/kaputt/zu groß: übersprungen, Rest läuft, alte Daten bleiben, Status zeigt Grund.
- Erster Start ohne Daten: App normal, ohne Programm; erstes Laden im Hintergrund.
- Zeiten intern UTC; Anzeige in Gerätezeit.
- Es gehen keine Nutzerdaten an die Quellen (nur Downloads vom PC).

## Tests

- pytest mit kleinen echten XMLTV-Ausschnitten und Fake-Download: Parser (Zeitzone,
  Sonderzeichen, fehlendes Ende), Zuordnung (Pluto-URL-ID, normalisierte ID, Name,
  Mehrdeutigkeit → keine Zuordnung, Vorrang Pluto), Fenster-Filter, Quelle fehlgeschlagen
  ohne Datenverlust, Größenlimit, die Abfragen und die Länderwahl (inkl. 400).
- Browser-Test an einer Kopie der echten Daten (Port 8201): Zeile mit Fortschritt,
  Detailkarte, Guide-Reiter auf Desktop und Handy.
- Nach der Umsetzung Abdeckung der echten Favoriten messen und die Sender ohne Daten nennen.

## Umsetzungsreihenfolge

1. Server: `epg`-Modul, Datenbank, Abfragen, Tests.
2. Programm in Zeile, Detailkarte und Einstellungen.
3. TV-Guide-Reiter.

Jeder Schritt wird einzeln geprüft und committed.
