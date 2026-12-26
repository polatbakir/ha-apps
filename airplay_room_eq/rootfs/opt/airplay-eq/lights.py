#!/usr/bin/env python3
"""Music lights: pulse WiZ bulbs on the beat of whatever this app is playing.

- Sound: PulseAudio's monitor of the output, low-passed to the kick range. It is only
  recorded while the mode is on. No microphone.
- Bulbs: WiZ local UDP API (port 38899). Only bulbs picked in the panel are touched, and
  only while they are switched on. Their previous look comes back when the music stops.
- Safety: at most one flash per MIN_BEAT_GAP, which keeps it under 3 flashes a second.

The mode is always off when the app starts.
"""
import array
import json
import math
import os
import re
import socket
import subprocess
import threading
import time
import urllib.request

WIZ_PORT = int(os.environ.get("WIZ_PORT", "38899"))
RATE = 4000                 # Hz, mono; plenty for the kick range
FRAME = 80                  # samples = 20 ms
MIN_BEAT_GAP = 0.36         # s between flashes: under 3 a second
SEND_GAP = 0.10             # s between fade steps, per bulb
SILENCE_RMS = 0.0006        # about -64 dBFS
SILENCE_S = 3.0
DEFAULTS = {"depth": 60, "peak": 100, "sensitivity": 50, "delay_ms": 0, "bulbs": []}
LIMITS = {"depth": (10, 90), "peak": (20, 100), "sensitivity": (0, 100), "delay_ms": (0, 500)}
MAC = re.compile(r"[0-9a-f]{12}")


class LightError(ValueError):
    pass


