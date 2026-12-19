# Klingel-Fotos

<img src="icon.png" width="96" align="right" alt="Symbol">

Kleiner Docker-Container, der nach dem Klingeln das **beste Foto des Besuchers** aus den
[Frigate](https://frigate.video)-Aufnahmen holt, in voller Auflösung ablegt und an
[Home Assistant](https://www.home-assistant.io) meldet – zum Beispiel für eine iPhone-/Android-Benachrichtigung
mit Foto und einen Klingel-Verlauf im Dashboard.

## Was es macht

1. Home Assistant meldet das Klingeln per MQTT (`klingel/ring`, `{"ts": <Unix-Zeit>}`).
2. Der Container wartet 15 s (bis Frigate die Aufnahme geschrieben hat) und fragt Frigates **Personen-Ereignis** zum
   Klingeln ab. Daraus ergibt sich das Zeitfenster: vom Beginn der Person (0,5 s davor) bis zu ihrem Ende (0,5 s danach),
   begrenzt auf höchstens 8 s vor bis 5 s nach dem Klingeln. Aus diesem Fenster holt er Bilder im Abstand von 0,5 s in
   voller Auflösung aus den Frigate-Aufnahmen (höchstens 24). Hat Frigate keine Person gefunden, gelten die festen
   Zeitpunkte aus `OFFSETS`. Alle Zeitangaben (Dateinamen, Anzeige) sind Sekunden relativ zum Klingeln.
3. Jedes Bild wird auf Gesichter geprüft (OpenCV, frontal und im Profil, auch gespiegelt). Eine Personenerkennung im
   Bild selbst gibt es bewusst nicht mehr, sie lieferte an der Haustür zu viele Fehlalarme (Dachrinne, Türgriff).
4. Beste Aufnahme: Gibt es Bilder mit Gesicht, gewinnt das mit dem höchsten Wert (Gesichtsgröße × Schärfe), zugeschnitten
   auf das Gesicht. Sonst nimmt das Programm Frigates zugeschnittenes Personenfoto des Ereignisses, und wenn auch das
   fehlt, das schärfste Gesamtbild nahe am Klingeln. Als „beste_*.jpg“ markiert, in `meta.json` steht die Quelle
   (`gesicht`, `frigate` oder `vollbild`).
5. Alles landet in `/data/<Datum_Uhrzeit>_<Name>/` (höchstens 15 Bilder als Voll- und Ausschnittbild, `meta.json`;
   der Ausschnitt ist bei Gesicht der Gesichtszuschnitt, sonst das verkleinerte Gesamtbild); Aufbewahrung 7 Tage
   (nach Änderungszeit des Ordners). Aufbau siehe [Ordnerstruktur](#ordnerstruktur).
6. Der Name kommt aus Frigates Gesichtserkennung (`sub_label`, sonst „Unbekannt“). Berücksichtigt werden alle
   Personen-Ereignisse, die sich mit dem Zeitraum 12 s vor bis 6 s nach dem Klingeln überschneiden – auch solche, die
   schon deutlich vorher begonnen haben (Abfrage bis 3 Minuten zurück). Ein erkannter Name gewinnt gegenüber Ereignissen
   ohne Namen; bei mehreren Namen der mit der höchsten Erkennungssicherheit. Das Log listet jedes berücksichtigte
   Ereignis mit Zeiten relativ zum Klingeln.
7. Ausgabe per MQTT: `klingel/result` und per MQTT-Discovery `image.klingel_foto_1…5` sowie
   `sensor.klingel_verlauf` (Attribut `events`) für Dashboards.

## Ordnerstruktur

```
/data/
  verlauf.json                      # letzte Ereignisse (Quelle für sensor.klingel_verlauf)
  2026-12-19_16-09-38_Anna/         # JJJJ-MM-TT_HH-MM-SS_<Name>
    beste_ausschnitt.jpg, beste_voll.jpg
    ausschnitt_00_-1.0s.jpg, voll_00_-1.0s.jpg, …
    meta.json                       # name (mit Leerzeichen), ordner, zeit, bestes, bilder
  2026-12-19_17-30-05_Unbekannt/    # ohne erkannten Namen
```

- **Name im Ordnernamen:** Home Assistant liefert aus Medienordnern nur Bilder, Audio und Video aus, keine
  `meta.json`. Ordner- und Dateinamen sind dagegen über die Medienquelle lesbar; so kann ein Dashboard den Namen
  auch zu älteren Aufnahmen anzeigen.
- **Säuberung:** Buchstaben (auch Umlaute und ß), Ziffern und `-` bleiben, Leerzeichen und alle anderen Zeichen
  werden zu `-` (mehrere hintereinander zu einem), höchstens 30 Zeichen. `_` kommt im Namen nie vor, es trennt
  Zeitstempel und Name: Die ersten 19 Zeichen sind immer der Zeitstempel. Aus „Anna Lena“ wird `…_Anna-Lena`;
  der Originalname steht weiter in `meta.json`, `klingel/result` und `sensor.klingel_verlauf`. Ohne Namen
  entfällt der Teil `_<Name>`.
- **Ablauf:** Der Container schreibt zuerst in einen versteckten Arbeitsordner (`.neu_…`) und gibt ihm erst am Ende
  den endgültigen Namen, bevor er `klingel/result` und den Verlauf veröffentlicht. Wird dasselbe Klingeln noch
  einmal verarbeitet (gleicher Zeitstempel), ersetzt der neue Ordner den alten, auch wenn der Name anders ist; im
  Verlauf steht es nur einmal.
- **Migration nach dem Update:** Beim Start benennt der Container alle alten Ordner `JJJJ-MM-TT_HH-MM-SS` anhand
  ihrer `meta.json` in `JJJJ-MM-TT_HH-MM-SS_<Name>` um und stellt `verlauf.json` auf die neuen Namen um, bevor er
  den Verlauf per MQTT veröffentlicht. Ordner ohne lesbare `meta.json` oder ohne Namen bleiben, wie sie sind;
  gibt es den Zielnamen schon, bleibt der alte Ordner ebenfalls unverändert (Warnung im Log). Das Log meldet
  „Migration: N Ordner … umbenannt“. Der Schritt ist wiederholbar und ändert beim zweiten Start nichts mehr.
- **Dashboards:** Wer Ordnernamen auswertet, sollte nur die ersten 19 Zeichen als Zeitstempel nehmen und alte
  Namen ohne Suffix weiter akzeptieren. Eine Dashboard-Galerie, die das Muster fest auf `JJJJ-MM-TT_HH-MM-SS`
  prüft, zuerst anpassen, dann den Container aktualisieren.

## Voraussetzungen

- Frigate (getestet mit 0.18) mit Aufzeichnung der Kamera, erreichbar per HTTP
- MQTT-Broker, der auch Home Assistant nutzt (z. B. Mosquitto), mit Benutzer
- Home Assistant mit MQTT-Integration
- Docker (z. B. Unraid)

## Installation (Docker)

Das Image `python:3.12-slim` genügt; `klingel.py` wird eingebunden. **Wichtig:** OpenCV 4.10 festhalten, Version 5
enthält die Gesichtserkennung (`CascadeClassifier`) nicht mehr.

```yaml
services:
  klingel:
    image: python:3.12-slim
    restart: unless-stopped
    command: >
      sh -c "pip install -q --no-cache-dir opencv-python-headless==4.10.0.84 numpy==2.2.6 paho-mqtt requests
      && exec python -u /app/klingel.py"
    volumes:
      - ./app:/app            # hier liegt klingel.py
      - ./fotos:/data         # hier landen die Fotos
    environment:
      TZ: Europe/Berlin
      MQTT_HOST: homeassistant.local
      MQTT_USER: klingel
      MQTT_PASS: "…"          # nicht ins Repository schreiben
      FRIGATE_URL: http://frigate:5000
      CAMERA: Reolink_Doorbell   # Kameraname in Frigate
```

Weitere Variablen (alle optional): `MQTT_PORT` (1883), `DELAY` (15 s), `KEEP_DAYS` (7), `SLOTS` (5, Zahl der Bild-
Entitäten), `LOCATION`, `OFFSETS` (feste Zeitpunkte relativ zum Klingeln, nur genutzt, wenn Frigate keine Person erkannt hat; Standard `-3,-2.5,…,4`), `DATA_DIR`.

## Home Assistant

Beispiel-Automationen (Auslösen, Benachrichtigung mit Foto) stehen in [`ha/automations.yaml`](ha/automations.yaml).

## Symbol für Unraid

`icon.png` ist das Symbol für die Docker-Übersicht (in der Container-Vorlage bei „Icon URL“ eintragen, die Adresse
muss vom Browser aus erreichbar sein).

## Hinweise

- Datenschutz: Das Programm legt Gesichtsbilder von Besuchern ab. Bitte nur dort einsetzen, wo das rechtlich in
  Ordnung ist, und die Aufbewahrungszeit passend wählen.
- Das Projekt ist ein privates Hobbyprojekt, ohne Gewähr (MIT-Lizenz).
