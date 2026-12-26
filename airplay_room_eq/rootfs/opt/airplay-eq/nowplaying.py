#!/usr/bin/env python3
"""Song title, artist and cover colors from Shairport Sync's metadata pipe."""
import base64
import os
import re
import threading
import time

PIPE = os.environ.get("EQ_METADATA_PIPE", "/tmp/shairport-sync-metadata")
ITEM = re.compile(rb"<item><type>([0-9a-f]{8})</type><code>([0-9a-f]{8})</code><length>(\d+)</length>\s*"
                  rb"(?:<data encoding=\"base64\">\s*([A-Za-z0-9+/=\s]*)</data>)?\s*</item>")
TEXT = {b"minm": "title", b"asar": "artist"}
MAX = 24_000_000


class NowPlaying:
    def __init__(self, log, on_change):
        self.log, self.on_change = log, on_change
        self.info = {"title": None, "artist": None}
        self.palette = None

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                if not os.path.exists(PIPE):
                    os.mkfifo(PIPE, 0o666)
                    os.chmod(PIPE, 0o666)
                self._read()
            except Exception as exc:  # noqa: BLE001 - song info is a bonus, never a reason to stop
                self.log(f"Song info: {exc}")
            time.sleep(1)

    def _read(self):
        buf = bytearray()
        with open(PIPE, "rb", buffering=0) as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    return
                buf += chunk
                if b"</item>" not in chunk and b"</item>" not in buf[-65560:]:
                    if len(buf) > MAX:
                        buf.clear()
                    continue
                end = buf.rfind(b"</item>") + 7
                for m in ITEM.finditer(bytes(buf[:end])):
                    self._item(bytes.fromhex(m.group(2).decode()), m.group(4))
                del buf[:end]

    def _item(self, code, data):
        if code in TEXT:
            text = base64.b64decode(data or b"").decode(errors="replace").strip()[:200] or None
            if self.info[TEXT[code]] != text:
                self.info[TEXT[code]] = text
                self.on_change()
        elif code == b"PICT":
            raw = base64.b64decode(data or b"")
            palette = None
            if len(raw) > 100:
                try:
                    import engine
                    palette = engine.cover_palette(raw)
                except Exception as exc:  # noqa: BLE001 - odd image files
                    self.log(f"Cover colors: {exc}")
            self.palette = palette
            self.on_change()
