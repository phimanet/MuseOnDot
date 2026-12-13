#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

mkdir -p data backups certs firmware-cache dot-factory-backups
chmod 700 data

# Auto-generate .env with a random internal Bridge <-> Flasher shared secret on first run
if [ ! -f .env ]; then
  SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
  cat > .env <<EOF
TZ=America/Los_Angeles
BRIDGE_PUBLIC_HOST=
FLASHER_INTERNAL_SECRET=${SECRET}
# Optional HTTPS (drop HomeLab CA cert.pem + key.pem into ./certs/ and uncomment):
# TLS_CERT_FILE=/app/certs/cert.pem
# TLS_KEY_FILE=/app/certs/key.pem
EOF
  chmod 600 .env
  echo "[start.sh] Created .env with random internal bridge-to-flasher secret (mode 0600)."
fi

if [ -d /dev/bus/usb ]; then
  echo "[start.sh] USB bus detected (/dev/bus/usb) — starting All-in-One Bridge + USB Echo Dot Converter..."
  exec docker compose -f docker-compose.yml -f docker-compose.usb.yml up -d --build
else
  echo "[start.sh] No USB bus detected (Proxmox LXC mode) — starting Bridge + Wi-Fi Auto-Provisioner..."
  exec docker compose -f docker-compose.yml up -d --build
fi
