#!/usr/bin/env python3
"""Music lights: WiZ bulbs follow the music this app plays. engine.py decides what they do.

- Sound: PulseAudio's monitor of the output, only recorded while the mode is on. No microphone.
- Bulbs: WiZ local UDP API (port 38899). Only bulbs picked in the panel are touched, and
  only while they are switched on. Their previous look comes back when the music stops.

The mode is always off when the app starts.
"""
import collections
import json
import os
import re
import socket
import subprocess
import threading
import time
import urllib.request

WIZ_PORT = int(os.environ.get("WIZ_PORT", "38899"))
SEND_GAP = 0.12             # s between fade steps, per bulb
RESTORE_S = 6.0             # silence before the bulbs get their own look back (gaps between songs are shorter)
MODES = ("auto", "club", "flow", "pulse")
PALETTES = ("cover", "neon", "sunset", "ocean", "forest", "fire", "rainbow")
ROLES = ("auto", "beat", "melody", "all")
DEFAULTS = {"depth": 60, "peak": 100, "sensitivity": 50, "delay_ms": 0, "bulbs": [],
            "mode": "auto", "palette": "cover", "names": {}, "roles": {}, "delays": {}}
LIMITS = {"depth": (10, 90), "peak": (20, 100), "sensitivity": (0, 100), "delay_ms": (0, 500)}
MAC = re.compile(r"[0-9a-f]{12}")


class LightError(ValueError):
    pass


# ---------------------------------------------------------------- WiZ

def _ask(ip, message, timeout=0.5, tries=2):
    raw = json.dumps(message, separators=(",", ":")).encode()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        for _ in range(tries):
            try:
                s.sendto(raw, (ip, WIZ_PORT))
                while True:
                    data, addr = s.recvfrom(4096)
                    if addr[0] == ip:
                        reply = json.loads(data)
                        if reply.get("method") == message["method"]:
                            return reply.get("result")
            except (OSError, ValueError):
                continue
    return None


def _broadcasts():
    if os.environ.get("WIZ_BROADCAST"):
        return os.environ["WIZ_BROADCAST"].split(",")
    try:
        route = subprocess.run(["ip", "-4", "route", "show", "default"], capture_output=True, text=True, timeout=5).stdout
        dev = re.search(r"\bdev (\S+)", route).group(1)
        addr = subprocess.run(["ip", "-4", "addr", "show", "dev", dev], capture_output=True, text=True, timeout=5).stdout
        found = re.findall(r"\bbrd (\d+\.\d+\.\d+\.\d+)", addr)
        if found:
            return found
    except (OSError, AttributeError, subprocess.SubprocessError):
        pass
    return ["255.255.255.255"]


def discover(seconds=1.5):
    """{mac: {"ip", "on"}} of every WiZ bulb that answers on the LAN."""
    found = {}
    raw = b'{"method":"getPilot","params":{}}'
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.settimeout(0.2)
        end, next_send = time.time() + seconds, 0.0
        while time.time() < end:
            if time.time() >= next_send:
                next_send = time.time() + 0.5
                for b in _broadcasts():
                    try:
                        s.sendto(raw, (b, WIZ_PORT))
                    except OSError:
                        pass
            try:
                data, addr = s.recvfrom(4096)
                result = json.loads(data).get("result") or {}
                mac = str(result.get("mac", "")).lower()
                if MAC.fullmatch(mac):
                    found[mac] = {"ip": addr[0], "on": bool(result.get("state"))}
            except (OSError, ValueError, AttributeError):
                continue
    return found


def restore_params(pilot):
    """setPilot parameters that bring back what getPilot reported."""
    p = {}
    if pilot.get("sceneId"):
        p["sceneId"] = pilot["sceneId"]
        if "speed" in pilot:
            p["speed"] = pilot["speed"]
    elif "temp" in pilot:
        p["temp"] = pilot["temp"]
    else:
        p.update({k: pilot[k] for k in ("r", "g", "b", "c", "w") if k in pilot})
    p["dimming"] = pilot.get("dimming", 100)
    return p


# ---------------------------------------------------------------- the show

