#!/usr/bin/env python3
"""Turn the app's PEQ filter options into shairport-sync config + FIR impulse responses.

Pure standard library (runs in the Alpine shairport-sync image with only python3).

Filter lines accepted (one per list item, or several separated by newlines / ';'):
  Equalizer APO / REW export:  "Filter 1: ON PK Fc 63.5 Hz Gain -6.2 dB Q 4.32"
                               "Filter 2: ON LSC Fc 105 Hz Gain 3.0 dB Q 0.71"
                               "Filter 3: ON HP Fc 25 Hz"
                               "Preamp: -4.5 dB"
  Shorthand:                   "PK 63.5 -6.2 4.32"   (type freq gain Q)
                               "LS 105 3 0.71" / "HS 8000 -2 0.71"
                               "HP 25 0.71" / "LP 18000 0.71" / "NO 50 30" (type freq Q)
"""
import argparse
import hashlib
import json
import math
import os
import re
import struct
import sys
import wave

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import presets  # noqa: E402

SAMPLE_RATES = (44100, 48000)
MAX_IR_SECONDS = 1.0
MIN_IR_SAMPLES = 4096
BUTTERWORTH_Q = 1 / math.sqrt(2)

TYPE_ALIASES = {
    "PK": "PK", "PEQ": "PK", "PEAK": "PK", "BELL": "PK",
    "LS": "LS", "LSC": "LS", "LOWSHELF": "LS", "LSQ": "LS",
    "HS": "HS", "HSC": "HS", "HIGHSHELF": "HS", "HSQ": "HS",
    "HP": "HP", "HPQ": "HP", "HPF": "HP", "HIGHPASS": "HP",
    "LP": "LP", "LPQ": "LP", "LPF": "LP", "LOWPASS": "LP",
    "NO": "NO", "NOTCH": "NO",
}
GAIN_TYPES = {"PK", "LS", "HS"}


class FilterError(ValueError):
    pass


def _num(token):
    return float(token.replace(",", "."))


def parse_line(line):
    """Return ("filter", dict) | ("preamp", float) | None for blank/comment/OFF lines."""
    s = line.strip()
    if not s or s.startswith("#") or s.startswith("//"):
        return None
    m = re.match(r"(?i)^preamp\s*:?\s*([-+]?\d+(?:[.,]\d+)?)\s*db?\s*$", s)
    if m:
        return ("preamp", _num(m.group(1)))

    if re.match(r"(?i)^filter\b", s):
        m = re.match(r"(?i)^filter\s*\d*\s*:\s*(ON|OFF)\s+([A-Za-z]+)\s*(.*)$", s)
        if not m:
            raise FilterError(f"can't read filter line: {line!r}")
        if m.group(1).upper() == "OFF":
            return None
        ftype_raw, rest = m.group(2).upper(), m.group(3)
        if ftype_raw not in TYPE_ALIASES:
            raise FilterError(f"unsupported filter type {ftype_raw!r} in {line!r}")
        fm = re.search(r"(?i)Fc\s*([\d.,]+)\s*(k?Hz)?", rest)
        if not fm:
            raise FilterError(f"no Fc in {line!r}")
        freq = _num(fm.group(1)) * (1000.0 if (fm.group(2) or "").lower() == "khz" else 1.0)
        gm = re.search(r"(?i)Gain\s*([-+]?[\d.,]+)\s*dB", rest)
        qm = re.search(r"(?i)\bQ\s*([\d.,]+)", rest)
        if re.search(r"(?i)\bBW\b", rest) and not qm:
            raise FilterError(f"bandwidth (BW) filters aren't supported, use Q: {line!r}")
        ftype = TYPE_ALIASES[ftype_raw]
        gain = _num(gm.group(1)) if gm else 0.0
        q = _num(qm.group(1)) if qm else None
    else:
        parts = s.replace(",", " ").split()
        ftype_raw = parts[0].upper()
        if ftype_raw not in TYPE_ALIASES:
            raise FilterError(f"unsupported filter type {ftype_raw!r} in {line!r}")
        ftype = TYPE_ALIASES[ftype_raw]
        try:
            nums = [float(p) for p in parts[1:]]
        except ValueError as exc:
            raise FilterError(f"can't read numbers in {line!r}") from exc
        if not nums:
            raise FilterError(f"no frequency in {line!r}")
        freq = nums[0]
        if ftype in GAIN_TYPES:
            gain = nums[1] if len(nums) > 1 else 0.0
            q = nums[2] if len(nums) > 2 else None
        else:
            gain = 0.0
            q = nums[1] if len(nums) > 1 else None

    if q is None:
        q = {"PK": 1.0, "NO": 30.0}.get(ftype, BUTTERWORTH_Q)
    if not (1.0 <= freq <= 30000.0):
        raise FilterError(f"frequency out of range in {line!r}")
    if not (0.05 <= q <= 100.0):
        raise FilterError(f"Q out of range in {line!r}")
    if not (-30.0 <= gain <= 20.0):
        raise FilterError(f"gain out of range (-30..+20 dB) in {line!r}")
    return ("filter", {"type": ftype, "freq": freq, "gain": gain, "q": q})


