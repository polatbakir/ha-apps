#!/usr/bin/env python3
"""Write a 3 s, 440 Hz, -12 dBFS stereo test tone (48 kHz, 16-bit) with 50 ms fades."""
import math
import struct
import sys
import wave

fs, secs, amp = 48000, 3.0, 10 ** (-12 / 20)
n, fade = int(fs * secs), int(fs * 0.05)
frames = bytearray()
for i in range(n):
    g = min(1.0, i / fade, (n - 1 - i) / fade)
    v = int(32767 * amp * g * math.sin(2 * math.pi * 440 * i / fs))
    frames += struct.pack("<hh", v, v)
with wave.open(sys.argv[1], "wb") as w:
    w.setnchannels(2)
    w.setsampwidth(2)
    w.setframerate(fs)
    w.writeframes(bytes(frames))
