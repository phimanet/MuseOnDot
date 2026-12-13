#!/bin/sh
# Speaks the Echo Dot's Wi-Fi IP address out loud when unconfigured (fresh setup / after handoff reset),
# or anytime when called with --force.
set -eu

FORCE=0
if [ "${1:-}" = "--force" ]; then
  FORCE=1
fi

is_configured() {
  [ -s /var/lib/dotdot/.env ] || return 1
  [ -f /var/lib/dotdot/config.local.toml ] || return 1
  grep -qE '^bridge_url\s*=\s*"ws://[^"]+"' /var/lib/dotdot/config.local.toml
}

if [ "$FORCE" -eq 0 ] && is_configured; then
  exit 0
fi

# Wait up to 45s for wlan0 to receive an IPv4 address
IP=""
i=0
while [ "$i" -lt 45 ]; do
  IP="$(ip -4 addr show wlan0 2>/dev/null | awk '/inet / {sub(/\/.*/, "", $2); print $2; exit}')"
  if [ -n "$IP" ]; then
    break
  fi
  i=$((i + 1))
  sleep 1
done

[ -n "$IP" ] || exit 0
command -v espeak-ng >/dev/null 2>&1 || exit 0
command -v pw-cat >/dev/null 2>&1 || exit 0

SPOKEN_IP="$(printf '%s' "$IP" | sed 's/\./ dot /g; s/\([0-9]\)/\1 /g')"
MSG="Connected to Wi-Fi. Open setup page at ${SPOKEN_IP}, port 8 0 9 0."

speak_once() {
  XDG_RUNTIME_DIR=/run/pipewire espeak-ng -s 145 --stdout "$MSG" 2>/dev/null \
    | XDG_RUNTIME_DIR=/run/pipewire pw-cat --playback - >/dev/null 2>&1 || true
}

speak_once
if [ "$FORCE" -eq 0 ]; then
  sleep 2
  speak_once
fi
