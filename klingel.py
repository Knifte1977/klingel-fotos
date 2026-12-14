#!/usr/bin/env python3
"""Klingel-Fotos: holt nach dem Klingeln Bilder in voller Aufloesung aus den
Frigate-Aufnahmen, waehlt das beste Gesichtsbild, schneidet zu, speichert alles
und meldet das Ergebnis per MQTT an Home Assistant.

MQTT-Themen:
  klingel/ring    <- Home Assistant: {"ts": <Unix-Zeit des Klingelns>}
  klingel/result  -> fertig: {"ts":..., "name":..., "zeit":..., "ordner":...}
  klingel/state, klingel/attributes, klingel/image/1..N  -> Verlauf (Discovery)
"""
import datetime as dt
import json
import logging
import os
import queue
import shutil
import threading
import time

import cv2
import numpy as np
import requests

FRIGATE = os.environ.get("FRIGATE_URL", "http://frigate:5000").rstrip("/")
CAMERA = os.environ.get("CAMERA", "Reolink_Doorbell")
DATA = os.environ.get("DATA_DIR", "/data")
DELAY = float(os.environ.get("DELAY", "15"))
KEEP_DAYS = int(os.environ.get("KEEP_DAYS", "7"))
SLOTS = int(os.environ.get("SLOTS", "5"))
LOCATION = os.environ.get("LOCATION", "Haustür")
OFFSETS = [float(x) for x in os.environ.get(
    "OFFSETS", "-3,-2.5,-2,-1.5,-1,-0.5,0,0.5,1,1.5,2,2.5,3,3.5,4").split(",")]
MQTT_HOST = os.environ.get("MQTT_HOST", "homeassistant.local")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_USER = os.environ.get("MQTT_USER", "")
MQTT_PASS = os.environ.get("MQTT_PASS", "")

log = logging.getLogger("klingel")

_face = cv2.CascadeClassifier(
    cv2.data.haarcascades + "haarcascade_frontalface_alt2.xml")
if _face.empty():
    raise SystemExit("Gesichts-Modell nicht gefunden: opencv-python-headless "
                     "(4.x) installieren")
_hog = cv2.HOGDescriptor()
_hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())


# ----------------------------------------------------------------- Bilder
def sharpness(gray):
    """Schaerfe als Varianz des Laplace-Filters, auf feste Groesse normiert."""
    g = cv2.resize(gray, (160, 160), interpolation=cv2.INTER_AREA)
    return float(cv2.Laplacian(g, cv2.CV_64F).var())


def detect_face(img):
    h, w = img.shape[:2]
    scale = 1280.0 / w if w > 1280 else 1.0
    small = cv2.resize(img, None, fx=scale, fy=scale) if scale != 1 else img
    gray = cv2.equalizeHist(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY))
    faces = _face.detectMultiScale(gray, 1.1, 5, minSize=(40, 40))
    if len(faces) == 0:
        return None
    x, y, fw, fh = max(faces, key=lambda f: f[2] * f[3])
    return tuple(int(v / scale) for v in (x, y, fw, fh))


def detect_person(img):
    h, w = img.shape[:2]
    scale = 800.0 / w
    small = cv2.resize(img, None, fx=scale, fy=scale)
    rects, _ = _hog.detectMultiScale(small, winStride=(8, 8),
                                     padding=(8, 8), scale=1.05)
    if len(rects) == 0:
        return None
    x, y, pw, ph = max(rects, key=lambda r: r[2] * r[3])
    return tuple(int(v / scale) for v in (x, y, pw, ph))


def clamp_box(x0, y0, x1, y1, w, h):
    return max(0, int(x0)), max(0, int(y0)), min(w, int(x1)), min(h, int(y1))


