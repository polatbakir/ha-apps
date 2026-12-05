# AirPlay 2 Room EQ

An AirPlay 2 receiver (Shairport Sync 5.6.3 with NQPTP) that applies a room-correction
parametric EQ, then plays through the output chosen in this app's **Audio** panel
(for example the headphone jack wired to the speakers).

## Use

1. In the **Audio** panel, pick the output your speakers are on, then start the app.
2. On the iPhone or the Apple TV, choose the AirPlay speaker named in **AirPlay name**.
   On the Apple TV, set it as the default in Settings → Video and Audio → Audio Output.
3. Keep the speakers' own volume and bass knobs fixed once the EQ is set: the EQ
   assumes the level the measurement was made at.

## EQ

Paste filters into **EQ filters**, one per line, and restart the app. Lines exported
from REW ("Export filter settings as text") or Equalizer APO work unchanged.
Supported types: PK (peaking), LS/LSC and HS/HSC (shelves), HP/LP (high and low pass),
NO (notch). The filters become a minimum-phase FIR filter that Shairport Sync
convolves in real time, at 44.1 kHz and 48 kHz.

The log shows the net response at standard frequencies after every start. Turn
**EQ on** off to compare against flat sound.

The preamp is automatic: the whole signal is lowered by the largest boost, so the EQ
can't clip. Turn the speakers up to make up the level.
