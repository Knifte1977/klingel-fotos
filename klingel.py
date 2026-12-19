#!/usr/bin/env python3
"""Klingel-Fotos: holt nach dem Klingeln Bilder in voller Aufloesung aus den
Frigate-Aufnahmen, waehlt das beste Gesichtsbild (sonst Frigates eigenes
Personenfoto), schneidet zu, speichert alles und meldet das Ergebnis per MQTT
an Home Assistant. Das Zeitfenster der Bilder richtet sich nach Frigates
Personen-Ereignis.

MQTT-Themen:
  klingel/ring    <- Home Assistant: {"ts": <Unix-Zeit des Klingelns>}
  klingel/result  -> fertig: {"ts":..., "name":..., "zeit":..., "ordner":...}
  klingel/state, klingel/attributes, klingel/image/1..N  -> Verlauf (Discovery)

Ablage: je Klingeln ein Ordner "JJJJ-MM-TT_HH-MM-SS_<Name>" in DATA_DIR (Name
gesaeubert, siehe name_fuer_ordner). Aeltere Ordner ohne Namen werden beim
Start anhand ihrer meta.json umbenannt (migriere_ordner).
"""
import datetime as dt
import json
import math
import logging
import os
import queue
import re
import shutil
import threading
import time
import unicodedata

import cv2
import numpy as np
import requests

FRIGATE = os.environ.get("FRIGATE_URL", "http://frigate:5000").rstrip("/")
CAMERA = os.environ.get("CAMERA", "Reolink_Doorbell")
DATA = os.environ.get("DATA_DIR", "/data")
DELAY = float(os.environ.get("DELAY", "15"))
KEEP_DAYS = int(os.environ.get("KEEP_DAYS", "7"))
SLOTS = int(os.environ.get("SLOTS", "5"))
MAX_GEHOLT = 24      # hoechstens so viele Bilder aus Frigate holen
MAX_ABGELEGT = 15    # hoechstens so viele Bilder (voll + Ausschnitt) ablegen
SCHRITT = 0.5        # Abstand der Bilder im Frigate-Zeitfenster (Sekunden)
VORLAUF = 8.0        # Fenster beginnt hoechstens so viele Sekunden vor dem Klingeln
NACHLAUF = 5.0       # und endet hoechstens so viele Sekunden danach
KLEIN_BREITE = 480   # Breite des verkleinerten Gesamtbilds als Ausschnitt
LOCATION = os.environ.get("LOCATION", "Haustür")
OFFSETS = [float(x) for x in os.environ.get(
    "OFFSETS", "-3,-2.5,-2,-1.5,-1,-0.5,0,0.5,1,1.5,2,2.5,3,3.5,4").split(",")]
MQTT_HOST = os.environ.get("MQTT_HOST", "homeassistant.local")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_USER = os.environ.get("MQTT_USER", "")
MQTT_PASS = os.environ.get("MQTT_PASS", "")

log = logging.getLogger("klingel")

# Ereignis-Ordner: Zeitschluessel (erste 19 Zeichen), optional "_<Name>"
ORDNER_RE = re.compile(r"^(\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d)(?:_(.+))?$")
ALT_RE = re.compile(r"^\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d$")  # alt, ohne Namen
NAME_MAX = 30        # hoechstens so viele Zeichen Name im Ordnernamen
TEMP_PRAEFIX = ".neu_"  # Ordner in Arbeit (versteckt, HA zeigt ihn nicht)

_face = cv2.CascadeClassifier(
    cv2.data.haarcascades + "haarcascade_frontalface_alt2.xml")
if _face.empty():
    raise SystemExit("Gesichts-Modell nicht gefunden: opencv-python-headless "
                     "(4.x) installieren")
# Profil-Gesichter sind optional: fehlt die Datei, wird nur frontal gesucht.
_profil = cv2.CascadeClassifier(
    cv2.data.haarcascades + "haarcascade_profileface.xml")
