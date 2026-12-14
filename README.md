# Klingel-Fotos

<img src="icon.png" width="96" align="right" alt="Symbol">

Kleiner Docker-Container, der nach dem Klingeln das **beste Foto des Besuchers** aus den
[Frigate](https://frigate.video)-Aufnahmen holt, in voller Auflösung ablegt und an
[Home Assistant](https://www.home-assistant.io) meldet – zum Beispiel für eine iPhone-/Android-Benachrichtigung
mit Foto und einen Klingel-Verlauf im Dashboard.

## Was es macht

1. Home Assistant meldet das Klingeln per MQTT (`klingel/ring`, `{"ts": <Unix-Zeit>}`).
2. Der Container wartet 15 s (bis Frigate die Aufnahme geschrieben hat) und holt Bilder von **−3 bis +4 s**
   um das Klingeln (Abstand 0,5 s) in voller Auflösung aus den Frigate-Aufnahmen.
3. Welche Bilder gelten: Hat Frigate eine Person erkannt, nur Bilder aus deren Zeitfenster (funktioniert auch
   nachts im Infrarotbild). Sonst Bilder mit erkanntem Gesicht oder Person; findet sich gar nichts, bleiben alle.
4. Bewertung pro Bild: Gesichtsgröße × Schärfe (OpenCV), das beste wird als „beste_*.jpg“ markiert und zugeschnitten.
5. Alles landet in `/data/<Datum_Uhrzeit>/` (Voll- und Ausschnittbilder, `meta.json`); Aufbewahrung 7 Tage.
6. Der Name kommt aus Frigates Gesichtserkennung (sonst „Unbekannt“).
7. Ausgabe per MQTT: `klingel/result` und per MQTT-Discovery `image.klingel_foto_1…5` sowie
   `sensor.klingel_verlauf` (Attribut `events`) für Dashboards.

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
Entitäten), `LOCATION`, `OFFSETS` (Zeitpunkte relativ zum Klingeln, Standard `-3,-2.5,…,4`), `DATA_DIR`.

## Home Assistant

Beispiel-Automationen (Auslösen, Benachrichtigung mit Foto) stehen in [`ha/automations.yaml`](ha/automations.yaml).

## Symbol für Unraid

`icon.png` ist das Symbol für die Docker-Übersicht (in der Container-Vorlage bei „Icon URL“ eintragen, die Adresse
muss vom Browser aus erreichbar sein).

## Hinweise

- Datenschutz: Das Programm legt Gesichtsbilder von Besuchern ab. Bitte nur dort einsetzen, wo das rechtlich in
  Ordnung ist, und die Aufbewahrungszeit passend wählen.
- Das Projekt ist ein privates Hobbyprojekt, ohne Gewähr (MIT-Lizenz).