class Show:
    def __init__(self, path, log, on_change, token="", song=None):
        self.path, self.log, self.on_change, self.token = path, log, on_change, token
        self.song = song
        self.live = {}
        self.joining = False
        self.bulbs = []
        self.lock = threading.RLock()
        self.on = False
        self.stop = threading.Event()
        self.thread = None
        self.known = {}
        self.status = "off"
        self.tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.cfg = dict(DEFAULTS)
        try:
            with open(path) as fh:
                self.cfg.update(self._clean(json.load(fh)))
        except (OSError, ValueError, AttributeError):
            pass

    @staticmethod
    def _clean(body):
        out = {}
        for key, (lo, hi) in LIMITS.items():
            if key in body:
                try:
                    out[key] = max(lo, min(hi, int(body[key])))
                except (TypeError, ValueError, OverflowError) as exc:
                    raise LightError(f"{key} is not a number") from exc
        if "bulbs" in body:
            macs = [str(m).lower() for m in body["bulbs"]] if isinstance(body["bulbs"], list) else None
            if macs is None or not all(MAC.fullmatch(m) for m in macs):
                raise LightError("invalid bulb list")
            out["bulbs"] = sorted(set(macs))[:16]
        for key, allowed in (("mode", MODES), ("palette", PALETTES)):
            if key in body:
                if body[key] not in allowed:
                    raise LightError(f"{key} must be one of: {', '.join(allowed)}")
                out[key] = body[key]
        for key in ("names", "roles"):
            if key in body:
                if not isinstance(body[key], dict):
                    raise LightError(f"invalid {key}")
                out[key] = {str(m).lower(): str(v).strip()[:30] for m, v in body[key].items()
                            if MAC.fullmatch(str(m).lower()) and str(v).strip()}
        if "delays" in body:                          # ms, on top of delay_ms, for bulbs that react faster
            try:
                out["delays"] = {str(m).lower(): max(0, min(300, int(v))) for m, v in body["delays"].items()
                                 if MAC.fullmatch(str(m).lower())}
            except (AttributeError, TypeError, ValueError, OverflowError) as exc:
                raise LightError("invalid delays") from exc
        if not all(v in ROLES for v in out.get("roles", {}).values()):
            raise LightError(f"role must be one of: {', '.join(ROLES)}")
        return out

    def snapshot(self):
        with self.lock:
            macs = sorted(set(self.known) | set(self.cfg["bulbs"]))
            return {"on": self.on, "status": self.status, **self.cfg,
                    "song": self.song.info if self.song else None,
                    "cover": [[round(c * 255) for c in col] for col in (self.song and self.song.palette) or []],
                    "found": [{"mac": m, "ip": self.known.get(m, {}).get("ip")} for m in macs]}

    def configure(self, body):
        new = self._clean(body)
        with self.lock:
            restart = self.on and "bulbs" in new and new["bulbs"] != self.cfg["bulbs"]
            for key in ("names", "roles", "delays"):   # sent one bulb at a time
                if key in new:
                    new[key] = {**self.cfg[key], **new[key]}
            self.cfg.update(new)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(self.cfg, fh)
            os.replace(tmp, self.path)
        if restart:
            self.switch(False)
            if new["bulbs"]:
                self.switch(True)
        self.on_change()

    def scan(self):
        found = discover()
        with self.lock:
            self.known.update(found)
        self.on_change()
        return found

    def identify(self, mac):
        """Dim one bulb twice, slowly, so its owner can tell which it is."""
        if self.on:
            raise LightError("turn the music lights off first")
        ip = self.known.get(mac, {}).get("ip")
        if not ip:
            raise LightError("bulb not found; scan again")
        pilot = _ask(ip, {"method": "getPilot", "params": {}})
        if not pilot:
            raise LightError("the bulb did not answer")
        was_on = bool(pilot.get("state"))
        for level in (10, 100, 10, 100):
            _ask(ip, {"method": "setPilot", "params": {"state": True, "dimming": level}})
            time.sleep(0.7)
        _ask(ip, {"method": "setPilot", "params": restore_params(pilot)})
        if not was_on:
            _ask(ip, {"method": "setPilot", "params": {"state": False}})

    def switch(self, on, restore=True):
        with self.lock:
            if on == self.on:
                return False
            if on and not self.cfg["bulbs"]:
                raise LightError("pick at least one bulb first")
            self.on = on
            old = self.thread
            if on:
                self.stop = threading.Event()
                self.stop.restore = True
                self.status = "waiting"
                self.thread = threading.Thread(target=self._run, args=(self.stop, old), daemon=True)
                self.thread.start()
            else:
                self.stop.restore = restore
                self.stop.set()
                self.status = "off"
        if not on and old and old is not threading.current_thread():
            old.join(timeout=6)
        self.log("Music lights ON" if on else "Music lights OFF")
        self.on_change()
        return True

    # -- internals

    def _set_status(self, stop, status):
        with self.lock:
            if stop.is_set() or self.status == status:
                return
            self.status = status
        self.log(f"Music lights: {status}")
        self.on_change()

    def _join(self, stop):
        """Adds selected bulbs that are on, now and when one is switched on later in the song."""
        with self.lock:
            have = {b["mac"] for b in self.bulbs}
            missing = [m for m in self.cfg["bulbs"] if m not in have]
        if missing:
            found = discover(1.0)
            with self.lock:
                self.known.update(found)
            for mac in missing:
                ip = found.get(mac, {}).get("ip")
                pilot, took = None, []
                for _ in range(5 if ip else 0):
                    asked = time.monotonic()
                    pilot = _ask(ip, {"method": "getPilot", "params": {}}) or pilot
                    took.append(time.monotonic() - asked)
                    if not pilot or not pilot.get("state"):
                        break
                if pilot and pilot.get("state"):
                    self.log(f"Bulb {mac[-6:]} answers in {sorted(took)[len(took) // 2] * 1000:.0f} ms")
                if pilot and pilot.get("state") and str(pilot.get("mac", mac)).lower() == mac:
                    with self.lock:
                        if stop.is_set() or not self.joining:
                            break
                        self.bulbs.append({"mac": mac, "ip": ip, "back": restore_params(pilot), "sent": None, "at": 0.0, "hit": 0.0})
                        self.bulbs.sort(key=lambda b: b["mac"])
                        # Kept on disk too, so a restart in the middle of a song can still undo the show.
                        try:
                            with open(self.path + ".back", "w") as fh:
                                json.dump({"at": time.time(), "bulbs": [
                                    {k: b[k] for k in ("mac", "ip", "back")} for b in self.bulbs]}, fh)
                        except OSError:
                            pass
        if self.joining:
            self._set_status(stop, "playing" if self.bulbs else "no_bulbs")

    def _joiner(self, stop):
        while not stop.is_set():
            if self.joining:
                self._join(stop)
                stop.wait(8 if self.bulbs else 3)
            else:
                stop.wait(.1)

    def _release(self, restore=True):
        """Ends the show on the bulbs; with restore they get their previous look back."""
        with self.lock:
            self.joining = False
            bulbs, self.bulbs = self.bulbs, []
        self.live = {}
        if bulbs and restore:
            time.sleep(.12)
            self._give_back(bulbs)
        self._forget_back()

    def _forget_back(self):
        try:
            os.remove(self.path + ".back")
        except OSError:
            pass

    def recover(self):
        """After a restart that cut a show short, bring the bulbs back if they are still on."""
        try:
            with open(self.path + ".back") as fh:
                saved = json.load(fh)
            if time.time() - saved["at"] < 6 * 3600:
                self._give_back([b for b in saved["bulbs"]
                                 if (_ask(b["ip"], {"method": "getPilot", "params": {}}) or {}).get("state")])
        except (OSError, ValueError, KeyError, TypeError):
            pass
        self._forget_back()

    def _send(self, bulb, look, now, hit):
        """One UDP message, only when something visibly changed. look: r g b white level, 0 to 1."""
        r, g, b, white, level = look
        dim = max(10, round(level * 100))
        if self.cfg["mode"] == "pulse":
            params = {"dimming": dim}
        else:
            params = {"r": round(r * 255), "g": round(g * 255), "b": round(b * 255), "c": round(white * 255), "w": 0,
                      "dimming": dim}
        old = bulb["sent"]
        if not hit:
            if now - bulb["at"] < SEND_GAP:
                return
            if old and old.keys() == params.keys() and abs(old["dimming"] - dim) < 3 and all(
                    abs(old[k] - params[k]) < 12 for k in params if k != "dimming"):
                return
        bulb["sent"], bulb["at"] = params, now
        try:
            self.tx.sendto(json.dumps({"method": "setPilot", "params": params}, separators=(",", ":")).encode(),
                           (bulb["ip"], WIZ_PORT))
        except OSError:
            pass

    def _give_back(self, bulbs):
        for b in bulbs:
            if _ask(b["ip"], {"method": "setPilot", "params": b["back"]}, tries=4) is None:
                self.log(f"Bulb {b['mac'][-6:]} did not confirm its previous look")

    @staticmethod
    def _source():
        try:
            with open("/etc/pulse/client.conf") as fh:
                m = re.search(r"^\s*default-sink\s*=\s*(\S+)", fh.read(), re.M)
            if m:
                return m.group(1) + ".monitor"
        except OSError:
            pass
        return "@DEFAULT_MONITOR@"

    def _capture(self):
        cmd = os.environ.get("LIGHTS_CAPTURE")
        cmd = cmd.split() if cmd else [
            "parec", f"--device={self._source()}", "--raw", "--format=s16le", "--rate=16000", "--channels=1",
            "--latency-msec=60", "--client-name=Z337 music lights"]
        return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def _run(self, stop, previous):
        if previous:
            previous.join(timeout=8)
        for job in (self._watch_ha, self._joiner):
            threading.Thread(target=job, args=(stop,), daemon=True).start()
        while not stop.is_set():
            try:
                self._listen(stop)
            except Exception as exc:  # noqa: BLE001 - keep the player running whatever happens here
                self.log(f"Music lights error: {exc}")
            if not stop.is_set():
                self._set_status(stop, "error")
                stop.wait(5)

    def _lamps(self):
        return [(b["mac"], self.cfg["roles"].get(b["mac"], "auto")) for b in self.bulbs]

    def _palette(self):
        import engine
        if self.cfg["palette"] == "cover":
            return (self.song and self.song.palette) or engine.PALETTES["neon"]
        return engine.PALETTES[self.cfg["palette"]]

    def _listen(self, stop):
        import engine
        import numpy as np
        proc = self._capture()
        # A stopped recorder ends the blocking read below.
        threading.Thread(target=lambda: (stop.wait(), proc.kill()), daemon=True).start()
        eng, line = engine.Engine(), collections.deque(maxlen=int(.8 / engine.DT) + 2)
        size = engine.HOP * 2
        try:
            while not stop.is_set():
                raw = proc.stdout.read(size)
                if len(raw) < size:
                    if not stop.is_set():
                        raise RuntimeError("recording stopped: " + proc.stderr.read(300).decode(errors="replace").strip())
                    break
                cfg = self.cfg
                with self.lock:
                    lamps, bulbs = self._lamps(), list(self.bulbs)
                frame = eng.feed(np.frombuffer(raw, "<i2"), cfg, lamps, self._palette())
                if eng.quiet > RESTORE_S:
                    if self.joining or bulbs:
                        self._release()
                        eng = engine.Engine()
                        line.clear()
                        self._set_status(stop, "waiting")
                    continue
                if not self.joining:
                    if frame["rms"] < engine.SILENCE_RMS:
                        if self.status != "waiting":
                            self._set_status(stop, "waiting")
                        continue
                    self.joining = True
                line.append(frame)
                now = time.monotonic()
                for b in bulbs:
                    back = round((cfg["delay_ms"] + cfg["delays"].get(b["mac"], 0)) / 1000 / engine.DT)
                    if back >= len(line) or stop.is_set():
                        continue
                    shown = line[-1 - back]
                    if b["mac"] not in shown["lamps"]:
                        continue
                    hit = shown["hit"]
                    if hit:
                        # A flash too soon after the last one is late audio arriving in a burst.
                        gap = now - b["hit"]
                        if gap >= engine.FLASH_GAP * .9:
                            b["hit"] = now
                        elif gap > .07:
                            hit = False
                    self._send(b, shown["lamps"][b["mac"]], now, hit)
                self.live = {"bpm": round(eng.tempo.bpm) if eng.tempo.bpm else None, "drops": eng.drops,
                             "lamps": {k: [round(c * 255) for c in v[:3]] + [round(v[3], 2), round(v[4], 2)]
                                       for k, v in frame["lamps"].items()}}
        finally:
            proc.kill()
            proc.wait()
            self._release(getattr(stop, "restore", True))

    def _watch_ha(self, stop):
        """If a light is switched off in Home Assistant (dashboard, remote, automation), end the
        show at once, so the next pulse can't switch the bulb back on."""
        if not self.token:
            return
        while not stop.is_set():
            try:
                req = urllib.request.Request("http://supervisor/core/api/stream?restrict=call_service,state_changed",
                                             headers={"Authorization": f"Bearer {self.token}"})
                with urllib.request.urlopen(req, timeout=90) as resp:
                    for line in resp:
                        if stop.is_set():
                            return
                        if line.startswith(b"data: {") and light_went_off(line[6:]):
                            self.log("A light was switched off in Home Assistant")
                            self.switch(False, restore=False)
                            return
            except (OSError, ValueError) as exc:
                if not stop.is_set():
                    self.log(f"Home Assistant event stream: {exc}")
                stop.wait(10)


def light_went_off(raw):
    try:
        event = json.loads(raw)
        d = event.get("data", {})
        if event.get("event_type") == "state_changed":     # e.g. switched off in Apple Home
            return d.get("entity_id", "").startswith("light.") and (
                (d.get("old_state") or {}).get("state"), (d.get("new_state") or {}).get("state")) == ("on", "off")
    except (ValueError, AttributeError):
        return False
    return d.get("domain") in ("light", "homeassistant") and d.get("service") in ("turn_off", "toggle") and (
        d["domain"] == "light" or "light." in json.dumps(d.get("service_data", {})))
