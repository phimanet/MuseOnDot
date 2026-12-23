#!/usr/bin/env bash
# ==============================================================================
# Muse on Echo Dot (2nd Gen) — True Standalone All-in-One Converter
# Houses the Meta Muse Relay (dotdot bridge) + Muse Token + Wake Word + AEC
# DIRECTLY ON THE ECHO DOT ITSELF (127.0.0.1:8765) — zero server or PC needed
# after conversion!
# ==============================================================================
set -euo pipefail
export PATH="$HOME/.platform-tools/platform-tools:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
ASSETS_DIR="$ROOT_DIR/dot-assets"
WEB_DIR="$ROOT_DIR/dot-web"
PINLOCK_DIR="$ROOT_DIR/pinlock"
WORK_DIR="$HOME/MuseDot_Standalone"
FW_DIR="$WORK_DIR/firmware"
BKP_DIR="$HOME/EchoDot_Backups"
mkdir -p "$FW_DIR" "$BKP_DIR"

FIREOS_NAME="update-kindle-biscuit_puffin-NS6574_user_7623_0013121734532.bin"
FIREOS_URL="https://d1s31zyz7dcc2d.cloudfront.net/2026/8/3/f49aaff7-dd63-4d9c-9e9a-c17498267de5/${FIREOS_NAME}"
FIREOS_SHA="64ab6d2dd85f8093abdd62c275d229c7e9fdd68e4d46892b48bdbd1d100d46d8"
PMOS_BASE="https://github.com/liamtw22/pmaports-biscuit/releases/download/v1.0"

step_usb_convert() {
  echo ""
  echo "=============================================================="
  echo "  ✨ Step 1 — Convert Stock Echo Dot (2nd Gen) over USB"
  echo "=============================================================="
  echo ""
  if ! command -v adb >/dev/null 2>&1 || ! command -v fastboot >/dev/null 2>&1; then
    echo "Installing adb & fastboot..."
    sudo apt-get update -qq && sudo apt-get install -y -qq android-tools-adb android-tools-fastboot curl sshpass
  fi
  if ! command -v uvx >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
  fi
  echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="1949", MODE="0666", GROUP="plugdev"
SUBSYSTEM=="usb", ATTR{idVendor}=="0e8d", MODE="0666", GROUP="plugdev"
SUBSYSTEM=="usb", ATTR{idVendor}=="18d1", MODE="0666", GROUP="plugdev"' | sudo tee /etc/udev/rules.d/51-amazon-echo.rules >/dev/null
  sudo udevadm control --reload-rules && sudo udevadm trigger

  echo "[1/5] Downloading & verifying firmware files..."
  if [ ! -f "$FW_DIR/$FIREOS_NAME" ] || ! echo "$FIREOS_SHA  $FW_DIR/$FIREOS_NAME" | sha256sum -c - >/dev/null 2>&1; then
    curl -fL --retry 3 -o "$FW_DIR/$FIREOS_NAME.tmp" "$FIREOS_URL"
    echo "$FIREOS_SHA  $FW_DIR/$FIREOS_NAME.tmp" | sha256sum -c -
    mv -f "$FW_DIR/$FIREOS_NAME.tmp" "$FW_DIR/$FIREOS_NAME"
  fi
  for f in SHA256SUMS amazon-biscuit-backup.zip pmos-amazon-biscuit-v1.0.zip; do
    if [ ! -f "$FW_DIR/$f" ]; then
      curl -fL --retry 3 -o "$FW_DIR/$f.tmp" "$PMOS_BASE/$f"
      mv -f "$FW_DIR/$f.tmp" "$FW_DIR/$f"
    fi
  done
  (cd "$FW_DIR" && sha256sum -c --ignore-missing SHA256SUMS)
  echo "  ✅ All firmware SHA-256 checksums verified!"

  echo ""
  if adb get-state </dev/null 2>/dev/null | grep -qx "recovery"; then
    echo "[2/5] ✅ Echo Dot is already in TWRP recovery — continuing!"
  else
    echo "[2/5] READY FOR YOUR ECHO DOT!"
    echo "  👉 1. Unplug the Echo Dot."
    echo "  👉 2. PRESS AND HOLD the Action button (•) on top."
    echo "  👉 3. Plug the micro-USB data cable into this computer."
    echo "  👉 4. Release the Action button when the light ring turns GREEN."
    echo "     (If previously unlocked, hold '+' Volume Up for ~10s instead.)"
    echo ""
    uvx firebreak@latest twrp --force --verbose </dev/null
  fi

  adb wait-for-recovery </dev/null
  sleep 3
  SERIAL="$(adb shell getprop ro.serialno </dev/null | tr -d '\r\n')"
  echo "  ✅ Connected to Echo Dot in TWRP (Serial: $SERIAL)"

  echo "[3/5] Flashing Fire OS 6 (7623) to Slot B & Slot A (DO NOT UNPLUG)..."
  adb push "$FW_DIR/$FIREOS_NAME" /sdcard/update-7623.zip
  adb shell twrp install /sdcard/update-7623.zip
  echo "  Rebooting TWRP for second slot (~40 seconds — please wait)..."
  adb reboot recovery
  sleep 8
  adb wait-for-recovery </dev/null
  sleep 3
  adb shell twrp install /sdcard/update-7623.zip
  adb shell rm -f /sdcard/update-7623.zip

  echo "[4/5] Backing up original factory firmware to $BKP_DIR/$SERIAL ..."
  adb push "$FW_DIR/amazon-biscuit-backup.zip" /tmp/amazon-biscuit-backup.zip
  adb shell twrp install /tmp/amazon-biscuit-backup.zip
  mkdir -p "$BKP_DIR/$SERIAL"
  adb pull "/sdcard/biscuit-backup/$SERIAL/." "$BKP_DIR/$SERIAL/"
  adb shell touch "/sdcard/biscuit-backup/$SERIAL/COPIED"
  adb shell rm -f /tmp/amazon-biscuit-backup.zip
  echo "  ✅ Factory backup saved to $BKP_DIR/$SERIAL"

  echo "[5/5] Installing postmarketOS v1.0 (DO NOT UNPLUG)..."
  adb push "$FW_DIR/pmos-amazon-biscuit-v1.0.zip" /tmp/pmos-amazon-biscuit-v1.0.zip
  adb shell twrp install /tmp/pmos-amazon-biscuit-v1.0.zip
  adb reboot

  echo ""
  echo "=============================================================="
  echo "  🎉 OS CONVERSION COMPLETE!"
  echo "  Next:"
  echo "  1. Unplug USB and plug your Echo Dot into wall power."
  echo "  2. On your phone, join 'biscuit-XXXX' Wi-Fi, set your Dot"
  echo "     username/password, and join your home Wi-Fi."
  echo "  3. Run this script again and pick [2] Standalone All-in-One Setup!"
  echo "=============================================================="
}