if _profil.empty():
    _profil = None


# ----------------------------------------------------------------- Bilder
def sharpness(gray):
    """Schaerfe als Varianz des Laplace-Filters, auf feste Groesse normiert."""
    g = cv2.resize(gray, (160, 160), interpolation=cv2.INTER_AREA)
    return float(cv2.Laplacian(g, cv2.CV_64F).var())


def detect_face(img):
    """Sucht Gesichter frontal und im Profil (auch am gespiegelten Bild).
    Liefert das groesste Gesicht als (x, y, breite, hoehe) oder None."""
    h, w = img.shape[:2]
    scale = 1280.0 / w if w > 1280 else 1.0
    small = cv2.resize(img, None, fx=scale, fy=scale) if scale != 1 else img
    gray = cv2.equalizeHist(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY))
    sw = gray.shape[1]
    kandidaten = [tuple(f) for f in
                  _face.detectMultiScale(gray, 1.1, 5, minSize=(40, 40))]
    if _profil is not None:
        for f in _profil.detectMultiScale(gray, 1.1, 5, minSize=(40, 40)):
            kandidaten.append(tuple(f))
        # Profil schaut im Modell nach einer Seite: gespiegelt die andere
        for x, y, fw, fh in _profil.detectMultiScale(
                cv2.flip(gray, 1), 1.1, 5, minSize=(40, 40)):
            kandidaten.append((sw - x - fw, y, fw, fh))
    if not kandidaten:
        return None
    x, y, fw, fh = max(kandidaten, key=lambda f: f[2] * f[3])
    return tuple(int(v / scale) for v in (x, y, fw, fh))


def clamp_box(x0, y0, x1, y1, w, h):
    return max(0, int(x0)), max(0, int(y0)), min(w, int(x1)), min(h, int(y1))


def analyse(img):
    """Liefert (score, crop_box, art) fuer ein Bild. art ist "gesicht" oder
    "nichts" (kein Gesicht gefunden, Zuschnitt = ganzes Bild)."""
    h, w = img.shape[:2]
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    face = detect_face(img)
    if face:
        x, y, fw, fh = face
        s = sharpness(gray[y:y + fh, x:x + fw])
        box = clamp_box(x - 0.8 * fw, y - 0.9 * fh, x + 1.8 * fw,
                        y + 2.8 * fh, w, h)
        return fw * (s ** 0.5), box, "gesicht"
    return 0.0, (0, 0, w, h), "nichts"


def verkleinern(img, breite=KLEIN_BREITE):
    """Verkleinert auf die gegebene Breite (nie vergroessern)."""
    h, w = img.shape[:2]
    if w <= breite:
        return img
    f = breite / w
    return cv2.resize(img, (breite, max(1, int(h * f))),
                      interpolation=cv2.INTER_AREA)


# ---------------------------------------------------------------- Frigate
MAX_ANTWORT = 25 * 1024 * 1024  # groessere Bildantworten werden verworfen
SUCHE_VOR = 180.0    # Ereignisse abfragen, die bis zu so viele Sekunden vor dem Klingeln begannen
SUCHE_NACH = 30.0    # ... und bis so viele Sekunden danach
RELEVANT_VOR = 12.0  # relevant ist, wer sich mit [Klingeln-12 s, Klingeln+6 s] ueberschneidet
RELEVANT_NACH = 6.0


def decode_antwort(r, was):
    """Dekodiert eine Bildantwort. Liefert (img, raw) oder (None, None) bei
    leerer, zu grosser oder ungueltiger Antwort."""
    raw = r.content
    if not raw:
        log.info("%s: leere Antwort", was)
        return None, None
    if len(raw) > MAX_ANTWORT:
        log.info("%s: Antwort zu gross (%d Byte)", was, len(raw))
        return None, None
    try:
        img = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
    except cv2.error as e:
        log.info("%s: Bild nicht lesbar (%s)", was, e)
        return None, None
    if img is None or img.size == 0:
        log.info("%s: kein gueltiges Bild", was)
        return None, None
    return img, raw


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
    return decode_antwort(r, "Bild %.2f" % ts)


