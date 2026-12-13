#!/usr/bin/env python3
"""EQ presets and the active filter set, kept in /data so they survive restarts and updates.

The file holds every saved preset plus the filters that are playing now ("active").
The app's own "EQ filters" option still works: when it changes, it wins at the next
start and is saved as a preset, so editing the Configuration tab is never ignored.
"""
import hashlib
import json
import os
import time
import uuid

DATA_DIR = os.environ.get("EQ_DATA_DIR", "/data")
PRESETS_PATH = os.path.join(DATA_DIR, "eq_presets.json")

TYPES = ("PK", "LS", "HS", "HP", "LP", "NO")
GAIN_TYPES = ("PK", "LS", "HS")
MAX_FILTERS = 20


def _f(t, freq, gain, q):
    return {"type": t, "freq": freq, "gain": gain, "q": q, "on": True}


# The EQ versions made so far, so every earlier state can be played again.
SEED = [
    {
        "name": "1 · İlk EQ (MacBook ölçümü)", "date": "2026-12-05",
        "note": "Bas knob'u daha kısıkken ölçüldü. 200–250 Hz'i çok kesiyor.",
        "filters": [_f("PK", 63, -8, 5.0), _f("PK", 110.9, -10, 2.83), _f("PK", 132.4, -10, 3.66),
                    _f("PK", 217.7, -8.6, 3.21), _f("PK", 253.4, -8, 1.58), _f("LS", 80, 6, 0.7),
                    _f("HP", 38, 0, 0.7)],
    },
    {
        "name": "2 · Gitar düzeltmesi", "date": "2026-12-11",
        "note": "Bas knob'u daha kısıkken. 253 Hz kesimi kaldırıldı, diğerleri hafifletildi.",
        "filters": [_f("PK", 63, -8, 5.0), _f("PK", 110.9, -6, 2.83), _f("PK", 132.4, -6, 3.66),
                    _f("PK", 217.7, -4, 3.21), _f("LS", 80, 6, 0.7), _f("HP", 38, 0, 0.7)],
    },
    {
        "name": "3 · 3 nokta ölçüm", "date": "2026-12-12",
        "note": "Şimdiki knob ayarında 3 noktanın ortalamasına göre.",
        "filters": [_f("PK", 72, -4.5, 3.0), _f("PK", 126, -10, 5.8), _f("PK", 142, -2.5, 5.8),
                    _f("PK", 221, -10.5, 4.3), _f("HP", 38, 0, 0.7)],
    },
    {
        "name": "4 · Punchy", "date": "2026-12-13",
        "note": "3'ten farkı: 72 Hz kesimi yok, kick daha vurucu.",
        "filters": [_f("PK", 126, -10, 5.8), _f("PK", 142, -2.5, 5.8), _f("PK", 221, -10.5, 4.3),
                    _f("HP", 38, 0, 0.7)],
    },
]


class PresetError(ValueError):
    pass


def clean_filter(raw):
    """Validate one filter dict from the UI or a file; return a normalised copy."""
    if not isinstance(raw, dict):
        raise PresetError("filter must be an object")
    t = str(raw.get("type", "PK")).upper()
    if t not in TYPES:
        raise PresetError(f"unsupported filter type {t}")
    try:
        freq = float(raw.get("freq"))
        gain = float(raw.get("gain", 0) or 0) if t in GAIN_TYPES else 0.0
        q = float(raw.get("q", 1.0 if t == "PK" else 0.7071))
    except (TypeError, ValueError) as exc:
        raise PresetError("filter numbers are not valid") from exc
    if not (10.0 <= freq <= 24000.0):
        raise PresetError(f"frequency {freq} Hz is outside 10–24000 Hz")
    if not (-30.0 <= gain <= 20.0):
        raise PresetError(f"gain {gain} dB is outside -30…+20 dB")
    if not (0.05 <= q <= 100.0):
        raise PresetError(f"Q {q} is outside 0.05–100")
    return {"type": t, "freq": round(freq, 1), "gain": round(gain, 2), "q": round(q, 3),
            "on": bool(raw.get("on", True))}


def clean_filters(raw):
    if not isinstance(raw, list):
        raise PresetError("filters must be a list")
    if len(raw) > MAX_FILTERS:
        raise PresetError(f"at most {MAX_FILTERS} filters")
    return [clean_filter(f) for f in raw]


def clean_preamp(value):
    if value is None or value == "":
        return None
    try:
        v = float(value)
    except (TypeError, ValueError) as exc:
        raise PresetError("preamp is not a number") from exc
    if not (-40.0 <= v <= 0.0):
        raise PresetError("preamp must be between -40 and 0 dB")
    return round(v, 2)


def signature(filters, preamp=None):
    """Comparable form of a filter set: enabled filters only, rounded."""
    on = [(f["type"], round(float(f["freq"]), 1), round(float(f.get("gain", 0)), 2), round(float(f["q"]), 3))
          for f in filters if f.get("on", True)]
    return json.dumps([on, preamp])


def _now():
    return time.strftime("%Y-%m-%d %H:%M")


def _new_id():
    return uuid.uuid4().hex[:10]


def load():
    try:
        with open(PRESETS_PATH) as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("presets"), list):
            return data
    except (OSError, ValueError):
        pass
    return {"presets": [dict(p, id=_new_id(), preamp=None, filters=clean_filters(p["filters"]))
                        for p in SEED],
            "active": None, "options_hash": None}


def save(data):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = PRESETS_PATH + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, PRESETS_PATH)


def find(data, key):
    """A preset by id, or by name (case-insensitive) for stdin commands."""
    for p in data["presets"]:
        if p["id"] == key:
            return p
    key = str(key).strip()
    for p in data["presets"]:
        if p["name"].casefold() == key.casefold():
            return p
    if key.isdigit():  # "4" plays the preset named "4 · …"
        for p in data["presets"]:
            if p["name"].split(" ", 1)[0] == key:
                return p
    return None


def matching(data, filters, preamp):
    sig = signature(filters, preamp)
    for p in data["presets"]:
        if signature(p["filters"], p.get("preamp")) == sig:
            return p
    return None


def options_hash(option_filters, option_preamp):
    blob = json.dumps([list(option_filters or []), option_preamp], ensure_ascii=False)
    return hashlib.sha1(blob.encode()).hexdigest()[:16]


def startup(option_lines, option_filters, option_preamp):
    """Decide what plays at start. Returns (filters, preset_preamp, data).

    option_filters are the parsed "EQ filters" option (dicts without "on").
    If that option changed since the last start, it wins and is kept as a preset;
    otherwise the filters last chosen in the panel play again.
    """
    data = load()
    h = options_hash(option_lines, option_preamp)
    opt = [dict(f, on=True) for f in option_filters]
    if data.get("active") is None or data.get("options_hash") != h:
        preset = matching(data, opt, None)
        if preset is None and opt:
            preset = {"id": _new_id(), "name": f"Ayarlar sekmesinden · {_now()[:10]}", "date": _now()[:10],
                      "note": "Uygulamanın Configuration sekmesindeki filtreler.", "preamp": None,
                      "filters": clean_filters(opt)}
            data["presets"].append(preset)
        data["active"] = {"preset_id": preset["id"] if preset else None,
                          "filters": clean_filters(opt), "preamp": None, "since": _now()}
        data["options_hash"] = h
    save(data)
    act = data["active"]
    return [f for f in act["filters"] if f.get("on", True)], act.get("preamp"), data
