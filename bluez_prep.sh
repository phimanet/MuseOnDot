#!/usr/bin/env bash
set -euo pipefail

# 1. Ensure ExchangeMTU = 256 under [GATT] in /etc/bluetooth/main.conf
if ! grep -qE '^\s*ExchangeMTU\s*=' /etc/bluetooth/main.conf; then
  sed -i '/^\[GATT\]/a ExchangeMTU = 256' /etc/bluetooth/main.conf
else
  sed -i 's/^\s*ExchangeMTU\s*=.*/ExchangeMTU = 256/' /etc/bluetooth/main.conf
fi

# 2. Disable BlueZ battery plugin via systemd drop-in (prevents iPhone bonding drop)
mkdir -p /etc/systemd/system/bluetooth.service.d
cat >/etc/systemd/system/bluetooth.service.d/muse-no-battery.conf <<'EOF'
[Service]
ExecStart=
ExecStart=/usr/libexec/bluetooth/bluetoothd --noplugin=battery
EOF

systemctl daemon-reload
systemctl restart bluetooth
sleep 2
systemctl is-active bluetooth
echo "BlueZ configured (ExchangeMTU=256, --noplugin=battery) and restarted."