def _zahl(wert):
    """Wandelt in float um; None bei fehlendem oder ungueltigem Wert
    (auch NaN und unendlich, z. B. "nan"/"inf")."""
    if wert is None or isinstance(wert, bool):
        return None
    try:
        z = float(wert)
    except (TypeError, ValueError, OverflowError):
        return None
    return z if math.isfinite(z) else None


def _sub_label(e):
    """Name und Score aus Frigates sub_label. Formate: "Name", ["Name", score],
    {"name": "Name", "score": ...}. Liefert (name, score) oder (None, None)."""
    sub = e.get("sub_label")
    score = None
    if isinstance(sub, (list, tuple)):
        score = _zahl(sub[1]) if len(sub) > 1 else None
        sub = sub[0] if sub else None
    elif isinstance(sub, dict):
        score = _zahl(sub.get("score"))
        sub = sub.get("name")
    if score is None:
        score = _zahl((e.get("data") or {}).get("sub_label_score")) \
            if isinstance(e.get("data"), dict) else None
    if not isinstance(sub, str):
        return None, None
    sub = sub.strip()
    if not sub or sub.lower() in ("none", "null", "unknown", "unbekannt"):
        return None, None
    return sub, score


def frigate_person(ts):
    """Fragt Frigates Personen-Ereignisse rund um das Klingeln ab.

    Frigates Parameter "after" filtert nach dem Beginn des Ereignisses. Ein
    Besucher, der schon laenger vor der Tuer steht, begann aber oft deutlich
    vor dem Klingeln. Deshalb wird weit gefasst abgefragt (SUCHE_VOR/NACH) und
    danach selbst gefiltert: relevant sind Ereignisse, die sich mit
    [ts-RELEVANT_VOR, ts+RELEVANT_NACH] ueberschneiden. Laufende Ereignisse
    (ohne end_time) gelten bis ts+SUCHE_NACH.

    Liefert (name, start, ende, ereignis_id, top_score). start/ende umfassen
    alle relevanten Ereignisse; id und top_score gehoeren zum relevanten
    Ereignis mit dem hoechsten top_score. Ohne relevantes Ereignis sind
    start/ende/id/top_score None."""
    try:
        r = requests.get(f"{FRIGATE}/api/events", params={
            "cameras": CAMERA, "labels": "person",
            "after": ts - SUCHE_VOR, "before": ts + SUCHE_NACH, "limit": 50},
            timeout=15)
        if r.status_code != 200:
            log.warning("Namenssuche: HTTP %s", r.status_code)
            return "Unbekannt", None, None, None, None
        events = r.json()
    except (requests.RequestException, ValueError) as e:
        log.warning("Namenssuche: %s", e)
        return "Unbekannt", None, None, None, None
    if not isinstance(events, list):
        log.warning("Namenssuche: unerwartete Antwort von Frigate")
        return "Unbekannt", None, None, None, None
    start = end = None
    best_id = best_top = None
    namen = []  # (name, score, top_score, reihenfolge)
    anzahl = 0  # relevante Ereignisse
    for e in events:
        if not isinstance(e, dict):
            continue
        s0 = _zahl(e.get("start_time"))
        if s0 is None:
            continue  # ohne Beginn nicht zeitlich einzuordnen
        s1 = _zahl(e.get("end_time"))
        laeuft = s1 is None
        if laeuft:
            s1 = ts + SUCHE_NACH
        if s0 > ts + RELEVANT_NACH or s1 < ts - RELEVANT_VOR:
            continue  # anderer Besucher (vorher) oder erst spaeter
        sub, sub_score = _sub_label(e)
        top = _zahl((e.get("data") or {}).get("top_score")
                    if isinstance(e.get("data"), dict) else None)
        if top is None:
            top = _zahl(e.get("top_score"))
        log.info("Frigate-Ereignis %s: %+.1f s bis %s, Name %s, top_score %s",
                 str(e.get("id") or "?")[:20], s0 - ts,
                 "laeuft" if laeuft else "%+.1f s" % (s1 - ts),
                 sub or "-", "%.2f" % top if top is not None else "-")
        anzahl += 1
        start = s0 if start is None else min(start, s0)
        end = s1 if end is None else max(end, s1)
        if sub:
            namen.append((sub, sub_score, top, len(namen)))
        if e.get("id") and (best_id is None or (top or 0) > (best_top or 0)):
            best_id, best_top = e["id"], top
    name = "Unbekannt"
    if namen:
        # 1. hoechster Score des Namens, 2. hoechster top_score, 3. der erste
        mit_score = [n for n in namen if n[1] is not None]
        if mit_score:
            name = max(mit_score, key=lambda n: (n[1], -n[3]))[0]
        else:
            mit_top = [n for n in namen if n[2] is not None]
            name = (max(mit_top, key=lambda n: (n[2], -n[3])) if mit_top
                    else namen[0])[0]
    kandidaten = sorted({n[0] for n in namen})
    log.info("Namenssuche: %d relevante(s) Ereignis(se), gewaehlter Name %s%s",
             anzahl, name, " (Kandidaten: %s)" % ", ".join(kandidaten)
             if len(kandidaten) > 1 else "")
    return name, start, end, best_id, best_top