class BeatDetector:
    """Finds kicks in 20 ms frames of low-rate mono audio. Works at any volume."""

    def __init__(self):
        self.lp1 = self.lp2 = self.hp = 0.0
        self.a_lp = 1 - math.exp(-2 * math.pi * 130 / RATE)
        self.a_hp = 1 - math.exp(-2 * math.pi * 30 / RATE)
        self.hist = []
        self.last = -10.0

    def feed(self, samples, now, sensitivity=50):
        """Returns (rms, strength); strength is 0 when there is no beat, else 0.5 to 1."""
        lp1, lp2, hp, al, ah = self.lp1, self.lp2, self.hp, self.a_lp, self.a_hp
        total = bass = 0.0
        for s in samples:
            x = s / 32768.0
            total += x * x
            lp1 += al * (x - lp1)
            lp2 += al * (lp1 - lp2)
            hp += ah * (lp2 - hp)
            y = lp2 - hp
            bass += y * y
        self.lp1, self.lp2, self.hp = lp1, lp2, hp
        n = max(1, len(samples))
        rms, e = math.sqrt(total / n), math.sqrt(bass / n)
        h = self.hist
        strength = 0.0
        if len(h) >= 10 and rms > SILENCE_RMS:
            mean = sum(h) / len(h)
            before = min(h[-4:])                       # level just before this frame
            need = 1.9 - 0.8 * sensitivity / 100       # x the average of the last 1.2 s
            if e > mean * need and e > before * 1.35 and e > 0.0004 and now - self.last >= MIN_BEAT_GAP:
                self.last = now
                strength = min(1.0, 0.5 + 0.5 * (e / (mean + 1e-9) - need) / 1.5)
        h.append(e)
        if len(h) > 60:
            del h[0]
        return rms, strength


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
        return [os.environ["WIZ_BROADCAST"]]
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
    def __init__(self, path, log, on_change, token=""):
        self.path, self.log, self.on_change, self.token = path, log, on_change, token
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
        return out

    def snapshot(self):
        with self.lock:
            macs = sorted(set(self.known) | set(self.cfg["bulbs"]))
            return {"on": self.on, "status": self.status, **self.cfg,
                    "found": [{"mac": m, "ip": self.known.get(m, {}).get("ip")} for m in macs]}

    def configure(self, body):
        new = self._clean(body)
        with self.lock:
            restart = self.on and "bulbs" in new and new["bulbs"] != self.cfg["bulbs"]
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

    def _grab(self):
        """Selected bulbs that are switched on, with the look to go back to."""
        found = discover(1.0)
        with self.lock:
            self.known.update(found)
            chosen = [(m, self.known[m]["ip"]) for m in self.cfg["bulbs"] if m in self.known]
        bulbs = []
        for mac, ip in chosen:
            pilot = _ask(ip, {"method": "getPilot", "params": {}})
            if pilot and pilot.get("state") and str(pilot.get("mac", mac)).lower() == mac:
                bulbs.append({"mac": mac, "ip": ip, "back": restore_params(pilot)})
        # Kept on disk too, so a restart in the middle of a song can still undo the dimming.
        if bulbs:
            try:
                with open(self.path + ".back", "w") as fh:
                    json.dump({"at": time.time(), "bulbs": bulbs}, fh)
            except OSError:
                pass
        return bulbs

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

    def _dim(self, bulbs, level):
        raw = json.dumps({"method": "setPilot", "params": {"dimming": level}}, separators=(",", ":")).encode()
        for b in bulbs:
            try:
                self.tx.sendto(raw, (b["ip"], WIZ_PORT))
            except OSError:
                pass

    def _give_back(self, bulbs):
        for b in bulbs:
            if _ask(b["ip"], {"method": "setPilot", "params": b["back"]}, tries=4) is None:
                self.log(f"Bulb {b['mac'][-6:]} did not confirm its previous look")
        self._forget_back()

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
            "parec", f"--device={self._source()}", "--raw", "--format=s16le", f"--rate={RATE}", "--channels=1",
            "--latency-msec=60", "--client-name=Z337 music lights"]
        return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def _run(self, stop, previous):
        if previous:
            previous.join(timeout=8)
        threading.Thread(target=self._watch_ha, args=(stop,), daemon=True).start()
        while not stop.is_set():
            try:
                self._listen(stop)
            except Exception as exc:  # noqa: BLE001 - keep the player running whatever happens here
                self.log(f"Music lights error: {exc}")
            if not stop.is_set():
                self._set_status(stop, "error")
                stop.wait(5)

    def _listen(self, stop):
        proc = self._capture()
        # A stopped recorder ends the blocking read below.
        threading.Thread(target=lambda: (stop.wait(), proc.kill()), daemon=True).start()
        det, bulbs, queue = BeatDetector(), [], []
        env = quiet = 0.0
        sent, sent_at, retry = None, 0.0, 0.0
        clock = time.monotonic
        last = heard = clock()
        try:
            while not stop.is_set():
                raw = proc.stdout.read(FRAME * 2)
                if len(raw) < FRAME * 2:
                    if not stop.is_set():
                        raise RuntimeError("recording stopped: " + proc.stderr.read(300).decode(errors="replace").strip())
                    break
                now = clock()
                c = dict(self.cfg)
                rms, strength = det.feed(array.array("h", raw), now, c["sensitivity"])
                if rms > SILENCE_RMS:
                    heard = now
                if now - heard > SILENCE_S:
                    if bulbs:
                        self._give_back(bulbs)
                        bulbs, sent, queue = [], None, []
                    self._set_status(stop, "waiting")
                    continue
                if not bulbs:
                    if rms <= SILENCE_RMS or now < retry:
                        continue
                    bulbs = self._grab()
                    retry = clock() + 5
                    self._set_status(stop, "playing" if bulbs else "no_bulbs")
                    last = heard = clock()
                    continue
                if strength:
                    queue.append((now + c["delay_ms"] / 1000, strength))
                env *= math.exp(-(now - last) / 0.28)
                last = now
                hit = False
                while queue and queue[0][0] <= now:
                    env, hit = max(env, queue.pop(0)[1]), True
                floor = max(10, c["peak"] * (1 - c["depth"] / 100))
                level = round(max(10, floor + (c["peak"] - floor) * env))
                if hit or (now - sent_at >= SEND_GAP and (sent is None or abs(level - sent) >= 2)):
                    if not stop.is_set():
                        self._dim(bulbs, level)
                    sent, sent_at = level, now
        finally:
            proc.kill()
            proc.wait()
            if bulbs and getattr(stop, "restore", True):
                time.sleep(0.1)
                self._give_back(bulbs)
            self._forget_back()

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
