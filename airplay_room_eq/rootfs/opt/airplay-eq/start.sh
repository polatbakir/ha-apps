#!/bin/sh
# AirPlay 2 Room EQ: generate config + EQ impulse responses, then run avahi, nqptp and shairport-sync.
set -eu

log() { echo "[airplay-eq] $*"; }
export XDG_RUNTIME_DIR=/tmp

mkdir -p /data/eq
if ! python3 /opt/airplay-eq/eqgen.py --options /data/options.json --outdir /data/eq --conf /etc/shairport-sync.conf; then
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

log "Starting shairport-sync (AirPlay 2)"
exec /usr/local/bin/shairport-sync -c /etc/shairport-sync.conf