def fetch_event_crop(event_id):
    """Frigates zugeschnittenes Personenfoto des Ereignisses.
    Liefert (img, raw) oder (None, None), wenn es nicht abrufbar ist."""
    url = f"{FRIGATE}/api/events/{event_id}/snapshot.jpg"
    try:
        r = requests.get(url, params={"crop": 1, "quality": 95}, timeout=20)
    except requests.RequestException as e:
        log.warning("Frigate-Personenfoto: %s", e)
        return None, None
    if r.status_code != 200:
        log.info("Frigate-Personenfoto: HTTP %s", r.status_code)
        return None, None
    return decode_antwort(r, "Frigate-Personenfoto")


def fenster_offsets(ts, p_start, p_end):
    """Zeitpunkte (Sekunden relativ zur Klingelzeit) der zu holenden Bilder.
    Mit Frigate-Ereignis: von max(Start-0,5; Klingeln-8 s) bis
    min(Ende+0,5; Klingeln+5 s). Ohne Ereignis oder bei leerem Fenster:
    die festen OFFSETS. Hoechstens MAX_GEHOLT Bilder.
    Liefert (offsets, im_fenster); im_fenster ist False bei festen OFFSETS."""
    if p_start is None or p_end is None:
        return list(OFFSETS)[:MAX_GEHOLT], False
    lo = max(p_start - 0.5, ts - VORLAUF) - ts
    hi = min(p_end + 0.5, ts + NACHLAUF) - ts
    if hi < lo:
        log.info("Frigate-Person liegt ausserhalb von -%.0f...+%.0f s, "
                 "feste Zeitpunkte", VORLAUF, NACHLAUF)
        return list(OFFSETS)[:MAX_GEHOLT], False
    n = int((hi - lo) / SCHRITT + 1e-9) + 1
    offs = [lo + k * SCHRITT for k in range(n)]
    if n > MAX_GEHOLT:  # gleichmaessig ausduennen
        idx = np.linspace(0, n - 1, MAX_GEHOLT).round().astype(int)
        offs = [offs[i] for i in idx]
    return [round(o, 2) + 0.0 for o in offs], True


