#!/bin/bash
# Mic watchdog for the Jarvis satellite.
#
# The reSpeaker XVF3800 can wedge its USB capture stream (symptom: the
# satellite sits "waiting for 'Hey Jarvis'" forever while the kernel floods
# retire_capture_urb errors and every capture stream delivers zero frames).
# A soft USB reset does not clear it; a firmware REBOOT via xvf_host does.
#
# This script records a short clip from the source the satellite listens on.
# If two attempts in a row deliver no audio data, it reboots the XVF3800,
# restarts the user audio stack, and restarts jarvis-satellite.

set -u

SOURCE=jarvis_aec_microphone
JARVIS_UID=1000
XVF_HOST=/opt/jarvis-satellite/respeaker_xvf3800/host_control/rpi_64bit/xvf_host
TAG=jarvis-mic-watchdog
# 3s at 16kHz mono s16le is ~96000 bytes of payload; require at least 1s worth.
MIN_BYTES=32000

log() {
    logger -t "$TAG" "$1"
    echo "$1"
}

# Only check while the satellite is meant to be running; if the operator
# stopped it on purpose, a silent mic is expected and none of our business.
if ! systemctl is-active --quiet jarvis-satellite.service; then
    exit 0
fi

capture_ok() {
    local f size
    f=$(mktemp /run/jarvis-mic-watchdog.XXXXXX.wav)
    chown "$JARVIS_UID" "$f"
    sudo -u "#$JARVIS_UID" \
        env XDG_RUNTIME_DIR=/run/user/$JARVIS_UID \
            PULSE_SERVER=unix:/run/user/$JARVIS_UID/pulse/native \
        timeout 8 parecord --device="$SOURCE" \
            --format=s16le --rate=16000 --channels=1 "$f" >/dev/null 2>&1
    size=$(stat -c%s "$f" 2>/dev/null || echo 0)
    rm -f "$f"
    [ "$size" -ge "$MIN_BYTES" ]
}

if capture_ok; then
    exit 0
fi

log "no audio from $SOURCE; retrying before recovery"
sleep 5

if capture_ok; then
    log "second capture attempt succeeded; no action taken"
    exit 0
fi

log "microphone is silent; rebooting XVF3800 and restarting audio stack"

"$XVF_HOST" --use usb REBOOT 1 || log "xvf_host REBOOT failed (continuing)"
sleep 10

systemctl --user -M "jarvis@" restart pipewire pipewire-pulse wireplumber || \
    log "user audio stack restart failed (continuing)"
sleep 3

systemctl restart jarvis-satellite.service
sleep 10

if capture_ok; then
    log "recovery succeeded; microphone is delivering audio again"
else
    log "recovery FAILED; microphone still silent after XVF3800 reboot"
    exit 1
fi
