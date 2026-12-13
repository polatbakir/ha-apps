#!/bin/sh
# AirPlay 2 Room EQ: generate config + EQ impulse responses, then run avahi, nqptp and shairport-sync.
set -eu

log() { echo "[airplay-eq] $*"; }
export XDG_RUNTIME_DIR=/tmp

mkdir -p /data/eq
if ! python3 /opt/airplay-eq/eqgen.py --options /data/options.json --outdir /data/eq --conf /etc/shairport-sync.conf --state /data/eq_state.json; then
    log "The EQ filters could not be read. Fix them in the app's Configuration tab and restart."
    exit 1
fi

# mDNS: advertise only on the LAN interface (not on Docker bridges or Tailscale),
# under its own host name so it never collides with homeassistant.local.
IFACE="$(ip -4 route show default 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "dev") { print $(i + 1); exit }}')"
log "Advertising on interface: ${IFACE:-all}"
cat > /etc/avahi/avahi-daemon.conf <<EOF
[server]
host-name=airplay-room-eq
use-ipv4=yes
use-ipv6=yes
${IFACE:+allow-interfaces=$IFACE}
ratelimit-interval-usec=1000000
ratelimit-burst=1000

[wide-area]
enable-wide-area=no

[publish]
publish-hinfo=no
publish-workstation=no
EOF

mkdir -p /run/dbus /var/run/avahi-daemon
rm -f /run/dbus/dbus.pid /run/dbus/pid /var/run/avahi-daemon/pid
dbus-uuidgen --ensure
dbus-daemon --system
avahi-daemon --daemonize --no-chroot

# nqptp provides the PTP clock AirPlay 2 needs (UDP 319/320 on the host network).
/usr/local/bin/nqptp &

i=0
while [ ! -f /var/run/avahi-daemon/pid ]; do
    i=$((i + 1))
    if [ "$i" -gt 30 ]; then
        log "avahi-daemon did not start within 30 s"
        exit 1
    fi
    sleep 1
done

opt() { python3 -c 'import json, sys; print(json.load(open("/data/options.json")).get(sys.argv[1], sys.argv[2]))' "$1" "$2"; }

# The MacBook's headphone jack can report "unplugged" even with a cable in, and PulseAudio
# then plays to the internal speakers and mutes the jack. Pin the port the speakers are on.
SINK="$(awk -F'= *' '/^default-sink/ {gsub(/[[:space:]]+$/, "", $2); print $2}' /etc/pulse/client.conf 2>/dev/null || true)"
[ -n "$SINK" ] || SINK="$(pactl get-default-sink 2>/dev/null || true)"
PORT="$(opt output_port headphones)"
if [ "$PORT" != "auto" ] && [ -n "$SINK" ]; then
    if pactl set-sink-port "$SINK" "analog-output-$PORT" 2>/tmp/port.err; then
        log "Output port on $SINK set to $PORT"
    else
        log "Could not set port $PORT on $SINK: $(cat /tmp/port.err)"
    fi
fi

# Diagnostics: show where PulseAudio will send the audio, and whether that output is muted.
if command -v pactl >/dev/null 2>&1; then
    log "PulseAudio client config: $(grep -v '^#' /etc/pulse/client.conf 2>/dev/null | grep . | tr '\n' ' ')"
    pactl info 2>&1 | grep -E 'Server (Name|Version)|Default Sink' | sed 's/^/[pa] /' || true
    pactl list sinks 2>&1 | grep -E '^Sink #|^[[:space:]]+(State|Name|Mute|Volume|Active Port):|^[[:space:]]+[a-z0-9-]+-output-[a-z0-9-]+:' | sed 's/^[[:space:]]*/[pa] /' || true
fi

if [ "$(opt test_tone False)" = "True" ]; then
    log "Playing a 3 s test tone (440 Hz, -12 dBFS) on the selected output"
    python3 /opt/airplay-eq/tone.py /tmp/test-tone.wav
    if paplay /tmp/test-tone.wav; then log "Test tone finished"; else log "Test tone FAILED (paplay exit $?)"; fi
fi

# Visual EQ panel (Ingress) + live control. Home Assistant's hassio.app_stdin writes
# eq_on / eq_off / eq_toggle / preset:<name> to our stdin, which the panel server reads.
exec 3<&0
python3 /opt/airplay-eq/server.py <&3 &
exec 3<&-

log "Starting shairport-sync (AirPlay 2)"
exec /usr/local/bin/shairport-sync -c /etc/shairport-sync.conf </dev/null
