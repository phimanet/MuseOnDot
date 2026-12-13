#!/usr/bin/env bash
set -euo pipefail

STATE_DIR="$HOME/.config/dotdot/musegadget"
mkdir -p "$STATE_DIR"
chmod 700 "$STATE_DIR"

read -rsp 'Paste your NEW Muse SDK token (mgst_..., input is hidden) and press Enter: ' muse_token
printf '\n'
if [ -z "$muse_token" ]; then
  echo "Error: empty token. Aborting."
  exit 1
fi
printf '%s\n' "$muse_token" > "$STATE_DIR/sdk_token"
unset muse_token
chmod 600 "$STATE_DIR/sdk_token"
echo "Saved NEW SDK token to $STATE_DIR/sdk_token (mode 0600)."

echo ""
echo "Opening 10-minute Bluetooth LE pairing window (--force to replace previous pairing)..."
echo "In the Muse mobile app: tap Add device -> choose MuseGadgetXXXXXX -> Confirm -> pick your current network."
echo ""
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MUSEGADGET_STATE_DIR="$STATE_DIR" \
  "$SCRIPT_DIR/musegadget-venv/bin/musegadget" pair --force --timeout 600

echo ""
echo "Restarting dotdot-bridge.service to load the new credentials..."
systemctl --user restart dotdot-bridge.service || true
echo "Done! New pairing is active."