def ausduennen(eintraege, bestes, maximum=MAX_ABGELEGT):
    """Waehlt hoechstens `maximum` Eintraege (chronologisch sortiert).
    Das beste und Gesichtsbilder bleiben; der Rest wird gleichmaessig verteilt."""
    if len(eintraege) <= maximum:
        return list(eintraege)
    muss = [e for e in eintraege if e is bestes]
    gesichter = sorted((e for e in eintraege
                        if e["art"] == "gesicht" and e is not bestes),
                       key=lambda e: -e["score"])
    muss += gesichter[:max(0, maximum - len(muss))]
    frei = maximum - len(muss)
    rest = [e for e in eintraege if all(e is not m for m in muss)]
    if frei > 0 and rest:
        idx = np.linspace(0, len(rest) - 1, min(frei, len(rest)))
        muss += [rest[i] for i in sorted(set(idx.round().astype(int)))]
    return [e for e in eintraege if any(e is m for m in muss)]


# ----------------------------------------------------------------- Ordner
def name_fuer_ordner(name):
    """Name fuer den Ordnernamen: Buchstaben (auch Umlaute/ß), Ziffern und "-"
    bleiben, alles andere (Leerzeichen, "_", Satz- und HTML-Zeichen) wird "-";
    mehrere "-" werden zu einem, "-" am Rand entfaellt, hoechstens NAME_MAX
    Zeichen. "_" ist der Trenner zum Zeitstempel und kommt nie im Namen vor.
    Liefert "" bei fehlendem Namen."""
    if not isinstance(name, str):
        return ""
    name = unicodedata.normalize("NFC", name)
    s = "".join(c if c.isalpha() or c in "0123456789-" else "-" for c in name)
    s = re.sub(r"-{2,}", "-", s).strip("-")
    return s[:NAME_MAX].strip("-")


def ordner_fuer(zeitschluessel, name):
    """"JJJJ-MM-TT_HH-MM-SS" + "_<Name>" (ohne Suffix, wenn der Name leer ist)."""
    n = name_fuer_ordner(name)
    return f"{zeitschluessel}_{n}" if n else zeitschluessel


def zeitschluessel(ordner):
    """Die ersten 19 Zeichen (JJJJ-MM-TT_HH-MM-SS) eines Ereignis-Ordners, sonst None."""
    m = ORDNER_RE.match(ordner) if isinstance(ordner, str) else None
    return m.group(1) if m else None


def ereignis_ordner():
    """Alle Ereignis-Ordner in DATA (alt und neu) als Liste von Namen."""
    try:
        return [e.name for e in os.scandir(DATA)
                if zeitschluessel(e.name) and e.is_dir(follow_symlinks=False)]
    except OSError as err:
        log.warning("Datenordner nicht lesbar: %s", err)
        return []


def finde_ordner(ordner):
    """Vorhandener Ordner zu einem (evtl. alten) Namen: der exakte Name, sonst
    ein Ordner mit gleichem Zeitschluessel. None, wenn keiner existiert."""
    if not isinstance(ordner, str) or not ordner:
        return None
    if os.path.isdir(os.path.join(DATA, ordner)):
        return ordner
    key = zeitschluessel(ordner)
    if not key:
        return None
    treffer = sorted(n for n in ereignis_ordner() if zeitschluessel(n) == key)
    return treffer[-1] if treffer else None


def ordner_einsetzen(tmp, ordner):
    """Macht den fertig gefuellten Arbeitsordner `tmp` zu DATA/<ordner>.
    Vorhandene Ordner mit gleichem Zeitschluessel (dasselbe Klingeln erneut
    verarbeitet, ggf. mit anderem oder ohne Namen) werden ersetzt."""
    key = zeitschluessel(ordner)
    for n in ereignis_ordner():
        if zeitschluessel(n) == key:
            log.info("Ersetze vorhandenen Ordner %s", n)
            try:
                shutil.rmtree(os.path.join(DATA, n))
            except OSError as err:
                log.warning("Ordner %s nicht loeschbar: %s", n, err)
    os.rename(tmp, os.path.join(DATA, ordner))


