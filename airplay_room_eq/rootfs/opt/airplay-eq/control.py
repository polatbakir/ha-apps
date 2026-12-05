#!/usr/bin/env python3
"""Switch the EQ live, without restarting, on commands from Home Assistant.

Home Assistant's hassio.app_stdin action writes to this app's stdin. Accepted
commands: eq_on, eq_off, eq_toggle (with or without JSON quotes or a newline).
The switch swaps Shairport Sync's impulse-response files over D-Bus: the EQ files,
or flat files at the same level, so turning the EQ off never jumps the volume.
"""
import json
import os
import re
import subprocess

FILES = "/data/eq/files.json"
STATE = "/data/eq_state.json"
COMMAND = re.compile(r"eq_(on|off|toggle)")


def log(msg):
    print(f"[eq-control] {msg}", flush=True)


def read_json(path, default):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def set_property(name, signature, value):
    result = subprocess.run(
        ["dbus-send", "--system", "--print-reply", "--dest=org.gnome.ShairportSync",
         "/org/gnome/ShairportSync", "org.freedesktop.DBus.Properties.Set",
         "string:org.gnome.ShairportSync", f"string:{name}", f"variant:{signature}:{value}"],
        capture_output=True, text=True, timeout=10,
    )
    return result.returncode == 0, (result.stderr or result.stdout).strip()


def apply(command):
    files = read_json(FILES, {})
    state = read_json(STATE, {})
    if not files.get("eq"):
        log("No EQ filters are set, so there is nothing to switch")
        return
    on = (not state.get("on", True)) if command == "toggle" else command == "on"
    ok, err = set_property("ConvolutionImpulseResponseFiles", "string", files["eq" if on else "flat"])
    if not ok:
        log(f"Switching failed: {err}")
        return
    state["on"] = on
    tmp = STATE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh)
    os.replace(tmp, STATE)
    log("EQ ON" if on else "EQ OFF (flat, same level)")


def main():
    buf = ""
    while True:
        try:
            chunk = os.read(0, 4096)
        except OSError:
            return
        if not chunk:  # stdin closed
            return
        buf += chunk.decode(errors="ignore")
        matches = list(COMMAND.finditer(buf))
        for m in matches:
            apply(m.group(1))
        buf = "" if matches else buf[-16:]


if __name__ == "__main__":
    main()
