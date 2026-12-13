#!/usr/bin/env bash
set -euo pipefail
umask 077

DATA_DIR="${DOTDOT_DATA_DIR:-/app/data}"
MUSE_DIR="$DATA_DIR/musegadget"
CFG_FILE="$DATA_DIR/config.local.toml"
ENV_FILE="$DATA_DIR/dotdot.env"

mkdir -p "$DATA_DIR" "$MUSE_DIR" "$DATA_DIR/.config/dotdot" "${DOTDOT_BACKUP_DIR:-/app/backups}"
chmod 700 "$MUSE_DIR"

# Link ~/.config/dotdot/musegadget and daily_sidechat.json so dotdot + ensure_daily_sidechat.py share /app/data
ln -sfn "$MUSE_DIR" "$DATA_DIR/.config/dotdot/musegadget"
touch "$DATA_DIR/daily_sidechat.json"
chmod 600 "$DATA_DIR/daily_sidechat.json"
ln -sfn "$DATA_DIR/daily_sidechat.json" "$DATA_DIR/.config/dotdot/daily_sidechat.json"

# 1. Auto-generate a strong 32-byte DOTDOT_TOKEN if missing
if [ ! -s "$ENV_FILE" ]; then
  TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
  printf 'DOTDOT_TOKEN=%s\n' "$TOKEN" > "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  echo "[entrypoint] Generated new 32-byte DOTDOT_TOKEN in $ENV_FILE (mode 0600)"
fi

# 2. Create clean default config.local.toml if missing
if [ ! -s "$CFG_FILE" ]; then
  cat > "$CFG_FILE" <<EOF
[bridge]
host = "0.0.0.0"
port = ${DOTDOT_WS_PORT:-8765}
auth_token_env = "DOTDOT_TOKEN"
backend = "muse-gadget-call"
idle_timeout_sec = 90
max_call_duration_sec = 1800

[bridge.routes]

[backends.muse_gadget_call]
state_dir = "$MUSE_DIR"
vm_id = ""
thread_id = ""
app_id = "hatch-web"
sdk_token_env = "MUSEGADGET_SDK_TOKEN"
half_duplex = false
speaking_rms_threshold = 220.0
speaking_hold_ms = 250
EOF
  chmod 644 "$CFG_FILE"
  echo "[entrypoint] Created default config at $CFG_FILE"
fi

# 3. Hand off to bridge_web.py which supervises dotdot-bridge, daily side-chat rollover, and serves the Web GUI on :8766
exec python3 /app/bridge_web.py
