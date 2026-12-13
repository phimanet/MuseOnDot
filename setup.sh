#!/usr/bin/env bash
# ==============================================================================
# Muse on Echo Dot — 1-Command Guided Setup for Everyday Linux Users
# ==============================================================================
# Automates USB prep, Bluetooth Muse pairing, and Docker Bridge startup so a
# novice never has to hunt for hidden config files or run multiple scripts.
set -euo pipefail
cd "$(dirname "$0")"

echo ""
echo "=========================================================="
echo "   🎙️  Muse on Echo Dot (2nd Gen) — Easy Guided Setup"
echo "=========================================================="
echo ""

# 1. Check Docker
if ! command -v docker >/dev/null 2>&1; then
  echo "❌ Docker is not installed yet on this computer."
  echo "   Install it in one line by running:"
  echo "     curl -fsSL https://get.docker.com | sudo sh && sudo usermod -aG docker \$USER"
  echo "   Then log out, log back in, and run ./setup.sh again."
  exit 1
fi

# 2. Automatic USB & Bluetooth prep (only asks for sudo if needed)
echo "Step 1 of 3: Preparing USB & Bluetooth permissions (may ask for your computer password)..."
if [ -x ./host_prep.sh ]; then
  sudo ./host_prep.sh || true
fi
if [ -d /sys/class/bluetooth ] && [ -x ./bluez_prep.sh ]; then
  sudo ./bluez_prep.sh || true
fi
echo "✅ Computer is ready!"
echo ""

# 3. Optional guided Meta Muse pairing (auto-imports into Docker Bridge — no manual file hunting!)
BRIDGE_MUSE_DIR="./docker-bridge/data/musegadget"
mkdir -p "$BRIDGE_MUSE_DIR"
chmod 700 "./docker-bridge/data" "$BRIDGE_MUSE_DIR"

if [ ! -f "$BRIDGE_MUSE_DIR/pairing.json" ] && [ -d /sys/class/bluetooth ]; then
  echo "Step 2 of 3: Connect to your Meta Muse phone app"
  echo "  1. On your phone, open the Muse app -> Settings -> Devices -> Developer mode -> turn ON 'Allow community devices'."
  echo "  2. Open https://gadgets.muse.ai/settings/sdk-tokens and create a free SDK token."
  echo ""
  read -rp "Do you want to pair Meta Muse right now? [Y/n]: " ans
  ans="${ans:-Y}"
  if [[ "$ans" =~ ^[Yy]$ ]]; then
    ./pair_muse.sh
    # Auto-copy the 3 pairing files into the Docker Bridge data folder (mode 0600)
    LOCAL_MUSE="$HOME/.config/dotdot/musegadget"
    for f in identity.json pairing.json sdk_token; do
      if [ -f "$LOCAL_MUSE/$f" ]; then
        install -m 600 "$LOCAL_MUSE/$f" "$BRIDGE_MUSE_DIR/$f"
      fi
    done
    echo "✅ Meta Muse paired and automatically linked to your Bridge!"
  else
    echo "ℹ️  No problem — you can upload your Muse files later in the web page."
  fi
else
  echo "Step 2 of 3: Meta Muse pairing already present (or no Bluetooth on this host — upload in the web page)."
fi
echo ""

# 4. Start the All-in-One Docker Bridge + Echo Dot Converter
echo "Step 3 of 3: Starting the All-in-One Bridge & Echo Dot Converter (first build takes ~2 minutes)..."
./docker-bridge/start.sh

LAN_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
LAN_IP="${LAN_IP:-localhost}"

echo ""
echo "=========================================================="
echo "  🎉 ALL SET! Open this page in your web browser:"
echo ""
echo "     👉  http://${LAN_IP}:8766"
echo ""
echo "  First-time login:  admin  /  admin"
echo "  (The page will immediately ask you to create your own"
echo "   username and password, then walk you through converting"
echo "   your Echo Dot with clicks — no more terminal needed!)"
echo "=========================================================="
echo ""