def parse_filters(items):
    filters, preamp = [], None
    for item in items or []:
        for line in re.split(r"[\n;]+", str(item)):
            parsed = parse_line(line)
            if parsed is None:
                continue
            kind, value = parsed
            if kind == "preamp":
                preamp = value
            else:
                filters.append(value)
    return filters, preamp


def biquad(f, fs):
    """RBJ Audio EQ Cookbook coefficients, normalised so a0 == 1."""
    freq = min(f["freq"], fs * 0.49)
    w0 = 2 * math.pi * freq / fs
    cw, sw = math.cos(w0), math.sin(w0)
    alpha = sw / (2 * f["q"])
    A = 10 ** (f["gain"] / 40)
    t = f["type"]
    if t == "PK":
        b = (1 + alpha * A, -2 * cw, 1 - alpha * A)
        a = (1 + alpha / A, -2 * cw, 1 - alpha / A)
    elif t == "LS":
        k = 2 * math.sqrt(A) * alpha
        b = (A * ((A + 1) - (A - 1) * cw + k), 2 * A * ((A - 1) - (A + 1) * cw), A * ((A + 1) - (A - 1) * cw - k))
        a = ((A + 1) + (A - 1) * cw + k, -2 * ((A - 1) + (A + 1) * cw), (A + 1) + (A - 1) * cw - k)
    elif t == "HS":
        k = 2 * math.sqrt(A) * alpha
        b = (A * ((A + 1) + (A - 1) * cw + k), -2 * A * ((A - 1) + (A + 1) * cw), A * ((A + 1) + (A - 1) * cw - k))
        a = ((A + 1) - (A - 1) * cw + k, 2 * ((A - 1) - (A + 1) * cw), (A + 1) - (A - 1) * cw - k)
    elif t == "LP":
        b = ((1 - cw) / 2, 1 - cw, (1 - cw) / 2)
        a = (1 + alpha, -2 * cw, 1 - alpha)
    elif t == "HP":
        b = ((1 + cw) / 2, -(1 + cw), (1 + cw) / 2)
        a = (1 + alpha, -2 * cw, 1 - alpha)
    elif t == "NO":
        b = (1.0, -2 * cw, 1.0)
        a = (1 + alpha, -2 * cw, 1 - alpha)
    else:  # pragma: no cover
        raise FilterError(t)
    a0 = a[0]
    return (b[0] / a0, b[1] / a0, b[2] / a0, a[1] / a0, a[2] / a0)


def response_db(coeffs, fs, freq):
    """Magnitude of the biquad cascade at one frequency, in dB."""
    w = 2 * math.pi * freq / fs
    z1 = complex(math.cos(-w), math.sin(-w))
    z2 = z1 * z1
    h = complex(1, 0)
    for b0, b1, b2, a1, a2 in coeffs:
        h *= (b0 + b1 * z1 + b2 * z2) / (1 + a1 * z1 + a2 * z2)
    return 20 * math.log10(max(abs(h), 1e-12))


def max_gain_db(coeffs, fs):
    lo, hi, n = math.log10(10.0), math.log10(min(20000.0, fs * 0.45)), 600
    return max(response_db(coeffs, fs, 10 ** (lo + (hi - lo) * i / (n - 1))) for i in range(n))