def analyse(img):
    """Liefert (score, crop_box, art) fuer ein Bild."""
    h, w = img.shape[:2]
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    face = detect_face(img)
    if face:
        x, y, fw, fh = face
        s = sharpness(gray[y:y + fh, x:x + fw])
        box = clamp_box(x - 0.8 * fw, y - 0.9 * fh, x + 1.8 * fw,
                        y + 2.8 * fh, w, h)
        return fw * (s ** 0.5), box, "gesicht"
    person = detect_person(img)
    if person:
        x, y, pw, ph = person
        head = gray[y:y + max(1, ph // 3), x:x + pw]
        s = sharpness(head) if head.size else 0.0
        box = clamp_box(x - 0.1 * pw, y - 0.05 * ph, x + 1.1 * pw,
                        y + 1.05 * ph, w, h)
        return 0.1 * pw * (s ** 0.5), box, "person"
    return 0.0, (0, 0, w, h), "nichts"


# ---------------------------------------------------------------- Frigate
def fetch_frame(ts):
    url = f"{FRIGATE}/api/{CAMERA}/recordings/{ts:.2f}/snapshot.jpg"
    try:
        r = requests.get(url, timeout=20)
    except requests.RequestException as e:
        log.warning("Bild %.2f: %s", ts, e)
        return None, None
    if r.status_code != 200:
        log.info("Bild %.2f: HTTP %s", ts, r.status_code)
        return None, None
    arr = np.frombuffer(r.content, np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    return img, r.content


def frigate_person(ts):
    """Fragt Frigates Personen-Ereignis rund um das Klingeln ab.

    Liefert (name, start, ende). Frigate erkennt Personen auch im Dunkeln (IR)
    zuverlaessig; start/ende sind None, wenn kein Ereignis gefunden wurde."""
    try:
        r = requests.get(f"{FRIGATE}/api/events", params={
            "cameras": CAMERA, "labels": "person",
            "after": ts - 15, "before": ts + 30, "limit": 10}, timeout=15)
        events = r.json()
    except (requests.RequestException, ValueError) as e:
        log.warning("Namenssuche: %s", e)
        return "Unbekannt", None, None
    name, start, end = "Unbekannt", None, None
    for e in events:
        sub = e.get("sub_label")
        if isinstance(sub, list):
            sub = sub[0] if sub else None
        s0 = e.get("start_time")
        s1 = e.get("end_time") or (s0 + 10 if s0 else None)
        if s0 is not None:
            start = s0 if start is None else min(start, s0)
            end = s1 if end is None else max(end, s1)
        if sub and name == "Unbekannt":
            name = str(sub)
    return name, start, end


# ---------------------------------------------------------------- Ablauf
def process_ring(ts, publisher, now=None):
    now = now or time.time()
    wait = ts + DELAY - now
    if wait > 0:
        log.info("Warte %.0f s auf die Aufnahme", wait)
        time.sleep(wait)

    frames = []  # (offset, img, raw)
    for off in OFFSETS:
        img, raw = fetch_frame(ts + off)
        if img is not None:
            frames.append((off, img, raw))
    if not frames:
        log.error("Keine Bilder fuer %s", ts)
        publisher.result({"ts": ts, "name": "Unbekannt", "fehler": "keine Bilder"})
        return None

    t = dt.datetime.fromtimestamp(ts)
    folder = os.path.join(DATA, t.strftime("%Y-%m-%d_%H-%M-%S"))
    os.makedirs(folder, exist_ok=True)

    # Erst alle Bilder bewerten. Welche Bilder abgelegt werden:
    # 1. Hat Frigate eine Person erkannt, gelten nur Bilder aus deren Zeitfenster
    #    (auch im Dunkeln, wo Gesichts-/Personenerkennung im Bild selbst
    #    leicht Fehlalarme an Tuer und Klingel meldet).
    # 2. Sonst: Bilder ohne Gesicht und ohne Person fliegen raus.
    # 3. Ist gar nichts erkannt, bleiben alle erhalten.
    person_name, p_start, p_end = frigate_person(ts)
    analysiert = [(i, off, img, raw) + analyse(img) for i, (off, img, raw) in enumerate(frames)]
    behalten = []
    if p_start is not None:
        behalten = [a for a in analysiert
                    if p_start - 1.0 <= ts + a[1] <= p_end + 0.5]
        log.info("Frigate-Person von %+.1f s bis %+.1f s", p_start - ts, p_end - ts)
    if not behalten:
        behalten = [a for a in analysiert if a[6] != "nichts"] or analysiert
    for i, off, _img, _raw, _score, _box, art in analysiert:
        if all(a[0] != i for a in behalten):
            log.info("%+.1f s: %s, Bild wird nicht abgelegt", off, art)

    scored = []
    for i, off, img, raw, score, box, art in behalten:
        full_name = f"voll_{i:02d}_{off:+.1f}s.jpg"
        with open(os.path.join(folder, full_name), "wb") as f:
            f.write(raw)
        x0, y0, x1, y1 = box
        crop = img[y0:y1, x0:x1]
        crop_name = f"ausschnitt_{i:02d}_{off:+.1f}s.jpg"
        cv2.imwrite(os.path.join(folder, crop_name), crop,
                    [cv2.IMWRITE_JPEG_QUALITY, 92])
        scored.append({"offset": off, "score": round(score, 1), "art": art,
                       "voll": full_name, "ausschnitt": crop_name})
        log.info("%+.1f s: %s, Wert %.1f", off, art, score)

    best = max(scored, key=lambda s: s["score"])
    if best["score"] <= 0:  # nichts erkannt: Bild bei -1 s nehmen
        best = min(scored, key=lambda s: abs(s["offset"] + 1.0))
        best["art"] = "unbestimmt"
    for name in ("voll", "ausschnitt"):
        shutil.copyfile(os.path.join(folder, best[name]),
                        os.path.join(folder, f"beste_{name}.jpg"))

    name = person_name
    meta = {"ts": ts, "zeit": t.isoformat(timespec="seconds"), "name": name,
            "ort": LOCATION, "bestes": best, "bilder": scored}
    with open(os.path.join(folder, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)

    publisher.add_history({"ts": ts, "zeit": meta["zeit"], "name": name,
                           "ort": LOCATION,
                           "ordner": os.path.basename(folder)})
    publisher.result({"ts": ts, "name": name, "zeit": meta["zeit"],
                      "ort": LOCATION, "ordner": os.path.basename(folder),
                      "art": best["art"]})
    cleanup()
    return meta


def cleanup():
    limit = time.time() - KEEP_DAYS * 86400
    for entry in os.scandir(DATA):
        if entry.is_dir() and entry.stat().st_mtime < limit:
            log.info("Loesche %s", entry.name)
            shutil.rmtree(entry.path, ignore_errors=True)


# ------------------------------------------------------------------- MQTT
class Publisher:
    def __init__(self, client):
        self.c = client
        self.hist_file = os.path.join(DATA, "verlauf.json")
        try:
            with open(self.hist_file, encoding="utf-8") as f:
                self.history = json.load(f)
        except (OSError, ValueError):
            self.history = []

    def discovery(self):
        dev = {"identifiers": ["klingel_fotos"], "name": "Klingel Fotos"}
        for i in range(1, SLOTS + 1):
            self.c.publish(f"homeassistant/image/klingel_{i}/config", json.dumps({
                "name": f"Klingel Foto {i}", "unique_id": f"klingel_foto_{i}",
                "default_entity_id": f"image.klingel_foto_{i}",
                "image_topic": f"klingel/image/{i}",
                "content_type": "image/jpeg", "device": dev}), retain=True)
        self.c.publish("homeassistant/sensor/klingel_verlauf/config", json.dumps({
            "name": "Klingel Verlauf", "unique_id": "klingel_verlauf",
            "default_entity_id": "sensor.klingel_verlauf",
            "state_topic": "klingel/state",
            "json_attributes_topic": "klingel/attributes",
            "icon": "mdi:doorbell", "device": dev}), retain=True)

    def add_history(self, entry):
        self.history = ([entry] + self.history)[:max(SLOTS, 20)]
        with open(self.hist_file, "w", encoding="utf-8") as f:
            json.dump(self.history, f, ensure_ascii=False)
        self.publish_history()

    def publish_history(self):
        events = []
        for i, e in enumerate(self.history[:SLOTS], start=1):
            events.append({"slot": i, "zeit": e["zeit"], "name": e["name"],
                           "ort": e.get("ort", LOCATION),
                           "ordner": e["ordner"]})
            path = os.path.join(DATA, e["ordner"], "beste_ausschnitt.jpg")
            img = cv2.imread(path)
            if img is None:
                continue
            h, w = img.shape[:2]
            s = 1200.0 / max(h, w)
            if s < 1:
                img = cv2.resize(img, None, fx=s, fy=s,
                                 interpolation=cv2.INTER_AREA)
            ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 88])
            if ok:
                self.c.publish(f"klingel/image/{i}", buf.tobytes(), retain=True)
        state = events[0]["zeit"] if events else "unknown"
        self.c.publish("klingel/state", state, retain=True)
        self.c.publish("klingel/attributes",
                       json.dumps({"events": events}, ensure_ascii=False),
                       retain=True)

    def result(self, payload):
        self.c.publish("klingel/result",
                       json.dumps(payload, ensure_ascii=False))


def main():
    import paho.mqtt.client as mqtt
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    os.makedirs(DATA, exist_ok=True)
    try:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    except AttributeError:
        client = mqtt.Client()
    if MQTT_USER:
        client.username_pw_set(MQTT_USER, MQTT_PASS)
    pub = Publisher(client)
    jobs = queue.Queue()
    last = {"ts": 0.0}

    def on_connect(c, _u, _f, rc, *_):
        if getattr(rc, "is_failure", False) or (isinstance(rc, int) and rc != 0):
            log.error("MQTT-Anmeldung abgelehnt: %s (Benutzer/Passwort pruefen)", rc)
            return
        log.info("MQTT verbunden")
        c.subscribe("klingel/ring")
        pub.discovery()
        pub.publish_history()

    def on_message(c, _u, msg):
        try:
            ts = float(json.loads(msg.payload)["ts"])
        except (ValueError, KeyError, TypeError):
            log.warning("Ungueltige Nachricht: %r", msg.payload)
            return
        if abs(ts - last["ts"]) < 20:
            log.info("Doppeltes Klingeln ignoriert")
            return
        last["ts"] = ts
        jobs.put(ts)

    client.on_connect = on_connect
    client.on_message = on_message
    client.connect(MQTT_HOST, MQTT_PORT, 60)
    client.loop_start()
    cleanup()
    while True:
        ts = jobs.get()
        try:
            process_ring(ts, pub)
        except Exception:  # Dienst soll weiterlaufen
            log.exception("Fehler bei %s", ts)


if __name__ == "__main__":
    main()