def migriere_ordner():
    """Benennt alte Ordner "JJJJ-MM-TT_HH-MM-SS" in "..._<Name>" um (Name aus
    meta.json). Ohne lesbaren Namen bleibt der Ordner, wie er ist. Ist der
    Zielname schon vergeben, bleibt der alte Ordner ebenfalls unveraendert.
    Entfernt ausserdem liegengebliebene Arbeitsordner. Liefert die Anzahl
    umbenannter Ordner; wirft nie."""
    umbenannt = 0
    try:
        eintraege = list(os.scandir(DATA))
    except OSError as err:
        log.warning("Migration: Datenordner nicht lesbar: %s", err)
        return 0
    for e in eintraege:
        try:
            if not e.is_dir(follow_symlinks=False):
                continue
            if e.name.startswith(TEMP_PRAEFIX):
                log.info("Entferne unfertigen Ordner %s", e.name)
                shutil.rmtree(e.path, ignore_errors=True)
                continue
            if not ALT_RE.match(e.name):
                continue
            with open(os.path.join(e.path, "meta.json"), encoding="utf-8") as f:
                meta = json.load(f)
            neu = ordner_fuer(e.name, meta.get("name") if isinstance(meta, dict) else None)
            if neu == e.name:
                continue  # kein Name
            ziel = os.path.join(DATA, neu)
            if os.path.exists(ziel):
                log.warning("Migration: %s nicht umbenannt, %s gibt es schon", e.name, neu)
                continue
            os.rename(e.path, ziel)
            umbenannt += 1
        except FileNotFoundError:
            continue  # ohne meta.json: Ordner bleibt
        except (OSError, ValueError) as err:
            log.warning("Migration: %s uebersprungen (%s)", e.name, err)
        except Exception:  # nie abstuerzen
            log.exception("Migration: %s uebersprungen", e.name)
    log.info("Migration: %d Ordner auf Namen im Ordnernamen umbenannt", umbenannt)
    return umbenannt


def verlauf_umstellen(datei):
    """Stellt das Feld "ordner" in verlauf.json auf die vorhandenen Ordner um
    (z. B. nach der Migration alt -> mit Namen). Liefert die Zahl der
    geaenderten Eintraege; wirft nie."""
    try:
        with open(datei, encoding="utf-8") as f:
            verlauf = json.load(f)
    except FileNotFoundError:
        return 0
    except (OSError, ValueError) as err:
        log.warning("verlauf.json nicht lesbar: %s", err)
        return 0
    if not isinstance(verlauf, list):
        return 0
    geaendert = 0
    for e in verlauf:
        if not isinstance(e, dict):
            continue
        vorhanden = finde_ordner(e.get("ordner"))
        if vorhanden and vorhanden != e.get("ordner"):
            e["ordner"] = vorhanden
            geaendert += 1
    if geaendert:
        try:
            tmp = datei + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(verlauf, f, ensure_ascii=False)
            os.replace(tmp, datei)
        except OSError as err:
            log.warning("verlauf.json nicht schreibbar: %s", err)
            return 0
        log.info("verlauf.json: %d Eintraege auf neue Ordnernamen umgestellt", geaendert)
    return geaendert


