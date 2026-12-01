#!/usr/bin/env bash
# The Zoom SDK needs an audio device even though audio is exchanged as raw data.
set -euo pipefail

mkdir -p /var/run/dbus
[[ -f /var/lib/dbus/machine-id ]] || dbus-uuidgen > /var/lib/dbus/machine-id
pgrep -x dbus-daemon > /dev/null || dbus-daemon --config-file=/usr/share/dbus-1/system.conf

usermod -G pulse-access,audio root
rm -rf /var/run/pulse /var/lib/pulse /root/.config/pulse
mkdir -p /root/.config/pulse && cp -r /etc/pulse/* /root/.config/pulse/
pulseaudio -D --exit-idle-time=-1 --system --disallow-exit
pactl load-module module-null-sink sink_name=SpeakerOutput > /dev/null
pactl set-default-sink SpeakerOutput
pactl set-default-source SpeakerOutput.monitor
printf '[General]\nsystem.audio.type=default\n' > /root/.config/zoomus.conf

exec /opt/venv/bin/stevin-zoom "$@"