def impulse_response(coeffs, fs):
    """Run a unit impulse through the cascade (direct form I) until the tail is ~-120 dB."""
    max_n = int(fs * MAX_IR_SECONDS)
    x = [0.0] * max_n
    x[0] = 1.0
    for b0, b1, b2, a1, a2 in coeffs:
        y = [0.0] * max_n
        x1 = x2 = y1 = y2 = 0.0
        for i in range(max_n):
            xi = x[i]
            yi = b0 * xi + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
            x2, x1, y2, y1 = x1, xi, y1, yi
            y[i] = yi
        x = y
    # trim: keep up to where a 10 ms window falls below -120 dB of the peak
    peak = max(abs(v) for v in x) or 1.0
    win = max(1, fs // 100)
    end = MIN_IR_SAMPLES
    thresh = (peak * 1e-6) ** 2 * win
    for i in range(((max_n - 1) // win) * win, -1, -win):
        acc = sum(v * v for v in x[i:i + win])
        if acc > thresh:
            end = min(max_n, i + 2 * win)
            break
    end = max(end, MIN_IR_SAMPLES)
    x = x[:end]
    # half-cosine fade over the last 5 % to avoid a truncation click
    fade = max(16, end // 20)
    for k in range(fade):
        x[end - fade + k] *= 0.5 * (1 + math.cos(math.pi * (k + 1) / fade))
    return x


def write_wav_pcm32(path, samples, fs):
    tmp = path + ".tmp"
    with wave.open(tmp, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(4)
        w.setframerate(fs)
        w.writeframes(b"".join(struct.pack("<i", max(-2147483647, min(2147483647, int(round(v * 2147483647))))) for v in samples))
    os.replace(tmp, path)


def conf_string(value):
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


# Every impulse response is written at one fixed scale, and shairport's convolution_gain
# restores it. Because the scale never changes, the panel can swap in a new filter set
# live (over D-Bus) without restarting and without a jump in level.
IR_SCALE = 0.9
CONV_GAIN_DB = -20 * math.log10(IR_SCALE)
RESPONSE_POINTS = (20, 31, 40, 50, 63, 80, 100, 125, 160, 200, 250, 315, 400, 500, 1000, 2000, 4000, 8000, 16000)


def effective_preamp(peak_db, base_preamp):
    """The chosen preamp, lowered further when the boosts would otherwise clip."""
    base = 0.0 if base_preamp is None else float(base_preamp)
    return min(base, -(peak_db + 0.5)) if peak_db > 0 else base


def set_tag(filters, preamp):
    blob = json.dumps([[(f["type"], f["freq"], f.get("gain", 0), f["q"]) for f in filters], preamp])
    return hashlib.sha1(blob.encode()).hexdigest()[:10]


def render(filters, base_preamp, outdir, keep_files=""):
    """Write EQ + flat impulse responses for one filter set. Returns file lists and a report.

    keep_files: comma-separated paths still in use (kept when old files are cleaned up).
    """
    os.makedirs(outdir, exist_ok=True)
    filters = [f for f in filters if f.get("on", True)]
    tag = set_tag(filters, base_preamp)
    eq_files, flat_files, report = [], [], {"per_rate": {}, "tag": tag}
    for fs in SAMPLE_RATES:
        coeffs = [biquad(f, fs) for f in filters]
        peak_db = max_gain_db(coeffs, fs) if coeffs else 0.0
        preamp = effective_preamp(peak_db, base_preamp)
        level = 10 ** (preamp / 20)
        ir = [v * level for v in impulse_response(coeffs, fs)] if coeffs else [level] + [0.0] * 255
        sample_peak = max(abs(v) for v in ir) or 1.0
        shrink = IR_SCALE if sample_peak <= 1.0 else IR_SCALE / sample_peak
        if shrink != IR_SCALE:
            print(f"[eq] warning: impulse peak {sample_peak:.3f} at {fs} Hz, level lowered "
                  f"{20 * math.log10(IR_SCALE / shrink):.2f} dB", flush=True)
        eq_path = os.path.join(outdir, f"ir_{fs}_{tag}.wav")
        flat_path = os.path.join(outdir, f"flat_{fs}_{tag}.wav")
        write_wav_pcm32(eq_path, [v * shrink for v in ir], fs)
        flat = [0.0] * 256
        flat[0] = level * shrink          # same level as the EQ, no filtering
        write_wav_pcm32(flat_path, flat, fs)
        eq_files.append(eq_path)
        flat_files.append(flat_path)
        report["per_rate"][fs] = {"max_boost_db": round(peak_db, 2), "preamp_db": round(preamp, 2),
                                  "ir_ms": round(1000 * len(ir) / fs, 1)}
    coeffs48 = [biquad(f, 48000) for f in filters]
    pre48 = report["per_rate"][48000]["preamp_db"]
    report["preamp_db"] = pre48
    report["max_boost_db"] = report["per_rate"][48000]["max_boost_db"]
    report["response_db"] = {str(fr): round((response_db(coeffs48, 48000, fr) if coeffs48 else 0.0) + pre48, 1)
                             for fr in RESPONSE_POINTS}
    switch = {"eq": ",".join(eq_files), "flat": ",".join(flat_files), "tag": tag}
    # Remove impulse responses of earlier sets, except the ones still in use.
    keep = {os.path.basename(p) for p in eq_files + flat_files + str(keep_files).split(",") if p}
    for name in os.listdir(outdir):
        if name.endswith(".wav") and (name.startswith("ir_") or name.startswith("flat_")) and name not in keep:
            try:
                os.remove(os.path.join(outdir, name))
            except OSError:
                pass
    return switch, report


def write_files_json(outdir, switch):
    tmp = os.path.join(outdir, "files.json.tmp")
    with open(tmp, "w") as fh:
        json.dump(switch, fh)
    os.replace(tmp, os.path.join(outdir, "files.json"))


def build(options, outdir, conf_path, state_path="/data/eq_state.json"):
    os.makedirs(outdir, exist_ok=True)
    name = (options.get("airplay_name") or "AirPlay Room EQ").strip()
    eq_enabled = bool(options.get("eq_enabled", True))
    latency_ms = float(options.get("latency_offset_ms", 0) or 0)
    interpolation = options.get("interpolation", "soxr")
    verbosity = 1 if options.get("log_level") == "debug" else 0

    volume_profile = options.get("volume_profile", "flat")
    volume_range_db = int(options.get("volume_range_db", 40))

    option_lines = options.get("filters", [])
    option_filters, file_preamp = parse_filters(option_lines)
    option_preamp = options.get("preamp_db")
    if option_preamp is None:
        option_preamp = file_preamp

    # What plays: the filters last chosen in the panel, unless the option itself changed.
    filters, preset_preamp, data = presets.startup(option_lines, option_filters, option_preamp)
    base_preamp = preset_preamp if preset_preamp is not None else option_preamp

    # The EQ can be switched live from Home Assistant; that choice is kept in state_path
    # until the "EQ on" option itself is changed.
    eq_on = eq_enabled
    try:
        with open(state_path) as fh:
            saved = json.load(fh)
        if saved.get("opt") == eq_enabled:
            eq_on = bool(saved.get("on", eq_enabled))
    except (OSError, ValueError):
        pass
    with open(state_path, "w") as fh:
        json.dump({"opt": eq_enabled, "on": eq_on}, fh)

    switch, report = render(filters, base_preamp, outdir)
    write_files_json(outdir, switch)
    active = data.get("active") or {}
    preset = presets.find(data, active.get("preset_id") or "")
    report.update({"name": name, "filters": filters, "eq_on": eq_on, "eq_active": eq_on and bool(filters),
                   "preset": preset["name"] if preset else None, "base_preamp": option_preamp})

    dsp_lines = [
        '\tconvolution_enabled = "yes";',
        f"\tconvolution_ir_files = {conf_string(switch['eq'] if eq_on else switch['flat'])};",
        f"\tconvolution_gain = {CONV_GAIN_DB:.3f};",
        f"\tconvolution_max_length_in_seconds = {MAX_IR_SECONDS:.3f};",
        "\tconvolution_thread_pool_size = 2;",
    ]

    conf = "\n".join([
        "// Generated by the AirPlay 2 Room EQ app on every start. Edit the app options, not this file.",
        "general =",
        "{",
        f"\tname = {conf_string(name)};",
        '\toutput_backend = "pulseaudio";',
        f"\tinterpolation = {conf_string(interpolation)};",
        f"\taudio_backend_latency_offset_in_seconds = {latency_ms / 1000:.3f};",
        f"\tvolume_range_db = {volume_range_db};",
        f"\tvolume_control_profile = {conf_string(volume_profile)};",
        '\tsix_channel_mode = "off";',
        '\teight_channel_mode = "off";',
        "};",
        "",
        "dsp =",
        "{",
        *dsp_lines,
        "};",
        "",
        "pulseaudio =",
        "{",
        f"\tapplication_name = {conf_string(name)};",
        "};",
        "",
        "metadata =",
        "{",
        '\tenabled = "yes";',
        '\tinclude_cover_art = "yes";',
        '\tpipe_name = "/tmp/shairport-sync-metadata";',
        "};",
        "",
        "diagnostics =",
        "{",
        f"\tlog_verbosity = {verbosity};",
        "};",
        "",
    ])
    tmp = conf_path + ".tmp"
    with open(tmp, "w") as fh:
        fh.write(conf)
    os.replace(tmp, conf_path)
    with open(os.path.join(outdir, "summary.json"), "w") as fh:
        json.dump(report, fh, indent=2, ensure_ascii=False)
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--options", default="/data/options.json")
    ap.add_argument("--outdir", default="/data/eq")
    ap.add_argument("--conf", default="/etc/shairport-sync.conf")
    ap.add_argument("--state", default="/data/eq_state.json")
    args = ap.parse_args()
    with open(args.options) as fh:
        options = json.load(fh)
    try:
        report = build(options, args.outdir, args.conf, args.state)
    except (FilterError, presets.PresetError) as exc:
        print(f"[eq] ERROR: {exc}", file=sys.stderr)
        return 2
    state = "ON" if report["eq_on"] else "OFF (flat at the same level)"
    preset = f" (preset: {report['preset']})" if report.get("preset") else ""
    print(f"[eq] {len(report['filters'])} filter(s) loaded{preset}, EQ {state}; switchable live from Home Assistant")
    for fs, info in report["per_rate"].items():
        print(f"[eq]   {fs} Hz: max boost {info['max_boost_db']} dB, preamp {info['preamp_db']} dB, IR {info['ir_ms']} ms")
    print("[eq] EQ response (dB): " + ", ".join(f"{k} Hz {v:+.1f}" for k, v in report["response_db"].items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
