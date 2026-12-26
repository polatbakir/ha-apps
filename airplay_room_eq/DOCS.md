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

## EQ panel

Open **Z337 EQ** in the Home Assistant sidebar (or the app's **Open web UI**). It shows:

- the EQ curve, with a numbered point per filter: drag a point to change its frequency
  and gain, double-tap an empty spot to add a filter, and set Q with the slider (or the
  mouse wheel);
- the room measurement and the room with the EQ applied, to see what the EQ corrects;
- every saved preset, including the earlier EQ versions. **Çal** plays a preset at once.

Edits play when you press **Uygula** (apply), or after every change with **Canlı** (live)
on. Nothing restarts: the app writes new impulse responses and Shairport Sync switches
to them, at the same level. Save the playing filters as a new preset, or over the preset
they came from.

The panel's choice survives restarts. If you change **EQ filters** in the Configuration
tab, those filters win at the next start and are added as a preset.

The sensor `sensor.z337_eq_preset` shows the playing preset and its filters.

## EQ filters option

Filters can also be pasted into **EQ filters**, one per line; restart the app after.
Lines exported from REW ("Export filter settings as text") or Equalizer APO work unchanged.
Supported types: PK (peaking), LS/LSC and HS/HSC (shelves), HP/LP (high and low pass),
NO (notch). The filters become a minimum-phase FIR filter that Shairport Sync
convolves in real time, at 44.1 kHz and 48 kHz.

The log shows the net response at standard frequencies after every start.

The preamp is the **Preamp** option (or a preset's own preamp), lowered further when the
filters boost, so the EQ can't clip.

## Switching the EQ from Home Assistant

The EQ can be switched on and off live, without restarting the app. Call the
`hassio.app_stdin` action with this app and `input: eq_on`, `eq_off` or `eq_toggle`,
for example from an automation driven by an `input_boolean`. Off plays flat at the same
level, so the volume doesn't jump. The choice survives restarts until you change the
**EQ on** option. The panel's switch keeps `input_boolean.z337_eq` in step.

`input: "preset:4 · Punchy"` plays a saved preset by name; `preset:4` plays the preset whose
name starts with "4 ".

## Music lights

WiZ bulbs follow the music this app plays. In the panel, press **Ampulleri bul**, pick bulbs
(**Hangisi?** blinks one), then switch **Müzik ışıkları** on.

Modes:

- **Akıllı** (auto): kicks and snares flash, melody and bass move the light in between, breaks
  get darker and drops burst. With two or more bulbs, each gets its own colors and part, and
  the arrangement changes every 32 beats: kick against snare, ping-pong, swapped, and all
  together after a drop. Songs without beats get slow movement instead.
- **Kulüp** (club): harder and whiter hits; colors jump on the beat.
- **Akış** (flow): no flashes, only slow color and brightness.
- **Nabız** (pulse): bulbs keep their own color; only brightness follows the kick.

**Albüm kapağı** takes the colors from the playing song's cover, sent by the iPhone over AirPlay
(neon until a cover arrives). Bulbs can be named and given a fixed role.

If one bulb reacts later than the other, give the faster one some **Ek gecikme** (extra delay).

Good to know:

- Off by default, and off again after every app restart. While it is off, the sound is not
  analyzed and nothing is sent to the bulbs.
- Only bulbs that are switched on take part; one switched on later joins within seconds. Six
  seconds after the music stops, their previous look comes back.
- Switching any light off or toggling it through Home Assistant ends the mode.
- The app reads PulseAudio's monitor of the output (no microphone) and talks to the bulbs
  over UDP port 38899, so **Allow Local Communication** must be on in the WiZ app.
- Matter bulbs report every change to Home Assistant, so the recorder writes several rows a second
  while the lights play. For daily use, exclude those lights from the recorder.
- Beats flash under 3 times a second. Don't use it around people with photosensitive epilepsy.

From Home Assistant: `hassio.app_stdin` with `input: lights_on`, `lights_off` or
`lights_toggle`, or an object to set anything:

```yaml
action: hassio.app_stdin
data:
  app: <this app>
  input:
    lights: {on: true, mode: club, palette: neon, depth: 80}
```

Modes: auto, club, flow, pulse. Palettes: cover, neon, sunset, ocean, forest, fire, rainbow.
If `input_boolean.z337_lights` exists, the app keeps it in step.

## Volume

**Volume curve** `flat` makes every step of the iPhone or Apple TV volume change the level
by the same number of dB. **Volume range** sets the span from the lowest step to the
highest; 40 dB suits speakers that have their own volume knob.
