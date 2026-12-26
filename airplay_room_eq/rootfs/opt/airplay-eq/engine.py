#!/usr/bin/env python3
"""Turns sound into light: 20 ms audio frames in, a color and level per lamp out.

It follows kicks, snares, melody, loudness, tempo and drops separately, and relative to the
song itself, so the iPhone volume doesn't matter. No I/O here, so it can be tested offline.

Flash safety: kicks and snares share one limiter (at most one flash per FLASH_GAP, for all
lamps together), and everything between flashes is slew-limited.
"""
import collections
import math

import numpy as np

RATE = 16000
HOP = 320                    # 20 ms
WIN = 512
DT = HOP / RATE
FLASH_GAP = 0.36             # s; keeps it under 3 flashes a second
SILENCE_RMS = 0.0006         # about -64 dBFS

# mode: hits = flash on beats, beats = beats per color change, fade = s, white = accent whiteness
MODES = {
    "auto": {"hits": 1.0, "beats": 4, "fade": 0.30, "white": 0.30, "color": True},
    "club": {"hits": 1.0, "beats": 2, "fade": 0.05, "white": 0.55, "color": True},
    "flow": {"hits": 0.0, "beats": 8, "fade": 1.60, "white": 0.0, "color": True},
    "pulse": {"hits": 1.0, "beats": 4, "fade": 0.30, "white": 0.0, "color": False},
}


def hsv(h, s, v=1.0):
    i = int(h * 6) % 6
    f = h * 6 - int(h * 6)
    p, q, t = v * (1 - s), v * (1 - f * s), v * (1 - (1 - f) * s)
    return [(v, t, p), (q, v, p), (p, v, t), (p, q, v), (t, p, v), (v, p, q)][i]


PALETTES = {
    "neon": [hsv(.88, 1), hsv(.52, 1), hsv(.75, .95), hsv(.60, 1)],
    "sunset": [hsv(.03, 1), hsv(.93, .9), hsv(.08, 1), hsv(.80, .85)],
    "ocean": [hsv(.55, 1), hsv(.47, .95), hsv(.63, 1), hsv(.50, .8)],
    "forest": [hsv(.33, 1), hsv(.20, .95), hsv(.42, .95), hsv(.12, 1)],
    "fire": [hsv(.0, 1), hsv(.05, 1), hsv(.10, 1), hsv(.02, .95)],
    "rainbow": [hsv(i / 6, 1) for i in range(6)],
}


# With two or more lamps on automatic roles, the choreography changes every few bars:
# split: first lamp on the kick, the others on snare and melody; swap: the other way round;
# pingpong: every hit goes to the next lamp; unison: all together, after a drop.
FIGURES = ("split", "pingpong", "swap", "pingpong")
FIGURE_BEATS = 32


class Hit:
    """Onsets in one band: a jump above both the recent average and the moment before."""

    def __init__(self, jump, floor):
        self.hist = collections.deque(maxlen=60)
        self.jump, self.floor = jump, floor

    def feed(self, e, need):
        h, out = self.hist, 0.0
        if len(h) >= 10:
            mean = sum(h) / len(h)
            before = min(h[-1], h[-2], h[-3], h[-4])
            if e > self.floor and e > mean * need and e > before * self.jump:
                out = min(1.0, 0.55 + 0.45 * (e / (mean + 1e-9) - need) / 1.5)
        h.append(e)
        return out


class Follower:
    """Level of a band relative to its own recent maximum, 0 to 1."""

    def __init__(self, up, down, forget=25.0):
        self.up, self.down = 1 - math.exp(-DT / up), 1 - math.exp(-DT / down)
        self.forget = math.exp(-DT / forget)
        self.v = self.ref = 0.0

    def feed(self, e):
        self.v += (e - self.v) * (self.up if e > self.v else self.down)
        self.ref = max(self.v, self.ref * self.forget)
        return self.v / self.ref if self.ref > 1e-5 else 0.0


