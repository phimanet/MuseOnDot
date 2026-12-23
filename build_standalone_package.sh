#!/usr/bin/env bash
# Builds a clean, portable Standalone All-in-One Echo Dot (2nd Gen) release ZIP (no personal secrets)
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT_DIR="$ROOT/exports"
TS="$(date +%Y%m%d_%H%M%S)"
OUT_ZIP="$OUT_DIR/MuseDot_Standalone_AllInOne_${TS}.zip"
mkdir -p "$OUT_DIR"

STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
PKG="$STAGE/MuseDot_Standalone_AllInOne"
mkdir -p "$PKG/standalone-dot" "$PKG/dot-assets" "$PKG/dot-web" "$PKG/pinlock"

cp "$ROOT/standalone-dot/convert_standalone_dot.sh" "$PKG/standalone-dot/"
cp "$ROOT/standalone-dot/README.md" "$PKG/standalone-dot/"
cp "$ROOT/pair_muse.sh" "$PKG/"
cp "$ROOT/dot-assets/dotdot-aarch64" \
   "$ROOT/dot-assets/dotdot-bridge.initd" \
   "$ROOT/dot-assets/dotdot-satellite.initd" \
   "$ROOT/dot-assets/libsherpa-onnx-c-api.so" \
   "$ROOT/dot-assets/kws-model.tar.bz2" \
   "$ROOT/dot-assets/musegadget.tar.gz" \
   "$PKG/dot-assets/"
cp "$ROOT/dot-web/biscuit-q-web.py" \
   "$ROOT/dot-web/biscuit-q-web.initd" \
   "$ROOT/dot-web/biscuit-ip-announce.sh" \
   "$PKG/dot-web/"
cp "$ROOT/pinlock/biscuit-pinlock.py" \
   "$ROOT/pinlock/biscuit-pinlock.initd" \
   "$PKG/pinlock/"
chmod +x "$PKG/standalone-dot/convert_standalone_dot.sh" "$PKG/pair_muse.sh"

(cd "$STAGE" && zip -rq "$OUT_ZIP" "MuseDot_Standalone_AllInOne")
echo "BUILT_STANDALONE_PACKAGE=$OUT_ZIP"
ls -lh "$OUT_ZIP"
