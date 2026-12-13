#!/usr/bin/env bash
# Build a 100% self-contained, secret-free portable package for:
#   "Muse on Echo Dot (2nd Gen) — Docker Version"
# Copy the resulting .zip to any Proxmox LXC or Linux Docker host, unzip, and run:
#   cd MuseDot_Docker_Version/docker-bridge && ./start.sh
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
OUT_DIR="$ROOT/exports"
mkdir -p "$OUT_DIR"

STAMP="$(date +%Y%m%d_%H%M%S)"
PKG_NAME="MuseDot_Docker_Version"
OUT_ZIP="$OUT_DIR/${PKG_NAME}_${STAMP}.zip"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
STAGE="$TMP_DIR/$PKG_NAME"
mkdir -p "$STAGE"

# Copy clean source & provisioning assets (zero secrets, zero personal logs, zero build target/)
cp "$ROOT/docker-bridge/README.md" "$STAGE/README.md"
cp "$ROOT/ensure_daily_sidechat.py" "$ROOT/setup.sh" "$ROOT/host_prep.sh" "$ROOT/bluez_prep.sh" "$ROOT/pair_muse.sh" "$STAGE/"
cp -r "$ROOT/pinlock" "$STAGE/pinlock"
cp -r "$ROOT/dot-web" "$STAGE/dot-web"
cp -r "$ROOT/dot-assets" "$STAGE/dot-assets"

# Copy docker-bridge without any local runtime volumes or .env
mkdir -p "$STAGE/docker-bridge"
for item in Dockerfile docker-compose.yml docker-compose.usb.yml entrypoint.sh bridge_web.py start.sh .env.example README.md flasher; do
  cp -r "$ROOT/docker-bridge/$item" "$STAGE/docker-bridge/$item"
done

# Copy patched dotdot Rust source without target/ or .git/
mkdir -p "$STAGE/dotdot"
tar -C "$ROOT/dotdot" --exclude='./target' --exclude='./.git' -cf - . | tar -C "$STAGE/dotdot" -xf -

# Strip any __pycache__ / *.pyc
find "$STAGE" -type d -name '__pycache__' -exec rm -rf {} + 2>/dev/null || true
find "$STAGE" -type f -name '*.pyc' -delete 2>/dev/null || true

# Write manifest.json with file count & SHA-256 checksums
python3 - "$STAGE" "$STAMP" <<'PY'
import hashlib, json, sys
from pathlib import Path
stage = Path(sys.argv[1])
stamp = sys.argv[2]
files = {}
for p in sorted(stage.rglob("*")):
    if p.is_file():
        rel = str(p.relative_to(stage))
        h = hashlib.sha256()
        with p.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        files[rel] = {"bytes": p.stat().st_size, "sha256": h.hexdigest()}
manifest = {
    "package": "Muse on Echo Dot (2nd Gen) — Docker Version",
    "created_at": stamp,
    "secrets_included": False,
    "file_count": len(files),
    "files": files,
}
(stage / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
PY

(cd "$TMP_DIR" && zip -qr "$OUT_ZIP" "$PKG_NAME")
chmod 644 "$OUT_ZIP"
echo "BUILT_PACKAGE=$OUT_ZIP"
ls -lh "$OUT_ZIP"