class Tempo:
    def __init__(self):
        self.env = collections.deque(maxlen=400)       # 8 s of onset strength
        self.recent = collections.deque(maxlen=5)
        self.bpm, self.n = None, 0

    def feed(self, flux):
        self.env.append(flux)
        self.n += 1
        if self.n % 50 == 0 and len(self.env) >= 250:
            self._estimate()

    def _estimate(self):
        x = np.asarray(self.env)
        x = np.minimum(x, x.mean() + 4 * x.std())
        x = np.convolve(x - x.mean(), [.25, .5, .25], "same")
        power = float(np.dot(x, x))
        found = None
        if power > 1e-9:
            lags = np.arange(16, 52)
            ac = np.array([np.dot(x[k:], x[:-k]) / power * len(x) / (len(x) - k) for k in range(15, 53)])
            weight = np.exp(-0.5 * (np.log2(60 / (lags * DT) / 118) / 0.75) ** 2)
            i = int(np.argmax(ac[1:-1] * weight)) + 1
            # Kick and snare taking turns look like half the tempo; prefer the real pulse.
            half = round((15 + i) / 2) - 15
            if 15 + i > 38 and 1 <= half and ac[half - 1:half + 2].max() > .25 * ac[i]:
                i = max(1, half - 1 + int(np.argmax(ac[half - 1:half + 2])))
            if ac[i] > 0.22:
                a, b, c = ac[i - 1:i + 2]
                shift = 0.5 * (a - c) / (a - 2 * b + c) if abs(a - 2 * b + c) > 1e-9 else 0.0
                found = 60 / ((15 + i + max(-.5, min(.5, shift))) * DT)
        self.recent.append(found)
        good = sorted(v for v in self.recent if v)
        self.bpm = good[len(good) // 2] if len(good) >= 3 else None


class Engine:
    def __init__(self):
        self.window = np.hanning(WIN).astype(np.float32)
        self.buf = np.zeros(WIN, np.float32)
        self.kick, self.snare = Hit(1.35, .0004), Hit(1.6, .0003)
        self.melody, self.bass, self.air = Follower(.12, .40), Follower(.10, .30), Follower(.08, .25)
        self.loud = Follower(.8, 1.5, 40)
        self.tempo = Tempo()
        self.prev = None
        self.t = 0.0
        self.quiet = 0.0
        self.last_flash = self.last_color = -10.0
        self.last_kick_flash = self.last_snare = -10.0
        self.kicks = collections.deque(maxlen=24)
        self.drop_env = 0.0
        self.accent, self.white = {}, {}
        self.beatness = 0.0
        self.break_s, self.drop_due = 0.0, -1.0
        self.body = [0.0, 0.0, 0.0]
        self.pos, self.colors = {}, {}
        self.step = self.turn = self.figure = 0
        self.figure_at, self.unison_until = 0.0, -1.0
        self.drops = self.flashes = 0

    def feed(self, samples, cfg, lamps, palette):
        """samples: HOP int16 values. lamps: [(key, role)], role auto | beat | melody | all.
        Returns {"hit", "rms", "lamps": {key: (r, g, b, white, level)}}, all 0 to 1."""
        x = np.asarray(samples, np.float32) / 32768.0
        self.t += DT
        t = self.t
        self.buf = np.concatenate((self.buf[HOP:], x))
        mag = np.abs(np.fft.rfft(self.buf * self.window)) * (4 / WIN)
        rms = float(np.sqrt(np.mean(x * x)))
        silent = rms < SILENCE_RMS
        self.quiet = self.quiet + DT if silent else 0.0
        band = lambda a, b: float(np.sqrt(np.sum(mag[a:b] ** 2)))   # noqa: E731 - bins are 31.25 Hz
        low, mid, high = band(1, 5), band(9, 80), band(56, 224)

        # onset strength for the tempo, from all bands in log scale
        spec = np.log1p(mag[1:224] * 300)
        flux = 0.0 if self.prev is None else float(np.maximum(spec - self.prev, 0).sum())
        self.prev = spec
        self.tempo.feed(0.0 if silent else flux)
        bpm = self.tempo.bpm

        mode = MODES[cfg["mode"]]
        sens = cfg["sensitivity"] / 100
        kick = 0.0 if silent else self.kick.feed(low, 1.9 - .8 * sens)
        snare = 0.0 if silent else self.snare.feed(high, 2.3 - .9 * sens)
        # Ripples in a quiet bass line are not kicks: compare with how loud the bass gets here.
        if kick and low > .30 * self.bass.ref and (not self.kicks or t - self.kicks[-1] > .15):
            self.kicks.append(t)
        else:
            kick = 0.0
        if snare and high > .25 * self.air.ref and t - self.last_snare > .15:
            self.last_snare = t
        else:
            snare = 0.0
        recent = sum(1 for k in self.kicks if t - k < 4)
        self.beatness += (min(1.0, recent / 5) - self.beatness) * (1 - math.exp(-DT / .8))
        melody = 0.0 if silent else self.melody.feed(mid)
        air = 0.0 if silent else self.air.feed(high)
        bass = self.bass.feed(low)
        energy = max(0.0, min(1.0, 1 + math.log10(max(self.loud.feed(rms), 1e-3)) * 20 / 14))

        # A break is the bass going away for a while in a song that had beats; its end is a drop.
        had_beat = len(self.kicks) > 8 and t - self.kicks[-8] < 40
        drop = False
        if kick:
            if self.break_s > 2.5:
                self.drop_due = t + 1.5
            self.break_s = 0.0
            if t < self.drop_due and t - self.last_flash >= FLASH_GAP:
                drop, self.drop_due = True, -1.0
        elif bass < .30 and had_beat and not silent:
            self.break_s += DT
        elif bass > .55:
            self.break_s = max(0.0, self.break_s - 4 * DT)

        # who plays what right now
        beat_s = 60 / bpm if bpm else .55
        if drop:
            self.unison_until, self.figure_at = t + 16 * beat_s, t + 16 * beat_s
        elif kick and t - self.figure_at > FIGURE_BEATS * beat_s:
            self.figure, self.figure_at = (self.figure + 1) % len(FIGURES), t
        figure = "unison" if t < self.unison_until else FIGURES[self.figure]
        keys = [k for k, _ in lamps]
        n = len(keys)
        plays = {}                                  # key: (kick, snare) sensitivity
        for i, (key, role) in enumerate(lamps):
            if role == "beat":
                plays[key] = (1.0, 0.0)
            elif role == "melody":
                plays[key] = (0.0, 1.0)
            elif role == "all" or n == 1 or cfg["mode"] == "pulse":
                plays[key] = (1.0, .8)
            elif figure == "unison":
                plays[key] = (1.0, 1.0)
            elif figure == "pingpong":
                mine = i == self.turn % n
                plays[key] = (1.0 if mine else .15, 1.0 if mine else 0.0)
            else:
                first = (i == 0) == (figure == "split")
                plays[key] = (1.0, 0.0) if first else (.15, 1.0)

        # flashes
        fade, fade_white = math.exp(-DT / .26), math.exp(-DT / .16)
        for key in keys:
            self.accent[key] = self.accent.get(key, 0.0) * fade
            self.white[key] = self.white.get(key, 0.0) * fade_white
        self.drop_env *= math.exp(-DT / 1.5)
        hit = False
        if mode["hits"]:
            free = t - self.last_flash >= FLASH_GAP
            which = None
            if kick and free:
                which, strength = 0, kick
                self.last_kick_flash = t
            elif snare and cfg["mode"] != "pulse" and (free or t - self.last_kick_flash < .07):
                which, strength = 1, snare
            if which is not None:
                hit = True
                if free:
                    self.turn += 1
                self.last_flash = t
                for key in keys:
                    a = strength * plays[key][which]
                    self.accent[key] = max(self.accent[key], a)
                    self.white[key] = max(self.white[key], mode["white"] * a)
                if drop and which == 0:
                    self.drops += 1
                    self.drop_env = 1.0
                    if mode["color"]:
                        self.white = {k: 1.0 for k in keys}
            self.flashes += hit

        # slow movement between the flashes: each lamp listens to another part of the music
        for k, v in enumerate((max(bass if not silent else 0.0, .6 * melody), melody, air)):
            self.body[k] += max(-.5 * DT, min(.5 * DT, v - self.body[k]))

        # Colors change one lamp at a time, on a beat; without beats they still move on after a while.
        for i, key in enumerate(keys):
            self.pos.setdefault(key, i * max(1, len(palette) // 2))
        since, every = t - self.last_color, mode["beats"] * beat_s
        if keys and not silent and (drop or (hit and since > every - .15) or since > every * (1.6 if mode["hits"] else 1.0)):
            for key in keys if drop else [keys[self.step % n]]:
                others = {self.pos[k] % len(palette) for k in keys if k != key}
                self.pos[key] += 1
                if self.pos[key] % len(palette) in others and len(palette) > n:
                    self.pos[key] += 1
            self.step += 1
            self.last_color = t

        out = {}
        depth, peak = cfg["depth"] / 100, cfg["peak"] / 100
        blend = 1 - math.exp(-DT / mode["fade"])
        for i, (key, role) in enumerate(lamps):
            part = 0 if role == "beat" else 1 if role == "melody" else 1 if n == 1 else i % 3
            still = self.body[part] * (.85 if not mode["hits"] else .80 - .45 * self.beatness * plays[key][0])
            v = self.accent[key] if cfg["mode"] == "pulse" else max(self.accent[key], still, .9 * self.drop_env)
            level = peak * (1 - depth + depth * v) * (.60 + .40 * energy if mode["color"] else 1.0)
            goal = np.asarray(palette[self.pos[key] % len(palette)], np.float32)
            cur = self.colors.get(key)
            cur = goal if cur is None or drop else cur + (goal - cur) * blend
            self.colors[key] = cur
            r, g, b = (cur / max(float(cur.max()), 1e-3)).tolist()
            out[key] = (r, g, b, self.white[key], max(0.0, min(1.0, level)))
        return {"hit": hit, "rms": rms, "lamps": out}


def cover_palette(raw):
    """2 to 5 saturated colors from album art; near-gray covers give warm and cool white-ish tones."""
    import io
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = 50_000_000
    img = Image.open(io.BytesIO(raw))
    img.draft("RGB", (128, 128))
    a = np.asarray(img.convert("RGB").resize((64, 64)).convert("HSV"), np.float32).reshape(-1, 3) / 255
    h, s, v = a.T
    weight = np.where((s > .25) & (v > .18), s ** 1.5 * v, 0)
    if weight.sum() < 0.015 * len(a):
        return [hsv(.09, .55), hsv(.60, .45), hsv(.07, .75)]
    hist = np.bincount((h * 48).astype(int) % 48, weight, 48)
    smooth = hist * .5 + (np.roll(hist, 1) + np.roll(hist, -1)) * .25
    picks, total = [], smooth.sum()
    for i in np.argsort(-smooth):
        if len(picks) == 5 or smooth[i] < .035 * total:
            break
        if all(min(abs(i - j), 48 - abs(i - j)) >= 4 for j in picks):
            picks.append(int(i))
    colors = []
    for i in picks:
        near = np.abs((h * 48 - i - .5 + 24) % 48 - 24) < 2
        sat = float(np.average(s[near], weights=weight[near] + 1e-6))
        colors.append(hsv((i + .5) / 48, min(1.0, .55 + .5 * sat)))
    if len(colors) == 1:
        base = (picks[0] + .5) / 48
        colors += [hsv((base + .07) % 1, .9), hsv((base - .07) % 1, .9)]
    return colors