step_provision_standalone() {
  echo ""
  echo "=============================================================="
  echo "  🚀 Step 2 — Install Standalone All-in-One Muse Relay on Dot"
  echo "=============================================================="
  echo ""
  if ! command -v sshpass >/dev/null 2>&1; then
    sudo apt-get update -qq && sudo apt-get install -y -qq sshpass
  fi

  read -rp "Echo Dot IP address (e.g. 192.168.1.50): " DOT_IP
  read -rp "Echo Dot username [user]: " DOT_USER
  DOT_USER="${DOT_USER:-user}"
  read -rsp "Echo Dot password: " DOT_PASS
  echo ""
  read -rp "Wake words [hello muse, hey muse]: " WAKE_WORDS
  WAKE_WORDS="${WAKE_WORDS:-hello muse, hey muse}"
  read -rp "Room / Device Name [echo-dot-standalone]: " DEV_ID
  DEV_ID="${DEV_ID:-echo-dot-standalone}"
  read -rp "Path to Muse credentials folder (containing identity.json & pairing.json) [leave blank to upload later via :8090]: " MUSE_SRC

  LOCAL_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
  SSH_OPTS="-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=8"

  echo "[1/4] Uploading Standalone Muse binaries, wake-word model & Web UI to $DOT_IP ..."
  sshpass -p "$DOT_PASS" scp $SSH_OPTS \
    "$ASSETS_DIR/dotdot-aarch64" \
    "$ASSETS_DIR/dotdot-bridge.initd" \
    "$ASSETS_DIR/dotdot-satellite.initd" \
    "$ASSETS_DIR/libsherpa-onnx-c-api.so" \
    "$ASSETS_DIR/kws-model.tar.bz2" \
    "$ASSETS_DIR/musegadget.tar.gz" \
    "$WEB_DIR/biscuit-q-web.py" \
    "$WEB_DIR/biscuit-q-web.initd" \
    "$PINLOCK_DIR/biscuit-pinlock.py" \
    "$PINLOCK_DIR/biscuit-pinlock.initd" \
    "$WEB_DIR/biscuit-ip-announce.sh" \
    "${DOT_USER}@${DOT_IP}:/tmp/"

  if [ -n "$MUSE_SRC" ] && [ -f "$MUSE_SRC/identity.json" ] && [ -f "$MUSE_SRC/pairing.json" ]; then
    echo "[2/4] Uploading Meta Muse credentials (mode 0600)..."
    sshpass -p "$DOT_PASS" scp $SSH_OPTS \
      "$MUSE_SRC/identity.json" "$MUSE_SRC/pairing.json" \
      "${DOT_USER}@${DOT_IP}:/tmp/"
    if [ -f "$MUSE_SRC/sdk_token" ]; then
      sshpass -p "$DOT_PASS" scp $SSH_OPTS "$MUSE_SRC/sdk_token" "${DOT_USER}@${DOT_IP}:/tmp/"
    fi
    HAS_MUSE=1
  else
    echo "[2/4] Skipping Muse credential upload (you can upload anytime at http://${DOT_IP}:8090)."
    HAS_MUSE=0
  fi

  echo "[3/4] Installing Standalone Bridge (127.0.0.1:8765), Satellite, AEC & Web GUI (:8090)..."
  sshpass -p "$DOT_PASS" ssh $SSH_OPTS "${DOT_USER}@${DOT_IP}" "sh -s" <<EOF
set -eu
echo "$DOT_PASS" | sudo -S true 2>/dev/null || true
sudo mkdir -p /var/lib/dotdot/models /var/lib/dotdot/musegadget /var/lib/dotdot/pylibs /etc/dotdot
sudo chmod 700 /var/lib/dotdot/musegadget
sudo tar -xzf /tmp/musegadget.tar.gz -C /var/lib/dotdot/pylibs/
sudo apk add --no-cache py3-cryptography py3-websockets >/dev/null 2>&1 || true

sudo install -m 755 /tmp/dotdot-aarch64 /var/lib/dotdot/dotdot
sudo install -m 755 /tmp/libsherpa-onnx-c-api.so /usr/local/lib/libsherpa-onnx-c-api.so
sudo tar -xjf /tmp/kws-model.tar.bz2 -C /var/lib/dotdot/models/

sudo install -m 755 /tmp/dotdot-bridge.initd /etc/init.d/dotdot-bridge
sudo install -m 755 /tmp/dotdot-satellite.initd /etc/init.d/dotdot-satellite
sudo install -m 755 /tmp/biscuit-q-web.py /usr/local/bin/biscuit-q-web.py
sudo install -m 755 /tmp/biscuit-q-web.initd /etc/init.d/biscuit-q-web
sudo install -m 755 /tmp/biscuit-pinlock.py /usr/local/bin/biscuit-pinlock.py
sudo install -m 755 /tmp/biscuit-pinlock.initd /etc/init.d/biscuit-pinlock
sudo install -m 755 /tmp/biscuit-ip-announce.sh /usr/local/bin/biscuit-ip-announce.sh

printf 'DOTDOT_TOKEN=%s\n' "$LOCAL_TOKEN" | sudo tee /var/lib/dotdot/.env >/dev/null
sudo chmod 600 /var/lib/dotdot/.env

cat <<'BRCFG' | sudo tee /var/lib/dotdot/bridge.toml >/dev/null
[bridge]
listen_addr = "127.0.0.1:8765"
auth_token_env = "DOTDOT_TOKEN"
default_backend = "muse-gadget-call"

[backends.muse_gadget_call]
enabled = true
state_dir = "/var/lib/dotdot/musegadget"
vm_id = ""
app_id = "hatch-web"
sdk_token_env = "MUSEGADGET_SDK_TOKEN"
half_duplex = false
speaking_rms_threshold = 220.0
speaking_hold_ms = 250
BRCFG
sudo chmod 600 /var/lib/dotdot/bridge.toml

cat <<SATCFG | sudo tee /var/lib/dotdot/config.local.toml >/dev/null
# Standalone All-in-One Echo Dot (On-Dot Relay on 127.0.0.1:8765)
[satellite]
device_id = "${DEV_ID}"
bridge_url = "ws://127.0.0.1:8765/ws"
assistant_mic_sock = "/run/biscuit-mic/call.sock"
call_mic_sock = "/run/biscuit-mic/call.sock"
ring_control_fifo = "/run/biscuit-ring/control"
mute_state_file = "/run/biscuit-audio/muted"
pipewire_runtime_dir = "/run/pipewire"
enable_action_button = true
enable_wake_word = true
wake_word_model = "/var/lib/dotdot/models/sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01"
wake_word_phrase = "${WAKE_WORDS}"
wake_word_threshold = 0.12
wake_word_score = 2.5
wake_word_threads = 2
play_earcons = true
SATCFG
sudo chmod 600 /var/lib/dotdot/config.local.toml
printf 'AUTO_LOCK_MINUTES=15\n' | sudo tee /etc/dotdot/pinlock.conf >/dev/null

if [ "$HAS_MUSE" = "1" ]; then
  sudo install -m 600 /tmp/identity.json /var/lib/dotdot/musegadget/identity.json
  sudo install -m 600 /tmp/pairing.json /var/lib/dotdot/musegadget/pairing.json
  [ -f /tmp/sdk_token ] && sudo install -m 600 /tmp/sdk_token /var/lib/dotdot/musegadget/sdk_token
fi

rm -f /tmp/dotdot-aarch64 /tmp/dotdot-bridge.initd /tmp/dotdot-satellite.initd \
      /tmp/libsherpa-onnx-c-api.so /tmp/kws-model.tar.bz2 /tmp/musegadget.tar.gz \
      /tmp/biscuit-q-web.py /tmp/biscuit-q-web.initd \
      /tmp/biscuit-pinlock.py /tmp/biscuit-pinlock.initd \
      /tmp/biscuit-ip-announce.sh /tmp/identity.json /tmp/pairing.json /tmp/sdk_token

for svc in biscuit-pinlock biscuit-q-web dotdot-bridge dotdot-satellite; do
  sudo rc-update add "\$svc" default 2>/dev/null || true
done
sudo rc-service biscuit-pinlock restart || true
sudo rc-service biscuit-q-web restart || true
if [ "$HAS_MUSE" = "1" ]; then
  sudo rc-service dotdot-bridge restart || true
fi
sudo rc-service dotdot-satellite restart || true

echo "[4/4] Hardening: disabling SSH on Echo Dot..."
sudo rc-update del sshd default 2>/dev/null || true
nohup sh -c "sleep 2 && sudo rc-service sshd stop" >/dev/null 2>&1 &
EOF

  echo ""
  echo "=============================================================="
  echo "  🎉 STANDALONE ALL-IN-ONE ECHO DOT READY!"
  echo ""
  echo "  • Admin & PWA Page: http://${DOT_IP}:8090"
  echo "  • On-Dot Muse Relay: 127.0.0.1:8765 (Zero external server needed!)"
  echo "  • Wake Word: ${WAKE_WORDS} (Hardware AEC + Full-Duplex enabled)"
  if [ "$HAS_MUSE" = "0" ]; then
    echo "  • Next: Unlock the Dot (Mic, +, +, −), open http://${DOT_IP}:8090,"
    echo "    and upload your Muse credentials in the Standalone Relay card!"
  else
    echo "  • Muse credentials installed! Unlock (Mic, +, +, −) and talk!"
  fi
  echo "=============================================================="
}

echo ""
echo "=============================================================="
echo "  🎙️  Muse on Echo Dot (2nd Gen) — Standalone All-in-One"
echo "=============================================================="
echo "  [1] Convert stock Echo Dot (2nd Gen) over USB (postmarketOS)"
echo "  [2] Finish Standalone All-in-One Setup over Wi-Fi (On-Dot Relay)"
echo "  [3] Pair a fresh Meta Muse account/device over Bluetooth LE"
echo ""
read -rp "Choose an option [1-3]: " CHOICE
case "$CHOICE" in
  1) step_usb_convert ;;
  2) step_provision_standalone ;;
  3) "$ROOT_DIR/pair_muse.sh" ;;
  *) echo "Invalid choice."; exit 1 ;;
esac
