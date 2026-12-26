#!/usr/bin/env python3
"""Visual EQ panel (served through Home Assistant Ingress) and live EQ control.

- HTTP: the panel page plus a small JSON API to read the state, apply a filter set live,
  switch the EQ, and manage presets. Only Home Assistant's Ingress proxy may connect.
- stdin: Home Assistant's hassio.app_stdin action. Commands: eq_on, eq_off, eq_toggle,
  preset:<name> to play a saved preset, and lights_on, lights_off, lights_toggle for the
  music lights (lights.py).

A new filter set is applied by writing new impulse responses and pointing Shairport Sync
at them over D-Bus, so nothing restarts and the level doesn't jump.
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import eqgen  # noqa: E402
import lights  # noqa: E402
import nowplaying  # noqa: E402
import presets  # noqa: E402

DATA_DIR = os.environ.get("EQ_DATA_DIR", "/data")
OUTDIR = os.path.join(DATA_DIR, "eq")
FILES = os.path.join(OUTDIR, "files.json")
STATE = os.path.join(DATA_DIR, "eq_state.json")
OPTIONS = os.path.join(DATA_DIR, "options.json")
WWW = os.path.join(HERE, "www")
ROOM = os.path.join(HERE, "room.json")
PORT = int(os.environ.get("EQ_PANEL_PORT", "8742"))
ALLOWED = {"172.30.32.2", "127.0.0.1", "::1"}
SWITCH_ENTITY = os.environ.get("EQ_SWITCH_ENTITY", "input_boolean.z337_eq")
LIGHTS_ENTITY = os.environ.get("EQ_LIGHTS_ENTITY", "input_boolean.z337_lights")
SENSOR_ENTITY = os.environ.get("EQ_SENSOR_ENTITY", "sensor.z337_eq_preset")
TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")

LOCK = threading.RLock()
REV = {"n": int(time.time())}
LAST = {"report": None}


def log(msg):
    print(f"[panel] {msg}", flush=True)


def read_json(path, default):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def write_json(path, value):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(value, fh)
    os.replace(tmp, path)


def options():
    return read_json(OPTIONS, {})


def option_preamp():
    opts = options()
    pre = opts.get("preamp_db")
    if pre is None:
        try:
            _, pre = eqgen.parse_filters(opts.get("filters", []))
        except eqgen.FilterError:
            pre = None
    return pre


def set_ir_files(files):
    result = subprocess.run(
        ["dbus-send", "--system", "--print-reply", "--dest=org.gnome.ShairportSync",
         "/org/gnome/ShairportSync", "org.freedesktop.DBus.Properties.Set",
         "string:org.gnome.ShairportSync", "string:ConvolutionImpulseResponseFiles",
         f"variant:string:{files}"],
        capture_output=True, text=True, timeout=10,
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout).strip() or "dbus-send failed")


# ---------------------------------------------------------------- Home Assistant sync

def ha_call(method, path, body=None):
    if not TOKEN:
        return None
    req = urllib.request.Request(
        f"http://supervisor/core/api{path}", method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else {}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        log(f"Home Assistant {method} {path} failed: {exc}")
        return None


def in_background(fn, *args):
    threading.Thread(target=fn, args=args, daemon=True).start()


def sync_switch(on, entity=SWITCH_ENTITY):
    """Keep a Home Assistant switch in step with what this app is doing."""
    st = ha_call("GET", f"/states/{entity}")
    if not st or st.get("state") == ("on" if on else "off"):
        return
    ha_call("POST", f"/services/input_boolean/turn_{'on' if on else 'off'}", {"entity_id": entity})


def publish():
    """A sensor with the playing preset, for dashboards and automations."""
    s = snapshot()
    act = s["active"]
    name = act["preset_name"] or "Özel ayar"
    if act["modified"]:
        name += " (değiştirildi)"
    ha_call("POST", f"/states/{SENSOR_ENTITY}", {
        "state": name[:250],
        "attributes": {
            "friendly_name": "Z337 EQ preset", "icon": "mdi:equalizer",
            "eq_on": s["eq_on"], "preset_id": act["preset_id"], "modified": act["modified"],
            "preamp_db": s["effective"].get("preamp_db"),
            "filters": [describe(f) for f in act["filters"] if f.get("on", True)],
            "presets": [p["name"] for p in s["presets"]],
        },
    })


def describe(f):
    if f["type"] in presets.GAIN_TYPES:
        return f"{f['type']} {f['freq']:g} Hz {f['gain']:+g} dB Q {f['q']:g}"
    return f"{f['type']} {f['freq']:g} Hz Q {f['q']:g}"


# ---------------------------------------------------------------- state and actions

def lights_changed():
    REV["n"] += 1


SONG = nowplaying.NowPlaying(log, lights_changed)
SHOW = lights.Show(os.path.join(DATA_DIR, "lights.json"), log, lights_changed, TOKEN, SONG)


def sync_lights():
    """The show can also end by itself, so the Home Assistant switch follows its real state."""
    shown = None
    while True:
        if SHOW.on != shown:
            shown = SHOW.on
            sync_switch(shown, LIGHTS_ENTITY)
        time.sleep(1)


def snapshot():
    data = presets.load()
    act = data.get("active") or {"preset_id": None, "filters": [], "preamp": None}
    preset = presets.find(data, act.get("preset_id") or "")
    modified = bool(preset) and (presets.signature(preset["filters"], preset.get("preamp"))
                                 != presets.signature(act["filters"], act.get("preamp")))
    report = LAST["report"] or read_json(os.path.join(OUTDIR, "summary.json"), {})
    return {
        "rev": REV["n"],
        "eq_on": bool(read_json(STATE, {}).get("on", True)),
        "active": {"preset_id": preset["id"] if preset else None, "preset_name": preset["name"] if preset else None,
                   "filters": act.get("filters", []), "preamp": act.get("preamp"), "modified": modified,
                   "since": act.get("since")},
        "presets": data["presets"],
        "lights": SHOW.snapshot(),
        "base_preamp": option_preamp(),
        "effective": {"preamp_db": report.get("preamp_db"), "max_boost_db": report.get("max_boost_db")},
    }


def bump():
    REV["n"] += 1
    in_background(publish)


def switch_eq(on, from_panel):
    with LOCK:
        state = read_json(STATE, {"on": True})
        if bool(state.get("on", True)) == on:
            return
        files = read_json(FILES, {})
        if files.get("eq"):
            set_ir_files(files["eq" if on else "flat"])
        state["on"] = on
        write_json(STATE, state)
        log("EQ ON" if on else "EQ OFF (flat, same level)")
        bump()
    if from_panel:
        in_background(sync_switch, on)


def apply_filters(filters, preamp, preset_id, turn_on=True):
    filters = presets.clean_filters(filters)
    preamp = presets.clean_preamp(preamp)
    started = time.time()
    with LOCK:
        base = preamp if preamp is not None else option_preamp()
        current = read_json(FILES, {})
        keep = ",".join(x for x in (current.get("eq"), current.get("flat")) if x)
        switch, report = eqgen.render(filters, base, OUTDIR, keep_files=keep)
        state = read_json(STATE, {"on": True})
        on = True if turn_on else bool(state.get("on", True))
        set_ir_files(switch["eq" if on else "flat"])
        eqgen.write_files_json(OUTDIR, switch)
        if bool(state.get("on", True)) != on:
            state["on"] = on
            write_json(STATE, state)
        LAST["report"] = report
        data = presets.load()
        # If these filters are exactly a saved preset, show that preset as playing.
        linked = presets.find(data, preset_id or "")
        if not linked or presets.signature(linked["filters"], linked.get("preamp")) != presets.signature(filters, preamp):
            same = presets.matching(data, filters, preamp)
            if same:
                preset_id = same["id"]
        data["active"] = {"preset_id": preset_id, "filters": filters, "preamp": preamp, "since": presets._now()}
        presets.save(data)
        bump()
    log(f"Applied {sum(1 for f in filters if f['on'])} filter(s), preamp {report['preamp_db']} dB, "
        f"in {time.time() - started:.1f} s")
    if turn_on:
        in_background(sync_switch, True)
    return report


def apply_preset(key):
    data = presets.load()
    p = presets.find(data, key)
    if p is None:
        raise presets.PresetError(f"no preset named {key!r}")
    apply_filters(p["filters"], p.get("preamp"), p["id"])
    log(f"Preset playing: {p['name']}")


def save_preset(body, preset_id=None):
    with LOCK:
        data = presets.load()
        if preset_id:
            p = presets.find(data, preset_id)
            if p is None or p["id"] != preset_id:
                raise presets.PresetError("preset not found")
        else:
            p = {"id": presets._new_id(), "date": presets._now()[:10], "note": "", "preamp": None, "filters": []}
            data["presets"].append(p)
        if "name" in body:
            name = str(body["name"]).strip()[:80]
            if not name:
                raise presets.PresetError("name is empty")
            p["name"] = name
        elif not p.get("name"):
            p["name"] = f"Preset {len(data['presets'])}"
        if "note" in body:
            p["note"] = str(body["note"])[:300]
        if "filters" in body:
            p["filters"] = presets.clean_filters(body["filters"])
            p["date"] = presets._now()[:10]
        if "preamp" in body:
            p["preamp"] = presets.clean_preamp(body["preamp"])
        # Saving what is playing makes that preset the active one.
        act = data.get("active") or {}
        if body.get("make_active") or (act and presets.signature(act.get("filters", []), act.get("preamp"))
                                       == presets.signature(p["filters"], p.get("preamp"))):
            act["preset_id"] = p["id"]
            data["active"] = act
        presets.save(data)
        bump()
        return p


def delete_preset(preset_id):
    with LOCK:
        data = presets.load()
        before = len(data["presets"])
        data["presets"] = [p for p in data["presets"] if p["id"] != preset_id]
        if len(data["presets"]) == before:
            raise presets.PresetError("preset not found")
        if (data.get("active") or {}).get("preset_id") == preset_id:
            data["active"]["preset_id"] = None
        presets.save(data)
        bump()


def move_preset(preset_id, delta):
    with LOCK:
        data = presets.load()
        ids = [p["id"] for p in data["presets"]]
        if preset_id not in ids:
            raise presets.PresetError("preset not found")
        i = ids.index(preset_id)
        j = max(0, min(len(ids) - 1, i + delta))
        data["presets"].insert(j, data["presets"].pop(i))
        presets.save(data)
        bump()


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "AirPlayEQPanel/1"

    def log_message(self, fmt, *args):  # keep the app log quiet
        pass

    def _allowed(self):
        if os.environ.get("EQ_PANEL_ALLOW_ALL") == "1" or self.client_address[0] in ALLOWED:
            return True
        self.send_error(403)
        return False

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        raw = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 200_000:
            raise presets.PresetError("request too large")
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError as exc:
            raise presets.PresetError("invalid JSON") from exc

    def _route(self, method):
        if not self._allowed():
            return
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        try:
            if method == "GET" and path in ("/", "/index.html"):
                with open(os.path.join(WWW, "index.html"), "rb") as fh:
                    return self._send(200, fh.read(), "text/html; charset=utf-8")
            if method == "GET" and path == "/api/state":
                return self._send(200, snapshot())
            if method == "GET" and path == "/api/lights/live":
                return self._send(200, SHOW.live)
            if method == "GET" and path == "/api/room":
                with open(ROOM, "rb") as fh:
                    return self._send(200, fh.read())
            if method == "POST" and path == "/api/eq":
                switch_eq(bool(self._body().get("on")), from_panel=True)
                return self._send(200, snapshot())
            if method == "POST" and path == "/api/apply":
                b = self._body()
                apply_filters(b.get("filters", []), b.get("preamp"), b.get("preset_id"))
                return self._send(200, snapshot())
            if method == "POST" and path == "/api/lights":
                b = self._body()
                SHOW.configure({k: v for k, v in b.items() if k != "on"})
                if "on" in b:
                    SHOW.switch(bool(b["on"]))
                return self._send(200, snapshot())
            if method == "POST" and path == "/api/lights/scan":
                SHOW.scan()
                return self._send(200, snapshot())
            if method == "POST" and path == "/api/lights/identify":
                SHOW.identify(str(self._body().get("mac", "")).lower())
                return self._send(200, snapshot())
            if method == "POST" and path == "/api/presets":
                p = save_preset(self._body())
                return self._send(200, {"preset": p, "state": snapshot()})
            m = re.fullmatch(r"/api/presets/([0-9a-f]{6,32})(/activate|/up|/down)?", path)
            if m:
                pid, action = m.group(1), m.group(2)
                if method == "POST" and action == "/activate":
                    apply_preset(pid)
                    return self._send(200, snapshot())
                if method == "POST" and action in ("/up", "/down"):
                    move_preset(pid, -1 if action == "/up" else 1)
                    return self._send(200, snapshot())
                if method == "PUT" and not action:
                    p = save_preset(self._body(), pid)
                    return self._send(200, {"preset": p, "state": snapshot()})
                if method == "DELETE" and not action:
                    delete_preset(pid)
                    return self._send(200, snapshot())
            return self._send(404, {"error": "not found"})
        except (presets.PresetError, lights.LightError) as exc:
            return self._send(400, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001 - report to the panel instead of dropping the request
            log(f"{method} {path} failed: {exc}")
            return self._send(500, {"error": str(exc)})

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_PUT(self):
        self._route("PUT")

    def do_DELETE(self):
        self._route("DELETE")


# ---------------------------------------------------------------- stdin commands

COMMAND = re.compile(r"\b(eq|lights)_(on|off|toggle)\b|preset\s*[:=]\s*([^\"\n\r]+?)\s*(?=[\"\n\r])")


def unescape(text):
    """Home Assistant JSON-encodes the input, so non-ASCII arrives as \\uXXXX escapes."""
    for _ in range(2):
        if "\\" not in text:
            break
        try:
            text = json.loads('"' + text.replace('"', '\\"') + '"')
        except ValueError:
            break
    return text.strip()


def lights_json(buf):
    """{"lights": {...}} sets anything the panel's lights card can, e.g. from a scene or a script.
    Returns the rest of the buffer."""
    start = buf.find('{"lights"')
    if start < 0:
        return buf
    try:
        body, size = json.JSONDecoder().raw_decode(buf[start:])
    except ValueError:
        return buf                                  # not complete yet
    try:
        body = body["lights"]
        SHOW.configure({k: v for k, v in body.items() if k != "on"})
        if "on" in body:
            SHOW.switch(bool(body["on"]))
        log("Music lights settings changed from Home Assistant")
    except Exception as exc:  # noqa: BLE001
        log(f"Command failed: {exc}")
    return buf[:start] + buf[start + size:]


def stdin_loop():
    buf = ""
    while True:
        try:
            chunk = os.read(0, 4096)
        except OSError:
            return
        if not chunk:
            return
        buf = lights_json(buf + chunk.decode(errors="ignore"))
        last = 0
        for m in COMMAND.finditer(buf):
            last = m.end()
            try:
                if m.group(1):
                    cmd = m.group(2)
                    if m.group(1) == "lights":
                        try:
                            SHOW.switch((not SHOW.on) if cmd == "toggle" else cmd == "on")
                        finally:
                            in_background(sync_switch, SHOW.on, LIGHTS_ENTITY)
                        continue
                    cur = bool(read_json(STATE, {}).get("on", True))
                    switch_eq((not cur) if cmd == "toggle" else cmd == "on", from_panel=False)
                else:
                    apply_preset(unescape(m.group(3)))
            except Exception as exc:  # noqa: BLE001
                log(f"Command failed: {exc}")
        buf = buf[last:][-4096:]


def serve():
    host = os.environ.get("EQ_PANEL_BIND")
    candidates = [host] if host else ["172.30.32.1", "0.0.0.0"]
    for h in candidates:
        try:
            httpd = ThreadingHTTPServer((h, PORT), Handler)
            break
        except OSError as exc:
            log(f"Could not listen on {h}:{PORT}: {exc}")
    else:
        return
    log(f"Panel listening on {httpd.server_address[0]}:{PORT} (Home Assistant Ingress only)")
    httpd.serve_forever()


def main():
    threading.Thread(target=stdin_loop, daemon=True).start()

    def late_publish():
        time.sleep(8)
        publish()
    threading.Thread(target=late_publish, daemon=True).start()
    threading.Thread(target=sync_lights, daemon=True).start()
    SONG.start()
    SHOW.recover()
    serve()


if __name__ == "__main__":
    main()
