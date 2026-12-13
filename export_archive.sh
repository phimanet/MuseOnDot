#!/usr/bin/env bash
# 1-Click Portable Archive Export for Muse_on_Dot (disaster recovery & Proxmox LXC migration)
# Usage:
#   ./export_archive.sh                   # exports configs, scripts, patch & LOG.md (no secrets)
#   ./export_archive.sh --include-secrets # also bundles .env, musegadget creds & Dot factory backup (mode 0600)
set -euo pipefail
umask 077

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
EXPORT_DIR="$ROOT/exports"
TS="$(date +%Y%m%d_%H%M%S)"
INCLUDE_SECRETS=0
if [ "${1:-}" = "--include-secrets" ]; then
  INCLUDE_SECRETS=1
fi

mkdir -p "$EXPORT_DIR"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

mkdir -p "$STAGE/scripts" "$STAGE/bridge" "$STAGE/systemd"
cp "$ROOT/LOG.md" "$STAGE/"
cp "$ROOT/.gitignore" "$STAGE/"
for s in host_prep.sh bluez_prep.sh pair_muse.sh ensure_daily_sidechat.py export_archive.sh; do
  [ -f "$ROOT/$s" ] && cp "$ROOT/$s" "$STAGE/scripts/"
done
[ -d "$ROOT/pinlock" ] && cp -r "$ROOT/pinlock" "$STAGE/pinlock"
[ -d "$ROOT/dot-web" ] && cp -r "$ROOT/dot-web" "$STAGE/dot-web"
[ -d "$ROOT/docker-bridge" ] && cp -r "$ROOT/docker-bridge" "$STAGE/docker-bridge"
[ -d "$ROOT/dot-assets" ] && cp -r "$ROOT/dot-assets" "$STAGE/dot-assets"
[ -f "$ROOT/dotdot-bridge/config.local.toml" ] && cp "$ROOT/dotdot-bridge/config.local.toml" "$STAGE/bridge/"
for u in dotdot-bridge.service dotdot-daily-sidechat.service dotdot-daily-sidechat.timer; do
  [ -f "$HOME/.config/systemd/user/$u" ] && cp "$HOME/.config/systemd/user/$u" "$STAGE/systemd/"
done
git -C "$ROOT/dotdot" diff > "$STAGE/dotdot-custom.patch" 2>/dev/null || true

if [ "$INCLUDE_SECRETS" -eq 1 ]; then
  mkdir -p "$STAGE/secrets/musegadget"
  [ -f "$ROOT/dotdot-bridge/.env" ] && cp "$ROOT/dotdot-bridge/.env" "$STAGE/secrets/dotdot-bridge.env"
  [ -f "$HOME/.config/dotdot/daily_sidechat.json" ] && cp "$HOME/.config/dotdot/daily_sidechat.json" "$STAGE/secrets/"
  for f in identity.json pairing.json sdk_token; do
    [ -f "$HOME/.config/dotdot/musegadget/$f" ] && cp "$HOME/.config/dotdot/musegadget/$f" "$STAGE/secrets/musegadget/"
  done
  if [ -d "$ROOT/backups/biscuit-backup" ]; then
    cp -r "$ROOT/backups/biscuit-backup" "$STAGE/biscuit-backup"
  fi
fi

# Generate manifest.json with SHA-256 checksums
python3 - "$STAGE" "$TS" "$INCLUDE_SECRETS" <<'PY'
import hashlib, json, os, sys
from pathlib import Path

stage = Path(sys.argv[1])
ts = sys.argv[2]
include_secrets = sys.argv[3] == "1"
files = {}
for p in sorted(stage.rglob("*")):
    if p.is_file() and p.name != "manifest.json":
        h = hashlib.sha256(p.read_bytes()).hexdigest()
        files[str(p.relative_to(stage))] = {"bytes": p.stat().st_size, "sha256": h}

manifest = {
    "project": "Muse_on_Dot",
    "schema_version": 1,
    "exported_at": ts,
    "includes_secrets": include_secrets,
    "file_count": len(files),
    "files": files,
}
(stage / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
PY

SUFFIX="config"
[ "$INCLUDE_SECRETS" -eq 1 ] && SUFFIX="full-with-secrets"
OUT="$EXPORT_DIR/muse_on_dot_${SUFFIX}_${TS}.zip"
python3 - "$STAGE" "$OUT" <<'PY'
import sys, zipfile
from pathlib import Path

stage = Path(sys.argv[1])
out = Path(sys.argv[2])
with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    for p in sorted(stage.rglob("*")):
        if p.is_file():
            zf.write(p, p.relative_to(stage))
PY
chmod 600 "$OUT"
echo "Exported archive (mode 0600): $OUT ($(du -h "$OUT" | cut -f1))"