# ---------------------------------------------------------------- Ablauf
def process_ring(ts, publisher, now=None):
    now = now or time.time()
    wait = ts + DELAY - now
    if wait > 0:
        log.info("Warte %.0f s auf die Aufnahme", wait)
        time.sleep(wait)

    # Frigates Personen-Ereignis bestimmt das Zeitfenster der Bilder.
    person_name, p_start, p_end, ev_id, ev_score = frigate_person(ts)
    offsets, im_fenster = fenster_offsets(ts, p_start, p_end)
    if not im_fenster:
        # Ereignis passt nicht zur Klingelzeit: nicht dessen Foto verwenden
        ev_id = None
    if p_start is not None:
        log.info("Frigate-Person von %+.1f s bis %+.1f s, Fenster %+.1f s bis "
                 "%+.1f s (%d Zeitpunkte)", p_start - ts, p_end - ts,
                 offsets[0], offsets[-1], len(offsets))
    else:
        log.info("Kein Frigate-Personen-Ereignis, feste Zeitpunkte %+.1f s "
                 "bis %+.1f s (%d)", offsets[0], offsets[-1], len(offsets))

    # Bilder holen und auf Gesichter pruefen (chronologisch)
    frames = []  # Eintraege mit Bild, Rohdaten, Wert, Zuschnitt, Art
    for off in offsets:
        img, raw = fetch_frame(ts + off)
        if img is None:
            continue
        score, box, art = analyse(img)
        if art == "gesicht":
            log.info("%+.1f s: gesicht, Wert %.1f", off, score)
        else:
            log.info("%+.1f s: kein Gesicht", off)
        frames.append({"offset": off, "img": img, "raw": raw, "score": score,
                       "box": box, "art": art,
                       "schaerfe": sharpness(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY))})
    if not frames:
        log.error("Keine Bilder fuer %s", ts)
        publisher.result({"ts": ts, "name": "Unbekannt", "fehler": "keine Bilder"})
        return None

    # Beste Aufnahme: 1. Gesicht, 2. Frigates Personenfoto, 3. Vollbild
    gesichter = [f for f in frames if f["art"] == "gesicht"]
    best_frame = None       # Bild aus dem Fenster, das als beste dient
    frigate_img = frigate_raw = None
    if gesichter:
        best_frame = max(gesichter, key=lambda f: f["score"])
        quelle = "gesicht"
    else:
        if ev_id:
            frigate_img, frigate_raw = fetch_event_crop(ev_id)
        if frigate_img is not None:
            quelle = "frigate"
        else:
            # schaerfstes Bild unter den der Klingelzeit naechsten
            nah = sorted(frames, key=lambda f: abs(f["offset"]))[:5]
            best_frame = max(nah, key=lambda f: f["schaerfe"])
            quelle = "vollbild"
    log.info("Beste Aufnahme: Quelle %s%s", quelle,
             f" ({best_frame['offset']:+.1f} s)" if best_frame else "")

    # Welche Bilder abgelegt werden: hoechstens MAX_ABGELEGT
    behalten = ausduennen(frames, best_frame)
    if len(behalten) < len(frames):
        log.info("%d von %d Bildern abgelegt", len(behalten), len(frames))

    # Der Name steht schon fest: Ordner gleich mit Namen anlegen. Geschrieben
    # wird in einen versteckten Arbeitsordner, der erst am Ende (vor dem
    # Veroeffentlichen) den endgueltigen Namen bekommt.
    t = dt.datetime.fromtimestamp(ts)
    ordner = ordner_fuer(t.strftime("%Y-%m-%d_%H-%M-%S"), person_name)
    folder = os.path.join(DATA, TEMP_PRAEFIX + ordner)
    shutil.rmtree(folder, ignore_errors=True)
    os.makedirs(folder)

    scored = []
    for i, f in enumerate(behalten):
        off = f["offset"]
        off_name = round(off, 1) + 0.0  # kein "-0.0" im Dateinamen
        full_name = f"voll_{i:02d}_{off_name:+.1f}s.jpg"
        crop_name = f"ausschnitt_{i:02d}_{off_name:+.1f}s.jpg"
        with open(os.path.join(folder, full_name), "wb") as fh:
            fh.write(f["raw"])
        if f["art"] == "gesicht":
            x0, y0, x1, y1 = f["box"]
            crop = f["img"][y0:y1, x0:x1]
        else:
            crop = verkleinern(f["img"])
        cv2.imwrite(os.path.join(folder, crop_name), crop,
                    [cv2.IMWRITE_JPEG_QUALITY, 92])
        eintrag = {"offset": off, "score": round(f["score"], 1),
                   "art": f["art"], "voll": full_name,
                   "ausschnitt": crop_name}
        scored.append(eintrag)
        f["eintrag"] = eintrag

    if best_frame is not None:
        e = best_frame["eintrag"]
        best = dict(e)
        best["quelle"] = quelle
        if quelle == "vollbild":
            best["art"] = "unbestimmt"
        for name in ("voll", "ausschnitt"):
            shutil.copyfile(os.path.join(folder, e[name]),
                            os.path.join(folder, f"beste_{name}.jpg"))
    else:
        # Frigates zugeschnittenes Personenfoto
        with open(os.path.join(folder, "beste_voll.jpg"), "wb") as fh:
            fh.write(frigate_raw)
        h, w = frigate_img.shape[:2]
        kl = frigate_img
        if max(h, w) > 1200:
            k = 1200.0 / max(h, w)
            kl = cv2.resize(frigate_img, None, fx=k, fy=k,
                            interpolation=cv2.INTER_AREA)
        cv2.imwrite(os.path.join(folder, "beste_ausschnitt.jpg"), kl,
                    [cv2.IMWRITE_JPEG_QUALITY, 92])
        best = {"offset": None, "score": round(ev_score or 0.0, 1),
                "art": "person", "voll": "beste_voll.jpg",
                "ausschnitt": "beste_ausschnitt.jpg", "quelle": "frigate"}

    name = person_name
    meta = {"ts": ts, "zeit": t.isoformat(timespec="seconds"), "name": name,
            "ort": LOCATION, "ordner": ordner, "bestes": best, "bilder": scored}
    with open(os.path.join(folder, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    ordner_einsetzen(folder, ordner)

    publisher.add_history({"ts": ts, "zeit": meta["zeit"], "name": name,
                           "ort": LOCATION, "ordner": ordner})
    publisher.result({"ts": ts, "name": name, "zeit": meta["zeit"],
                      "ort": LOCATION, "ordner": ordner,
                      "art": best["art"]})
    cleanup()
    return meta


def cleanup():
    """Loescht Ordner, die laenger als KEEP_DAYS nicht geaendert wurden (nach
    Aenderungszeit, nicht nach dem Namen: alte und neue Ordnernamen gleich).
    Umbenennen (Migration) aendert die Aenderungszeit eines Ordners nicht."""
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
        # dasselbe Klingeln (gleicher Zeitschluessel) nur einmal im Verlauf
        key = zeitschluessel(entry.get("ordner"))
        rest = [e for e in self.history
                if not (key and isinstance(e, dict)
                        and zeitschluessel(e.get("ordner")) == key)]
        self.history = ([entry] + rest)[:max(SLOTS, 20)]
        with open(self.hist_file, "w", encoding="utf-8") as f:
            json.dump(self.history, f, ensure_ascii=False)
        self.publish_history()

    def publish_history(self):
        events = []
        for i, e in enumerate(self.history[:SLOTS], start=1):
            # alter Name ohne Suffix -> vorhandener Ordner mit gleichem Zeitschluessel
            ordner = finde_ordner(e["ordner"]) or e["ordner"]
            events.append({"slot": i, "zeit": e["zeit"], "name": e["name"],
                           "ort": e.get("ort", LOCATION),
                           "ordner": ordner})
            path = os.path.join(DATA, ordner, "beste_ausschnitt.jpg")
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
    # Vor dem Laden des Verlaufs und vor der MQTT-Verbindung (on_connect
    # veroeffentlicht den Verlauf): so hat der veroeffentlichte Stand schon
    # die neuen Ordnernamen.
    migriere_ordner()
    verlauf_umstellen(os.path.join(DATA, "verlauf.json"))
    cleanup()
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
    while True:
        ts = jobs.get()
        try:
            process_ring(ts, pub)
        except Exception:  # Dienst soll weiterlaufen
            log.exception("Fehler bei %s", ts)


if __name__ == "__main__":
    main()
