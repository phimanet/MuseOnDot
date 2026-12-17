#!/usr/bin/env python3
"""Layman-friendly Docker Bridge Web GUI + dotdot supervisor + midnight side-chat scheduler.

Security posture:
- Zero-trust local admin password (first-run setup, scrypt salted hash, mode 0600, HttpOnly SameSite=Strict session cookie).
- Strict RFC1918 / Tailscale (100.64.0.0/10) / loopback / mDNS origin check on all HTTP methods.
- Hardened security headers on every response.
- Explicit request body size limit (2 MB) and JSON/zip validation on Muse credential uploads.
- Atomic 0600 file writes with threading.RLock().
"""
from __future__ import annotations

import base64
import collections
import datetime
import hashlib
import hmac
import io
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DATA_DIR = Path(os.environ.get("DOTDOT_DATA_DIR", "/app/data"))
BACKUP_DIR = Path(os.environ.get("DOTDOT_BACKUP_DIR", "/app/backups"))
MUSE_DIR = DATA_DIR / "musegadget"
CFG_PATH = DATA_DIR / "config.local.toml"
ENV_PATH = DATA_DIR / "dotdot.env"
ADMIN_PATH = DATA_DIR / "admin.json"
DAILY_PATH = DATA_DIR / "daily_sidechat.json"
AUDIT_PATH = DATA_DIR / "audit.log"
BACKUP_TOK_PATH = DATA_DIR / "backup_upload.token"
DOT_BACKUPS_DIR = BACKUP_DIR / "dot-factory-backups"
SERIAL_RE = re.compile(r"^[A-Za-z0-9_-]{4,40}$")
MAX_FACTORY_BACKUP_BYTES = 220 * 1024 * 1024  # 220 MB streaming cap for 108 MB Dot factory zips
DAILY_SCRIPT = Path(os.environ.get("DOTDOT_DAILY_SIDECHAT_SCRIPT", "/app/ensure_daily_sidechat.py"))

WEB_PORT = int(os.environ.get("DOTDOT_WEB_PORT", "8766"))
WS_PORT = int(os.environ.get("DOTDOT_WS_PORT", "8765"))
PUBLIC_HOST_OVERRIDE = os.environ.get("BRIDGE_PUBLIC_HOST", "").strip()
FLASHER_URL = os.environ.get("FLASHER_URL", "http://muse-flasher:8767").rstrip("/")
FLASHER_SECRET = os.environ.get("FLASHER_INTERNAL_SECRET", "").strip()
TLS_CERT_FILE = os.environ.get("TLS_CERT_FILE", "").strip()
TLS_KEY_FILE = os.environ.get("TLS_KEY_FILE", "").strip()
TLS_ACTIVE = bool(TLS_CERT_FILE and TLS_KEY_FILE and Path(TLS_CERT_FILE).is_file() and Path(TLS_KEY_FILE).is_file())
MAX_BODY_BYTES = 2 * 1024 * 1024  # 2 MB ceiling

STATE_LOCK = threading.RLock()
SESSIONS: dict[str, tuple[float, bool]] = {}  # session_token -> (expires_monotonic, must_change_creds)
WEB_SETTINGS_PATH = DATA_DIR / "web_settings.json"


def get_session_timeout_min() -> int:
    try:
        if WEB_SETTINGS_PATH.is_file():
            data = json.loads(WEB_SETTINGS_PATH.read_text(encoding="utf-8"))
            return max(5, min(240, int(data.get("session_timeout_min", 15))))
    except Exception:
        pass
    return 15


def save_session_timeout_min(minutes: int) -> int:
    val = max(5, min(240, int(minutes)))
    atomic_write(WEB_SETTINGS_PATH, json.dumps({"session_timeout_min": val}, indent=2) + "\n", mode=0o600)
    return val
LOGIN_FAILURES: dict[str, list[float]] = {}  # client_ip -> list of monotonic timestamps
MAX_LOGIN_ATTEMPTS = 5
LOGIN_LOCKOUT_S = 300

BRIDGE_PROC: subprocess.Popen | None = None
BRIDGE_PAUSED = False
BRIDGE_LOGS: collections.deque[str] = collections.deque(maxlen=120)
CONNECTED_DOTS: dict[str, dict] = {}
STOP_EVENT = threading.Event()


def get_backup_upload_token() -> str:
    with STATE_LOCK:
        if BACKUP_TOK_PATH.is_file():
            tok = BACKUP_TOK_PATH.read_text(encoding="utf-8").strip()
            if len(tok) >= 24:
                return tok
        tok = secrets.token_hex(16)
        atomic_write(BACKUP_TOK_PATH, tok + "\n", mode=0o600)
        return tok


def list_dot_factory_backups() -> list[dict]:
    DOT_BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    out = []
    for p in sorted(DOT_BACKUPS_DIR.glob("*.zip"), key=lambda x: x.stat().st_mtime, reverse=True):
        st = p.stat()
        out.append({
            "serial": p.stem,
            "size_mb": round(st.st_size / (1024 * 1024), 1),
            "saved_at": datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
        })
    return out


def audit_log(event: str, client_ip: str = "", detail: str = "") -> None:
    """Append a sanitized security audit entry (never log passwords or tokens)."""
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ip_part = f" ip={client_ip}" if client_ip else ""
    det_part = f" {detail}" if detail else ""
    line = f"[{ts}] {event}{ip_part}{det_part}\n"
    try:
        with STATE_LOCK:
            AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
            lines = AUDIT_PATH.read_text(encoding="utf-8").splitlines(keepends=True) if AUDIT_PATH.is_file() else []
            lines.append(line)
            if len(lines) > 300:
                lines = lines[-300:]
            atomic_write(AUDIT_PATH, "".join(lines), mode=0o600)
    except Exception:
        pass


def is_login_rate_limited(client_ip: str) -> tuple[bool, int]:
    now = time.monotonic()
    with STATE_LOCK:
        stamps = [t for t in LOGIN_FAILURES.get(client_ip, []) if now - t < LOGIN_LOCKOUT_S]
        LOGIN_FAILURES[client_ip] = stamps
        if len(stamps) >= MAX_LOGIN_ATTEMPTS:
            wait_s = max(1, int(LOGIN_LOCKOUT_S - (now - stamps[0])))
            return True, wait_s
    return False, 0


def record_login_failure(client_ip: str) -> None:
    now = time.monotonic()
    with STATE_LOCK:
        stamps = [t for t in LOGIN_FAILURES.get(client_ip, []) if now - t < LOGIN_LOCKOUT_S]
        stamps.append(now)
        LOGIN_FAILURES[client_ip] = stamps


def clear_login_failures(client_ip: str) -> None:
    with STATE_LOCK:
        LOGIN_FAILURES.pop(client_ip, None)


def flasher_request(method: str, path: str, payload: dict | None = None, timeout: int = 8) -> tuple[int, dict]:
    """Talk to the isolated muse-flasher sidecar over the internal Docker network."""
    url = f"{FLASHER_URL}{path}"
    headers = {"Accept": "application/json"}
    if FLASHER_SECRET:
        headers["X-Flasher-Secret"] = FLASHER_SECRET
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        try:
            return err.code, json.loads(err.read().decode("utf-8"))
        except Exception:
            return err.code, {"error": str(err)}
    except Exception as exc:
        return 503, {"error": f"Flasher sidecar offline ({exc})", "offline": True}


def atomic_write(path: Path, content: bytes | str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    raw = content.encode("utf-8") if isinstance(content, str) else content
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def hash_password(username: str, password: str, salt: bytes | None = None) -> dict:
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    return {
        "username": username,
        "algo": "scrypt",
        "salt": base64.b64encode(salt).decode("ascii"),
        "hash": base64.b64encode(dk).decode("ascii"),
    }


def verify_admin_credentials(username: str, password: str) -> tuple[bool, bool]:
    """Return (valid, must_change_creds)."""
    if not ADMIN_PATH.is_file():
        # Initial first-run default credentials: admin / admin -> forces immediate credential change
        if hmac.compare_digest(username, "admin") and hmac.compare_digest(password, "admin"):
            return True, True
        return False, False
    try:
        data = json.loads(ADMIN_PATH.read_text(encoding="utf-8"))
        stored_user = str(data.get("username", "admin"))
        if not hmac.compare_digest(username, stored_user):
            return False, False
        salt = base64.b64decode(data["salt"])
        expected = base64.b64decode(data["hash"])
        dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
        return hmac.compare_digest(dk, expected), False
    except Exception:
        return False, False


def is_allowed_origin(origin: str, host_header: str) -> bool:
    if not origin:
        return True
    try:
        hostname = (urllib.parse.urlparse(origin).hostname or "").lower()
    except Exception:
        return False
    if not hostname:
        return False
    if host_header and hostname == host_header.split(":")[0].lower():
        return True
    if hostname in ("localhost", "127.0.0.1", "::1") or hostname.endswith((".local", ".lan")):
        return True
    try:
        ip = ipaddress.ip_address(hostname)
        return ip.is_loopback or ip.is_private or (ip in ipaddress.ip_network("100.64.0.0/10"))
    except ValueError:
        return False


def detect_lan_ip() -> str:
    if PUBLIC_HOST_OVERRIDE:
        return PUBLIC_HOST_OVERRIDE
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("1.1.1.1", 80))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"


def read_dotdot_token() -> str:
    if not ENV_PATH.is_file():
        return ""
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        if line.startswith("DOTDOT_TOKEN="):
            return line.split("=", 1)[1].strip()
    return ""


def get_muse_status() -> dict:
    ident_p = MUSE_DIR / "identity.json"
    pair_p = MUSE_DIR / "pairing.json"
    tok_p = MUSE_DIR / "sdk_token"
    paired = ident_p.is_file() and pair_p.is_file() and tok_p.is_file() and tok_p.stat().st_size > 0
    node_id = ""
    if pair_p.is_file():
        try:
            node_id = str(json.loads(pair_p.read_text(encoding="utf-8")).get("node_id", ""))
        except Exception:
            pass
    return {"paired": paired, "node_id": node_id}


def read_daily_sidechat() -> dict:
    if not DAILY_PATH.is_file():
        return {}
    try:
        return json.loads(DAILY_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def parse_bridge_settings() -> dict:
    raw = CFG_PATH.read_text(encoding="utf-8") if CFG_PATH.is_file() else ""
    def get_bool(key: str, default: bool) -> bool:
        m = re.search(rf"(?m)^{key}\s*=\s*(true|false)", raw)
        return (m.group(1) == "true") if m else default

    def get_int(key: str, default: int) -> int:
        m = re.search(rf"(?m)^{key}\s*=\s*(\d+)", raw)
        return int(m.group(1)) if m else default

    return {
        "half_duplex": get_bool("half_duplex", False),
        "idle_timeout_sec": get_int("idle_timeout_sec", 90),
    }


def _track_log_line(line: str) -> None:
    print(line, flush=True)
    BRIDGE_LOGS.append(line)
    # Track connected/disconnected Echo Dots from dotdot bridge logs
    m_hello = re.search(r"Satellite Hello received peer_addr=([^\s]+) client_id=(\d+) device_id=([^\s]+) .*muted=(true|false)", line)
    if m_hello:
        peer, cid, dev, muted = m_hello.groups()
        with STATE_LOCK:
            CONNECTED_DOTS[cid] = {
                "client_id": cid,
                "device_id": dev,
                "ip": peer.split(":")[0],
                "muted": muted == "true",
                "connected_at": time.strftime("%H:%M:%S"),
            }
        return
    m_disc = re.search(r"Active satellite disconnected .*client_id=(\d+)", line)
    if m_disc:
        with STATE_LOCK:
            CONNECTED_DOTS.pop(m_disc.group(1), None)


def stop_bridge_proc() -> None:
    global BRIDGE_PROC
    with STATE_LOCK:
        proc = BRIDGE_PROC
        BRIDGE_PROC = None
        CONNECTED_DOTS.clear()
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def restart_bridge_proc() -> None:
    stop_bridge_proc()


def bridge_supervisor_loop() -> None:
    global BRIDGE_PROC
    while not STOP_EVENT.is_set():
        with STATE_LOCK:
            paused = BRIDGE_PAUSED
        if paused or not get_muse_status()["paired"]:
            time.sleep(2)
            continue
        cmd = [
            "/usr/local/bin/dotdot",
            "bridge",
            "--config",
            str(CFG_PATH),
            "--dotenv",
            str(ENV_PATH),
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            with STATE_LOCK:
                BRIDGE_PROC = proc
            _track_log_line(f"{time.strftime('%H:%M:%S')} [supervisor] Started dotdot bridge (pid={proc.pid})")
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.rstrip("\r\n")
                if line:
                    _track_log_line(line)
            proc.wait()
        except Exception as exc:
            _track_log_line(f"{time.strftime('%H:%M:%S')} [supervisor] Bridge error: {exc}")
        finally:
            with STATE_LOCK:
                if BRIDGE_PROC is not None and BRIDGE_PROC.poll() is not None:
                    BRIDGE_PROC = None
                    CONNECTED_DOTS.clear()
        if not STOP_EVENT.is_set():
            time.sleep(2)


def run_daily_sidechat(force_recreate: bool = False) -> tuple[bool, str]:
    if not get_muse_status()["paired"] or not DAILY_SCRIPT.is_file():
        return False, "Muse not paired yet"
    args = [sys.executable, str(DAILY_SCRIPT), "--no-restart", "--print-uuid"]
    if force_recreate:
        args.append("--force-recreate")
    try:
        out = subprocess.run(args, capture_output=True, text=True, timeout=25, check=False)
        if out.returncode == 0:
            return True, out.stdout.strip()
        return False, (out.stderr or out.stdout).strip()
    except Exception as exc:
        return False, str(exc)


def daily_scheduler_loop() -> None:
    last_date = ""
    while not STOP_EVENT.is_set():
        today = datetime.datetime.now().strftime("%m-%d-%Y")
        if today != last_date and get_muse_status()["paired"]:
            ok, detail = run_daily_sidechat(force_recreate=False)
            if ok:
                last_date = today
                _track_log_line(f"{time.strftime('%H:%M:%S')} [daily-chat] Active Echo {today} -> {detail}")
        STOP_EVENT.wait(30)


def handle_muse_upload(payload: dict) -> dict:
    """Accept JSON dict with either zip_base64 OR raw identity_json / pairing_json / sdk_token."""
    files_to_save: dict[str, bytes] = {}
    if payload.get("zip_base64"):
        raw_zip = base64.b64decode(payload["zip_base64"])
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
            for info in zf.infolist():
                base = os.path.basename(info.filename)
                if base in ("identity.json", "pairing.json", "sdk_token"):
                    files_to_save[base] = zf.read(info)
    else:
        for field, fname in (
            ("identity_json", "identity.json"),
            ("pairing_json", "pairing.json"),
            ("sdk_token", "sdk_token"),
        ):
            val = payload.get(field)
            if isinstance(val, str) and val.strip():
                files_to_save[fname] = (val.strip() + "\n").encode("utf-8")

    missing = [f for f in ("identity.json", "pairing.json", "sdk_token") if f not in files_to_save]
    if missing:
        raise ValueError(f"Missing required files: {', '.join(missing)}")

    # Validate JSON structure before touching disk
    ident = json.loads(files_to_save["identity.json"].decode("utf-8"))
    pair = json.loads(files_to_save["pairing.json"].decode("utf-8"))
    if not isinstance(ident, dict) or not isinstance(pair, dict) or "access_token" not in pair:
        raise ValueError("Invalid identity.json or pairing.json format")

    with STATE_LOCK:
        MUSE_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(MUSE_DIR, 0o700)
        for fname, data in files_to_save.items():
            atomic_write(MUSE_DIR / fname, data, mode=0o600)

    restart_bridge_proc()
    run_daily_sidechat(force_recreate=False)
    return get_muse_status()


def build_export_archive(include_secrets: bool = False) -> bytes:
    buf = io.BytesIO()
    entries: dict[str, bytes] = {}
    if CFG_PATH.is_file():
        entries["config.local.toml"] = CFG_PATH.read_bytes()
    if DAILY_PATH.is_file():
        entries["daily_sidechat.json"] = DAILY_PATH.read_bytes()
    if include_secrets:
        if ENV_PATH.is_file():
            entries["secrets/dotdot.env"] = ENV_PATH.read_bytes()
        for fname in ("identity.json", "pairing.json", "sdk_token"):
            p = MUSE_DIR / fname
            if p.is_file():
                entries[f"secrets/musegadget/{fname}"] = p.read_bytes()

    manifest = {
        "app": "muse-dot-bridge",
        "schema_version": 1,
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "includes_secrets": include_secrets,
        "files": {
            name: {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in sorted(entries.items())
        },
    }
    entries["manifest.json"] = (json.dumps(manifest, indent=2) + "\n").encode("utf-8")
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in sorted(entries.items()):
            zf.writestr(name, data)
    return buf.getvalue()


FLASH_DOT_SH = r"""#!/usr/bin/env bash
# ==============================================================================
# Muse on Echo Dot (2nd Gen) — 1-Line Standalone USB OS Converter
# Run this on ANY Linux PC where your Echo Dot 2nd Gen is plugged in via USB.
# Zero secrets, zero git clone, zero Docker required on the flashing PC.
# ==============================================================================
set -euo pipefail
export PATH="$HOME/.platform-tools/platform-tools:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
trap 'rc=$?; echo ""; echo "❌ Flasher stopped unexpectedly on line $LINENO (exit code $rc)."; echo "   Do not panic — check the message above or re-run the command."; exit $rc' ERR

WORK_DIR="$HOME/MuseDot_Flasher"
FW_DIR="$WORK_DIR/firmware"
BKP_DIR="$HOME/EchoDot_Backups"
mkdir -p "$FW_DIR" "$BKP_DIR"

FIREOS_NAME="update-kindle-biscuit_puffin-NS6574_user_7623_0013121734532.bin"
FIREOS_URL="https://d1s31zyz7dcc2d.cloudfront.net/2026/8/3/f49aaff7-dd63-4d9c-9e9a-c17498267de5/${FIREOS_NAME}"
FIREOS_SHA="64ab6d2dd85f8093abdd62c275d229c7e9fdd68e4d46892b48bdbd1d100d46d8"
PMOS_BASE="https://github.com/liamtw22/pmaports-biscuit/releases/download/v1.0"

echo ""
echo "=============================================================="
echo "  ✨ Echo Dot (2nd Gen) — Guided USB OS Converter"
echo "=============================================================="
echo ""

# 1. Install udev rules & stop ModemManager (asks sudo once if needed)
echo "[1/6] Checking USB permissions & tools..."
if [ ! -f /etc/udev/rules.d/51-echo-dot.rules ]; then
  echo "  Installing USB rules (may ask for your Linux password)..."
  sudo tee /etc/udev/rules.d/51-echo-dot.rules >/dev/null <<'UDEV'
SUBSYSTEM=="usb", ATTR{idVendor}=="1949", MODE="0660", GROUP="plugdev", TAG+="uaccess"
SUBSYSTEM=="usb", ATTR{idVendor}=="18d1", ATTR{idProduct}=="4ee2", MODE="0660", GROUP="plugdev", TAG+="uaccess"
SUBSYSTEM=="usb", ATTR{idVendor}=="18d1", ATTR{idProduct}=="d001", MODE="0660", GROUP="plugdev", TAG+="uaccess"
SUBSYSTEM=="usb", ATTR{idVendor}=="0bb4", ATTR{idProduct}=="0c01", MODE="0660", GROUP="plugdev", TAG+="uaccess"
SUBSYSTEM=="usb", ATTR{idVendor}=="0e8d", ATTR{idProduct}=="0003", MODE="0660", GROUP="plugdev", TAG+="uaccess"
SUBSYSTEM=="usb", ATTR{idVendor}=="0e8d", ATTR{idProduct}=="201c", MODE="0660", GROUP="plugdev", TAG+="uaccess"
SUBSYSTEM=="tty", ATTRS{idVendor}=="0e8d", ATTRS{idProduct}=="0003", MODE="0660", GROUP="plugdev", TAG+="uaccess"
UDEV
  sudo udevadm control --reload-rules && sudo udevadm trigger || true
fi
sudo systemctl stop ModemManager 2>/dev/null || true

if ! command -v adb >/dev/null 2>&1 || ! command -v fastboot >/dev/null 2>&1; then
  echo "  Installing adb & fastboot..."
  sudo apt-get update -qq && sudo apt-get install -y -qq android-tools-adb android-tools-fastboot curl
fi
if ! command -v uvx >/dev/null 2>&1; then
  export PATH="$HOME/.local/bin:$PATH"
  if ! command -v uvx >/dev/null 2>&1; then
    echo "  Installing uv (for firebreak)..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
  fi
fi

# 2. Download & SHA-256 verify firmware
echo "[2/6] Verifying firmware files (cached in $FW_DIR)..."
if [ ! -f "$FW_DIR/$FIREOS_NAME" ] || ! echo "$FIREOS_SHA  $FW_DIR/$FIREOS_NAME" | sha256sum -c - >/dev/null 2>&1; then
  echo "  Downloading Fire OS 6 (build 7623, ~108 MB)..."
  curl -fL --retry 3 -o "$FW_DIR/$FIREOS_NAME.tmp" "$FIREOS_URL"
  echo "$FIREOS_SHA  $FW_DIR/$FIREOS_NAME.tmp" | sha256sum -c -
  mv -f "$FW_DIR/$FIREOS_NAME.tmp" "$FW_DIR/$FIREOS_NAME"
fi
for f in SHA256SUMS amazon-biscuit-backup.zip pmos-amazon-biscuit-v1.0.zip; do
  if [ ! -f "$FW_DIR/$f" ]; then
    echo "  Downloading $f..."
    curl -fL --retry 3 -o "$FW_DIR/$f.tmp" "$PMOS_BASE/$f"
    mv -f "$FW_DIR/$f.tmp" "$FW_DIR/$f"
  fi
done
(cd "$FW_DIR" && sha256sum -c --ignore-missing SHA256SUMS)
echo "  ✅ All firmware SHA-256 checksums verified!"

# 3. Unlock & enter TWRP via firebreak (skip if already in TWRP recovery)
echo ""
if adb get-state </dev/null 2>/dev/null | grep -qx "recovery"; then
  echo "[3/6] ✅ Echo Dot is already in TWRP recovery — continuing!"
else
  echo "[3/6] READY FOR YOUR ECHO DOT!"
  echo "  👉 1. Unplug the Echo Dot."
  echo "  👉 2. PRESS AND HOLD the Action button (•) on top."
  echo "  👉 3. Plug the micro-USB data cable into this computer."
  echo "  👉 4. Release the Action button when the light ring turns GREEN."
  echo "     (If this Dot was previously unlocked, hold '+' Volume Up for ~10s instead.)"
  echo ""
  uvx firebreak@latest twrp --force --verbose </dev/null
fi

echo "  Waiting for TWRP recovery over USB..."
adb wait-for-recovery </dev/null
sleep 3
SERIAL="$(adb shell getprop ro.serialno </dev/null | tr -d '\r\n')"
echo "  ✅ Connected to Echo Dot in TWRP (Serial: $SERIAL)"

# 4. Flash Fire OS 6 build 7623 to BOTH slots (B and A)
echo "[4/6] Flashing Fire OS 6 (7623) to Slot B & Slot A (DO NOT UNPLUG)..."
adb push "$FW_DIR/$FIREOS_NAME" /sdcard/update-7623.zip
adb shell twrp install /sdcard/update-7623.zip
echo "  Rebooting TWRP to flash the second slot (~40 seconds — please wait)..."
adb reboot recovery
sleep 8
adb wait-for-recovery
sleep 3
adb shell twrp install /sdcard/update-7623.zip
adb shell rm -f /sdcard/update-7623.zip

# 5. Mandatory Factory Backup
echo "[5/6] Backing up original factory firmware & earcons to $BKP_DIR/$SERIAL ..."
adb push "$FW_DIR/amazon-biscuit-backup.zip" /tmp/amazon-biscuit-backup.zip
adb shell twrp install /tmp/amazon-biscuit-backup.zip
mkdir -p "$BKP_DIR/$SERIAL"
adb pull "/sdcard/biscuit-backup/$SERIAL/." "$BKP_DIR/$SERIAL/"
adb shell touch "/sdcard/biscuit-backup/$SERIAL/COPIED"
adb shell rm -f /tmp/amazon-biscuit-backup.zip
echo "  ✅ Factory backup saved locally to $BKP_DIR/$SERIAL"

# Auto-upload zipped factory backup to the Bridge Server if BRIDGE_BASE & UPLOAD_TOKEN are provided
BRIDGE_BASE="__BRIDGE_BASE__"
UPLOAD_TOKEN="__UPLOAD_TOKEN__"
if [ -n "$BRIDGE_BASE" ] && [ -n "$UPLOAD_TOKEN" ]; then
  echo "  ☁️  Uploading factory backup ($SERIAL.zip) to your Bridge Server..."
  ZIP_TMP="/tmp/dot_bkp_${SERIAL}.zip"
  rm -f "$ZIP_TMP"
  python3 -c "
import os, zipfile
src = '$BKP_DIR/$SERIAL'
with zipfile.ZipFile('$ZIP_TMP', 'w', zipfile.ZIP_DEFLATED) as zf:
    for root, _, files in os.walk(src):
        for fn in files:
            full = os.path.join(root, fn)
            zf.write(full, os.path.relpath(full, src))
"
  if curl -kfsS -X POST --data-binary "@$ZIP_TMP" \
      -H "Content-Type: application/zip" \
      "${BRIDGE_BASE}/api/factory-backup/upload?serial=${SERIAL}&token=${UPLOAD_TOKEN}" >/dev/null; then
    echo "  ✅ Factory backup safely saved on your Bridge Server (available for 1-line Stock Restore)!"
  else
    echo "  ⚠️  Could not upload backup to Bridge Server (local copy is still safe in $BKP_DIR/$SERIAL)."
  fi
  rm -f "$ZIP_TMP"
fi

# 6. Install postmarketOS v1.0 & Reboot
echo "[6/6] Installing postmarketOS v1.0 (DO NOT UNPLUG)..."
adb push "$FW_DIR/pmos-amazon-biscuit-v1.0.zip" /tmp/pmos-amazon-biscuit-v1.0.zip
adb shell twrp install /tmp/pmos-amazon-biscuit-v1.0.zip
adb reboot

echo ""
echo "=============================================================="
echo "  🎉 OS CONVERSION COMPLETE!"
echo ""
echo "  Next Steps:"
echo "  1. Unplug USB and plug your Echo Dot into wall power."
echo "  2. On your phone, join the open 'biscuit-XXXX' Wi-Fi network,"
echo "     set your Dot username/password, and join your home Wi-Fi."
echo "  3. Return to your Bridge Web GUI and run Step B (🚀 Finish Dot Setup)!"
echo "=============================================================="
echo ""
"""

RESTORE_DOT_SH = r"""#!/usr/bin/env bash
# ==============================================================================
# Muse on Echo Dot (2nd Gen) — 1-Line Restore Back to Stock Amazon Alexa
# Downloads your Echo Dot's saved factory backup from your Bridge Server,
# restores the stock partition layout, and flashes stock Amazon Fire OS 6.
# ==============================================================================
set -euo pipefail
export PATH="$HOME/.platform-tools/platform-tools:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
trap 'rc=$?; echo ""; echo "❌ Restore stopped on line $LINENO (exit code $rc)."; exit $rc' ERR

SERIAL="__SERIAL__"
BRIDGE_BASE="__BRIDGE_BASE__"
UPLOAD_TOKEN="__UPLOAD_TOKEN__"
WORK_DIR="$HOME/MuseDot_Flasher"
FW_DIR="$WORK_DIR/firmware"
RESTORE_DIR="$WORK_DIR/restore_${SERIAL}"
mkdir -p "$FW_DIR" "$RESTORE_DIR"

FIREOS_NAME="update-kindle-biscuit_puffin-NS6574_user_7623_0013121734532.bin"
FIREOS_URL="https://d1s31zyz7dcc2d.cloudfront.net/2026/8/3/f49aaff7-dd63-4d9c-9e9a-c17498267de5/${FIREOS_NAME}"
FIREOS_SHA="64ab6d2dd85f8093abdd62c275d229c7e9fdd68e4d46892b48bdbd1d100d46d8"
PMOS_BASE="https://github.com/liamtw22/pmaports-biscuit/releases/download/v1.0"

echo ""
echo "=============================================================="
echo "  ♻️  Echo Dot (2nd Gen) — Restore Back to Stock Amazon Alexa"
echo "  Target Serial: $SERIAL"
echo "=============================================================="
echo ""

echo "[1/5] Downloading saved factory backup ($SERIAL.zip) from your Bridge Server..."
ZIP_LOCAL="$WORK_DIR/${SERIAL}.zip"
curl -kfsSL -o "$ZIP_LOCAL" "${BRIDGE_BASE}/api/factory-backup/download?serial=${SERIAL}&token=${UPLOAD_TOKEN}"
rm -rf "$RESTORE_DIR" && mkdir -p "$RESTORE_DIR"
python3 -m zipfile -e "$ZIP_LOCAL" "$RESTORE_DIR"
echo "  ✅ Factory backup extracted!"

echo "[2/5] Verifying stock restore files..."
if [ ! -f "$FW_DIR/$FIREOS_NAME" ] || ! echo "$FIREOS_SHA  $FW_DIR/$FIREOS_NAME" | sha256sum -c - >/dev/null 2>&1; then
  curl -fL --retry 3 -o "$FW_DIR/$FIREOS_NAME.tmp" "$FIREOS_URL"
  echo "$FIREOS_SHA  $FW_DIR/$FIREOS_NAME.tmp" | sha256sum -c -
  mv -f "$FW_DIR/$FIREOS_NAME.tmp" "$FW_DIR/$FIREOS_NAME"
fi
for f in SHA256SUMS amazon-biscuit-stock-restore.zip; do
  if [ ! -f "$FW_DIR/$f" ]; then
    curl -fL --retry 3 -o "$FW_DIR/$f.tmp" "$PMOS_BASE/$f"
    mv -f "$FW_DIR/$f.tmp" "$FW_DIR/$f"
  fi
done
(cd "$FW_DIR" && sha256sum -c --ignore-missing SHA256SUMS)

echo ""
echo "[3/5] READY FOR YOUR ECHO DOT ($SERIAL)!"
echo "  👉 1. Unplug the Echo Dot."
echo "  👉 2. PRESS AND HOLD the '+' (Volume Up) button on top."
echo "  👉 3. Plug the micro-USB data cable into this computer."
echo "  👉 4. Hold '+' for ~5 seconds until the ring turns solid blue, then release."
echo ""
adb wait-for-recovery
sleep 3
GOT_SERIAL="$(adb shell getprop ro.serialno | tr -d '\r\n')"
if [ "$GOT_SERIAL" != "$SERIAL" ]; then
  echo "❌ Connected Echo Dot is $GOT_SERIAL, but this restore backup belongs to $SERIAL! Stopping to keep your Dot safe."
  exit 1
fi

echo "[4/5] Restoring factory partition layout & backup (~6 minutes — DO NOT UNPLUG)..."
adb shell mkdir -p /tmp/biscuit-backup
adb push "$RESTORE_DIR" "/tmp/biscuit-backup/$SERIAL"
adb push "$FW_DIR/amazon-biscuit-stock-restore.zip" /tmp/amazon-biscuit-stock-restore.zip
adb shell twrp install /tmp/amazon-biscuit-stock-restore.zip

echo "[5/5] Formatting & flashing stock Amazon Fire OS 6 to both slots (~4 minutes — DO NOT UNPLUG)..."
adb reboot recovery
sleep 8
adb wait-for-recovery
sleep 3
adb shell twrp wipe cache
adb shell twrp format data
adb push "$FW_DIR/$FIREOS_NAME" /tmp/update.zip
adb shell twrp install /tmp/update.zip
echo "  Rebooting TWRP to flash the second slot (~40 seconds — please wait)..."
adb reboot recovery
sleep 8
adb wait-for-recovery
sleep 3
adb push "$FW_DIR/$FIREOS_NAME" /tmp/update.zip
adb shell twrp install /tmp/update.zip
adb reboot

echo ""
echo "=============================================================="
echo "  🎉 RESTORED TO 100% STOCK AMAZON ALEXA!"
echo "  Unplug USB, plug into wall power, and set up in the Alexa app."
echo "=============================================================="
echo ""
"""

HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Muse Dot Bridge — Home Voice Hub</title>
<style>
  :root {
    --bg:#0b1120; --card:#131c31; --card2:#0f172a; --border:#24324d;
    --text:#f8fafc; --muted:#94a3b8; --accent:#38bdf8; --accent2:#818cf8;
    --ok:#22c55e; --warn:#f59e0b; --err:#ef4444;
  }
  * { box-sizing:border-box; }
  body {
    margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
    background:radial-gradient(circle at top right, #172554 0%, var(--bg) 52%);
    color:var(--text); min-height:100vh; line-height:1.5;
  }
  .wrap { max-width:860px; margin:0 auto; padding:20px 16px 48px; }
  header { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; margin-bottom:20px; }
  .brand { display:flex; align-items:center; gap:12px; }
  .logo { width:44px; height:44px; border-radius:14px; background:linear-gradient(135deg,var(--accent),var(--accent2)); display:flex; align-items:center; justify-content:center; font-size:1.4rem; box-shadow:0 8px 24px rgba(56,189,248,.28); }
  h1 { margin:0; font-size:1.35rem; letter-spacing:-.01em; }
  .sub { color:var(--muted); font-size:.86rem; }
  .steps { display:grid; grid-template-columns:repeat(3,1fr); gap:10px; margin-bottom:18px; }
  .step { background:var(--card); border:1px solid var(--border); border-radius:14px; padding:12px; display:flex; align-items:center; gap:10px; }
  .step.done { border-color:rgba(34,197,94,.5); background:rgba(34,197,94,.08); }
  .badge { width:28px; height:28px; border-radius:999px; background:#1e293b; display:flex; align-items:center; justify-content:center; font-weight:700; font-size:.85rem; flex-shrink:0; }
  .step.done .badge { background:var(--ok); color:#052e16; }
  .card { background:rgba(19,28,49,.88); backdrop-filter:blur(10px); border:1px solid var(--border); border-radius:18px; padding:18px; margin-bottom:16px; box-shadow:0 12px 32px rgba(0,0,0,.22); }
  .card h2 { margin:0 0 12px; font-size:1.08rem; display:flex; align-items:center; gap:8px; }
  .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(175px,1fr)); gap:10px; }
  .stat { background:var(--card2); border:1px solid var(--border); border-radius:12px; padding:12px; }
  .stat .k { font-size:.74rem; color:var(--muted); text-transform:uppercase; letter-spacing:.05em; }
  .stat .v { font-size:1rem; font-weight:700; margin-top:4px; word-break:break-word; }
  .pill { display:inline-block; padding:3px 10px; border-radius:999px; font-size:.78rem; font-weight:700; }
  .ok { background:rgba(34,197,94,.18); color:#86efac; }
  .warn { background:rgba(245,158,11,.18); color:#fcd34d; }
  .err { background:rgba(239,68,68,.18); color:#fca5a5; }
  .copy-box { display:flex; gap:8px; align-items:center; flex-wrap:wrap; background:var(--card2); border:1px solid var(--border); border-radius:12px; padding:10px 12px; margin-top:8px; }
  .copy-val { flex:1; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:.92rem; word-break:break-all; min-width:160px; }
  button, .btn {
    display:inline-flex; align-items:center; justify-content:center; gap:6px;
    padding:10px 15px; border-radius:12px; border:1px solid var(--border);
    background:var(--card2); color:var(--text); font-size:.92rem; font-weight:600;
    cursor:pointer; text-decoration:none; min-height:44px; transition:transform .08s ease;
  }
  button:active { transform:scale(.98); }
  button.primary { background:linear-gradient(135deg,var(--accent),var(--accent2)); color:#082f49; border:none; }
  button.warn-btn { background:rgba(245,158,11,.16); color:#fcd34d; border-color:rgba(245,158,11,.45); }
  input[type=text], input[type=password], input[type=number], input[type=file] {
    width:100%; padding:11px 12px; border-radius:12px; border:1px solid var(--border);
    background:var(--card2); color:var(--text); font-size:.98rem;
  }
  label { display:block; font-size:.86rem; color:var(--muted); margin:10px 0 4px; }
  .row { display:grid; grid-template-columns:1fr 1fr; gap:12px; }
  .check { display:flex; align-items:center; gap:10px; margin-top:12px; font-size:.95rem; }
  .check input { width:20px; height:20px; }
  .hidden { display:none !important; }
  .auth-box { max-width:420px; margin:64px auto; }
  .toast { position:fixed; bottom:18px; left:50%; transform:translateX(-50%); background:var(--accent); color:#082f49; padding:10px 18px; border-radius:999px; font-weight:700; display:none; z-index:99; box-shadow:0 8px 24px rgba(0,0,0,.4); }
  .drop { border:2px dashed var(--border); border-radius:14px; padding:16px; text-align:center; background:rgba(15,23,42,.5); margin-top:10px; }
  @media (max-width:720px) { .steps, .row { grid-template-columns:1fr; } }
</style>
</head>
<body>
<div class="wrap">
  <!-- AUTH / FIRST-RUN LOGIN & FORCED CREDENTIAL CHANGE -->
  <div id="authView" class="card auth-box hidden">
    <div class="brand" style="margin-bottom:14px;">
      <div class="logo">🎙️</div>
      <div>
        <h1 id="authTitle">Muse Dot Bridge</h1>
        <div class="sub" id="authSub">Sign in to manage your Echo Dot bridge</div>
      </div>
    </div>
    <div id="defaultCredsBanner" class="stat hidden" style="margin-bottom:12px;border-color:rgba(56,189,248,.45);background:rgba(56,189,248,.08);">
      <div class="k" style="color:var(--accent);">First-Time Default Login</div>
      <div class="v" style="font-size:.92rem;font-weight:500;">Username: <code>admin</code> &nbsp;•&nbsp; Password: <code>admin</code><br><span class="sub">You will be prompted to create your own username &amp; password right after signing in.</span></div>
    </div>
    <form onsubmit="submitAuth(event)">
      <label for="authUser" id="authUserLabel">Username</label>
      <input id="authUser" type="text" placeholder="admin" required autocomplete="username">
      <label for="authPass" id="authPassLabel">Password</label>
      <input id="authPass" type="password" placeholder="Enter password" required autocomplete="current-password">
      <div id="authConfirmWrap" class="hidden">
        <label for="authPass2">Confirm New Password</label>
        <input id="authPass2" type="password" placeholder="Re-enter new password" autocomplete="new-password">
      </div>
      <div style="margin-top:14px;">
        <button type="submit" class="primary" style="width:100%;" id="authBtn">Sign In</button>
      </div>
    </form>
  </div>

  <!-- MAIN DASHBOARD -->
  <div id="appView" class="hidden">
    <header>
      <div class="brand">
        <div class="logo">🎙️</div>
        <div>
          <h1>Muse Dot Bridge</h1>
          <div class="sub" id="hdrSub">Your Home Voice Hub for Echo Dot</div>
        </div>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <a class="btn" href="/api/export-archive">📦 Export Backup</a>
        <button type="button" onclick="signOut()">🔒 Sign Out</button>
      </div>
    </header>

    <div class="steps">
      <div class="step" id="step1"><div class="badge">1</div><div><strong>Connect Muse</strong><div class="sub">Upload pairing files</div></div></div>
      <div class="step" id="step2"><div class="badge">2</div><div><strong>Link Echo Dot</strong><div class="sub">Paste IP &amp; secret code</div></div></div>
      <div class="step" id="step3"><div class="badge">3</div><div><strong>Say "Hello Muse"</strong><div class="sub">Enjoy hands-free AI</div></div></div>
    </div>

    <div class="card">
      <h2>📊 Live Hub Status</h2>
      <div class="grid" id="statusGrid"></div>
      <div id="dotsList" style="margin-top:12px;"></div>
    </div>

    <div class="card">
      <h2>🔗 Step 2 — Link an Echo Dot (Copy &amp; Paste)</h2>
      <p class="sub" style="margin:0 0 10px;">Open your Echo Dot's setup page (<code>http://&lt;Dot-IP&gt;:8090</code>) on your phone and enter these three values:</p>
      <div class="row">
        <div class="stat"><div class="k">Bridge IP Address</div><div class="v" id="bridgeIpVal">—</div></div>
        <div class="stat"><div class="k">Bridge Port</div><div class="v" id="bridgePortVal">8765</div></div>
      </div>
      <div class="copy-box">
        <div class="copy-val" id="tokenDisplay">••••••••••••••••••••••••••••••••</div>
        <button type="button" onclick="toggleToken()">👁 Show</button>
        <button type="button" class="primary" onclick="copyToken()">📋 Copy Code</button>
        <button type="button" class="warn-btn" onclick="rotateToken()">🔄 New Code</button>
      </div>
    </div>

    <div class="card">
      <h2>✨ Step 1 — Connect to Meta Muse</h2>
      <p class="sub" style="margin:0 0 10px;">
        1. In the <strong>Muse phone app</strong>, turn on <code>Settings → Devices → Developer mode → Allow community devices</code>.<br>
        2. Get your free SDK token at <a href="https://gadgets.muse.ai/settings/sdk-tokens" target="_blank" rel="noopener" style="color:var(--accent);">gadgets.muse.ai/settings/sdk-tokens</a>.<br>
        3. Pair once on any Bluetooth PC/Mac using <code>pair_muse.sh</code>, then upload the 3 files (<code>identity.json</code>, <code>pairing.json</code>, <code>sdk_token</code>) or a <code>.zip</code> below:
      </p>
      <div class="drop">
        <input type="file" id="museFiles" multiple accept=".json,.zip,text/plain,*/*">
        <div style="margin-top:10px;">
          <button type="button" class="primary" onclick="uploadMuseFiles()">📤 Upload &amp; Connect Muse</button>
        </div>
      </div>
    </div>

    <div class="card">
      <h2>💬 Daily Side Chat &amp; Audio Settings</h2>
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:12px;">
        <div>
          <div style="font-weight:600;">Today's Muse Side Chat: <span id="dailyLabel" style="color:var(--accent);">—</span></div>
          <div class="sub">Conversations auto-group by date and roll over cleanly at midnight.</div>
        </div>
        <button type="button" onclick="recreateDailyChat()">🔄 New Chat for Today</button>
      </div>
      <div class="row">
        <div>
          <label class="check"><input type="checkbox" id="halfDuplex"> Prevent Echo Cutouts (Half-Duplex — Recommended)</label>
        </div>
        <div>
          <label for="idleTimeout">Auto-Hangup Idle Timeout (seconds)</label>
          <input type="number" id="idleTimeout" min="15" max="600" value="90">
        </div>
      </div>
      <div style="margin-top:14px;display:flex;gap:10px;flex-wrap:wrap;">
        <button type="button" class="primary" onclick="saveSettings()">💾 Save &amp; Reload Bridge</button>
        <button type="button" onclick="loadStatus()">🔄 Refresh</button>
      </div>
    </div>

    <div class="card">
      <h2>✨ Convert &amp; Provision a New Echo Dot (All-in-One)</h2>
      <p class="sub" style="margin:0 0 12px;">
        Runs in an isolated USB flasher container with <strong>zero access</strong> to your Muse tokens.
      </p>
      <div id="flasherStatusBox" class="stat" style="margin-bottom:12px;">Checking USB flasher sidecar...</div>

      <div class="row">
        <div>
          <label>Step A — Flash Stock Echo Dot 2 via USB</label>
          <p class="sub" style="margin:4px 0 10px;">
            1. Unplug the Echo Dot.<br>
            2. <strong>Hold the Action button (•)</strong> and plug USB into this host.<br>
            3. Click below and release Action when the light ring turns green.
          </p>
          <button type="button" class="primary" id="btnStartFlash" onclick="startUsbFlash()">⚡ Start USB OS Conversion</button>
          <div id="remoteFlashBox" style="display:none;margin-top:10px;padding:10px;background:#0a0f1c;border:1px solid var(--border);border-radius:10px;">
            <div style="font-size:.82rem;color:#fde68a;font-weight:700;margin-bottom:6px;">💻 Plugged into a different Linux PC? Run this 1 line there:</div>
            <div style="display:flex;gap:6px;align-items:center;">
              <code id="remoteFlashCmd" style="flex:1;font-size:.78rem;word-break:break-all;color:#7dd3fc;"></code>
              <button type="button" onclick="copyRemoteFlashCmd()" style="padding:6px 10px;font-size:.8rem;">📋 Copy</button>
            </div>
            <div class="sub" style="margin-top:6px;">Zero git clone or Docker needed on that PC — once it finishes, come back here for Step B!</div>
          </div>
        </div>
        <div>
          <label>Step B — Auto-Provision After Wi-Fi Setup</label>
          <p class="sub" style="margin:4px 0 8px;">
            After flashing, join <code>biscuit-XXXX</code> Wi-Fi on your phone, connect the Dot to your home Wi-Fi, then enter its IP below (Bridge IP &amp; Secret Code are filled automatically, and SSH is turned OFF at the end):
          </p>
          <div style="display:grid;gap:8px;">
            <div style="display:flex;gap:8px;align-items:center;">
              <input type="text" id="provDotIp" placeholder="Echo Dot IP (e.g. 192.168.1.50)" style="flex:1;">
              <button type="button" class="secondary" id="btnFindDots" onclick="discoverDots()" style="white-space:nowrap;">🔍 Find My Echo Dot</button>
            </div>
            <div id="discoveredDotsBox" style="display:none;gap:6px;flex-wrap:wrap;align-items:center;"></div>
            <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;">
              <input type="text" id="provDotUser" value="user" placeholder="Dot username">
              <input type="password" id="provDotPass" placeholder="Dot password">
            </div>
            <input type="text" id="provWakeWords" value="hello muse, hey muse" placeholder="Wake words (default: hello muse, hey muse)">
            <label class="check"><input type="checkbox" id="provDisableSsh" checked> Disable SSH automatically when finished (Recommended)</label>
            <button type="button" class="primary" id="btnStartProv" onclick="startDotProvision()">🚀 Finish Dot Setup (1-Click)</button>
          </div>
        </div>
      </div>

      <div id="flasherJobBox" style="display:none;margin-top:14px;">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
          <strong id="jobStage">Working...</strong>
          <span id="jobPct" class="pill ok">0%</span>
        </div>
        <div style="height:8px;background:#0a0f1c;border-radius:999px;overflow:hidden;border:1px solid var(--border);margin-bottom:8px;">
          <div id="jobBar" style="height:100%;width:0%;background:var(--accent);transition:width .3s;"></div>
        </div>
        <pre id="jobLogs" style="margin:0;max-height:180px;overflow:auto;background:#0a0f1c;border:1px solid var(--border);border-radius:10px;padding:10px;font-size:.78rem;color:#cbd5e1;white-space:pre-wrap;"></pre>
      </div>

      <div style="margin-top:16px;padding-top:14px;border-top:1px solid var(--border);">
        <div style="font-weight:700;margin-bottom:6px;">📦 Saved Echo Dot Factory Backups (1-Line Restore to Stock Alexa)</div>
        <div class="sub" style="margin-bottom:8px;">Every Echo Dot converted with the 1-line command automatically uploads its 108 MB factory backup here so you can return it to stock Amazon Alexa anytime.</div>
        <div id="dotBackupsList" class="sub">Checking saved backups...</div>
      </div>
    </div>

    <div class="card">
      <h2>🛡️ Security Controls &amp; Audit Log</h2>
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:12px;">
        <div>
          <div style="font-weight:600;">Master Voice Kill Switch: <span id="killSwitchStatus">—</span></div>
          <div class="sub">Instantly pause or resume all connected Echo Dots from your phone without erasing settings.</div>
        </div>
        <button type="button" id="killSwitchBtn" class="danger" onclick="toggleKillSwitch()">⏸️ Pause All Dots</button>
      </div>
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:12px;padding-top:10px;border-top:1px solid var(--border);">
        <div>
          <div style="font-weight:600;">⏱️ Web GUI Idle Auto-Logout</div>
          <div class="sub">Automatically locks this page and signs you out after inactivity.</div>
        </div>
        <div style="display:flex;gap:8px;align-items:center;">
          <select id="sessionTimeoutSel" style="padding:8px 10px;border-radius:8px;border:1px solid var(--border);background:#0c111d;color:var(--text);">
            <option value="5">5 minutes</option>
            <option value="15">15 minutes (Recommended)</option>
            <option value="30">30 minutes</option>
            <option value="60">60 minutes</option>
          </select>
          <button type="button" onclick="saveSessionTimeout()">Save</button>
        </div>
      </div>
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
        <label style="margin:0;">Recent Security Events (never logs passwords or tokens)</label>
        <button type="button" onclick="loadAuditLog()" style="padding:5px 10px;font-size:.82rem;">🔄 Refresh Log</button>
      </div>
      <pre id="auditLogBox" style="margin:0;max-height:160px;overflow:auto;background:#0a0f1c;border:1px solid var(--border);border-radius:10px;padding:10px;font-size:.78rem;color:#cbd5e1;white-space:pre-wrap;">Loading...</pre>
    </div>
  </div>
</div>
<div class="toast" id="toast"></div>
<script>
let rawToken = '';
let backupUploadToken = '';
let tokenVisible = false;
let mustChangeCreds = false;
let isDefaultInstall = false;

function escapeHtml(s) {
  return String(s ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#039;');
}
function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.display = 'block';
  setTimeout(() => { el.style.display = 'none'; }, 3000);
}
async function checkAuth() {
  const res = await fetch('/api/auth/state');
  const d = await res.json();
  isDefaultInstall = !d.configured;
  mustChangeCreds = !!d.must_change_creds;
  if (d.authenticated && !mustChangeCreds) {
    document.getElementById('authView').classList.add('hidden');
    document.getElementById('appView').classList.remove('hidden');
    loadStatus();
  } else {
    document.getElementById('appView').classList.add('hidden');
    document.getElementById('authView').classList.remove('hidden');
    document.getElementById('defaultCredsBanner').classList.toggle('hidden', !isDefaultInstall || mustChangeCreds);
    document.getElementById('authConfirmWrap').classList.toggle('hidden', !mustChangeCreds);
    if (mustChangeCreds) {
      document.getElementById('authTitle').textContent = 'Create Your Own Login';
      document.getElementById('authSub').textContent = 'Replace the default admin/admin login before using your Bridge';
      document.getElementById('authUserLabel').textContent = 'New Username';
      document.getElementById('authUser').placeholder = 'Choose a username (e.g. adminuser)';
      document.getElementById('authPassLabel').textContent = 'New Password (min 8 characters)';
      document.getElementById('authBtn').textContent = 'Save New Login & Open Hub';
    } else {
      document.getElementById('authTitle').textContent = 'Sign In to Bridge';
      document.getElementById('authSub').textContent = 'Sign in to manage your Echo Dot bridge';
      document.getElementById('authUserLabel').textContent = 'Username';
      document.getElementById('authUser').placeholder = isDefaultInstall ? 'admin' : 'Your username';
      document.getElementById('authPassLabel').textContent = 'Password';
      document.getElementById('authBtn').textContent = 'Sign In';
    }
  }
}
async function submitAuth(e) {
  e.preventDefault();
  const u = document.getElementById('authUser').value.trim();
  const p1 = document.getElementById('authPass').value;
  if (mustChangeCreds) {
    const p2 = document.getElementById('authPass2').value;
    if (u.length < 3) { toast('Username must be at least 3 characters'); return; }
    if (p1.length < 8) { toast('New password must be at least 8 characters'); return; }
    if (u.toLowerCase() === 'admin' && p1 === 'admin') { toast('Please choose a different username/password than admin/admin'); return; }
    if (p1 !== p2) { toast('Passwords do not match'); return; }
  }
  const url = mustChangeCreds ? '/api/auth/setup' : '/api/auth/login';
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username: u, password: p1 }),
  });
  const d = await res.json();
  if (!res.ok) { toast(d.error || 'Authentication failed'); return; }
  document.getElementById('authUser').value = '';
  document.getElementById('authPass').value = '';
  document.getElementById('authPass2').value = '';
  checkAuth();
}
async function signOut() {
  await fetch('/api/auth/logout', { method: 'POST' });
  checkAuth();
}
async function loadStatus() {
  const res = await fetch('/api/status');
  if (res.status === 401) { checkAuth(); return; }
  const d = await res.json();
  rawToken = d.dotdot_token || '';
  backupUploadToken = d.backup_upload_token || '';
  renderDotBackups(d.dot_factory_backups || []);
  document.getElementById('bridgeIpVal').textContent = d.lan_ip;
  document.getElementById('bridgePortVal').textContent = d.ws_port;
  document.getElementById('tokenDisplay').textContent = tokenVisible ? rawToken : '••••••••••••••••••••••••••••••••';
  document.getElementById('dailyLabel').textContent = d.daily_sidechat.label || 'Not created yet';
  document.getElementById('halfDuplex').checked = !!d.settings.half_duplex;
  document.getElementById('idleTimeout').value = d.settings.idle_timeout_sec || 90;

  const museOk = d.muse.paired;
  const dotOk = d.connected_dots.length > 0;
  document.getElementById('step1').classList.toggle('done', museOk);
  document.getElementById('step2').classList.toggle('done', dotOk);
  document.getElementById('step3').classList.toggle('done', museOk && dotOk);

  document.getElementById('statusGrid').innerHTML = `
    <div class="stat"><div class="k">Meta Muse</div><div class="v">${museOk ? '<span class="pill ok">CONNECTED</span>' : '<span class="pill warn">NEEDS PAIRING</span>'}</div></div>
    <div class="stat"><div class="k">Bridge Engine</div><div class="v">${d.bridge_running ? '<span class="pill ok">RUNNING</span>' : '<span class="pill warn">WAITING</span>'}</div></div>
    <div class="stat"><div class="k">Echo Dots Online</div><div class="v">${d.connected_dots.length}</div></div>
    <div class="stat"><div class="k">Muse Node ID</div><div class="v">${escapeHtml(d.muse.node_id || '—')}</div></div>
  `;
  if (d.connected_dots.length) {
    document.getElementById('dotsList').innerHTML = d.connected_dots.map(dot =>
      `<div class="stat" style="margin-top:8px;">🎙️ <strong>${escapeHtml(dot.device_id)}</strong> (${escapeHtml(dot.ip)}) — ${dot.muted ? '<span class="pill err">LOCKED / MUTED</span>' : '<span class="pill ok">LISTENING</span>'}</div>`
    ).join('');
  } else {
    document.getElementById('dotsList').innerHTML = '<div class="sub">No Echo Dot connected yet — paste the Bridge IP &amp; Secret Code into your Echo Dot setup page (:8090).</div>';
  }
  const ks = document.getElementById('killSwitchStatus');
  const kb = document.getElementById('killSwitchBtn');
  if (d.bridge_paused) {
    ks.innerHTML = '<span class="pill err">PAUSED (ALL DOTS BLOCKED)</span>';
    kb.textContent = '▶️ Resume Voice Bridge';
    kb.className = 'primary';
  } else {
    ks.innerHTML = '<span class="pill ok">ACTIVE</span>';
    kb.textContent = '⏸️ Pause All Dots';
    kb.className = 'danger';
  }
  if (d.session_timeout_min) {
    document.getElementById('sessionTimeoutSel').value = String(d.session_timeout_min);
    resetIdleLogoutTimer(d.session_timeout_min);
  }
  loadFlasherStatus();
  loadAuditLog();
}
let idleLogoutTimer = null;
let currentTimeoutMin = 15;
function resetIdleLogoutTimer(mins) {
  if (typeof mins === 'number' && mins >= 5) currentTimeoutMin = mins;
  if (idleLogoutTimer) clearTimeout(idleLogoutTimer);
  idleLogoutTimer = setTimeout(async () => {
    try { await fetch('/api/auth/logout', { method: 'POST' }); } catch (e) {}
    toast('Signed out automatically after inactivity');
    checkAuth();
  }, currentTimeoutMin * 60 * 1000);
}
['click', 'keydown', 'touchstart', 'mousemove'].forEach(ev => {
  window.addEventListener(ev, () => {
    if (document.getElementById('appView') && !document.getElementById('appView').classList.contains('hidden')) {
      resetIdleLogoutTimer();
    }
  }, { passive: true });
});
async function saveSessionTimeout() {
  const mins = parseInt(document.getElementById('sessionTimeoutSel').value, 10) || 15;
  const res = await fetch('/api/security/timeout', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ session_timeout_min: mins }),
  });
  if (res.ok) {
    resetIdleLogoutTimer(mins);
    toast(`Web GUI auto-logout set to ${mins} minutes`);
  }
}
let flasherPollTimer = null;
async function loadFlasherStatus() {
  const box = document.getElementById('flasherStatusBox');
  try {
    const res = await fetch('/api/flasher/status');
    const d = await res.json();
    if (!res.ok || d.offline) {
      box.innerHTML = '<span class="pill warn">FLASHER OFFLINE</span> <span class="sub">Start with USB flasher profile on a Linux PC to convert stock Echo Dots.</span>';
      return;
    }
    const u = d.usb || {};
    const usbPill = u.usb_bus_mounted
      ? (u.detected_mode !== 'none' ? `<span class="pill ok">ECHO DOT USB: ${escapeHtml(u.detected_mode.toUpperCase())}</span>` : '<span class="pill ok">USB READY (waiting for Dot)</span>')
      : '<span class="pill warn">NO USB BUS (Proxmox LXC mode — Step B Wi-Fi Provisioning still works!)</span>';
    const fwPill = u.firmware_cached ? '<span class="pill ok">FIRMWARE CACHED</span>' : '<span class="pill warn">FIRMWARE AUTO-DOWNLOADS ON START</span>';
    box.innerHTML = `<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">${usbPill} ${fwPill}</div>`;

    const rBox = document.getElementById('remoteFlashBox');
    const fBtn = document.getElementById('btnStartFlash');
    if (rBox) {
      const tokParam = backupUploadToken ? `?token=${encodeURIComponent(backupUploadToken)}` : '';
      const cmd = `curl -kfsSL "${window.location.origin}/flash-dot.sh${tokParam}" -o /tmp/flash-dot.sh && bash /tmp/flash-dot.sh`;
      document.getElementById('remoteFlashCmd').textContent = cmd;
      if (!u.usb_bus_mounted) {
        rBox.style.display = 'block';
        if (fBtn) fBtn.style.display = 'none';
      } else {
        rBox.style.display = 'none';
        if (fBtn) fBtn.style.display = 'inline-block';
      }
    }

    const j = d.job || {};
    if (j.status && j.status !== 'idle') {
      document.getElementById('flasherJobBox').style.display = 'block';
      document.getElementById('jobStage').textContent = j.stage || j.status;
      document.getElementById('jobPct').textContent = (j.percent || 0) + '%';
      document.getElementById('jobBar').style.width = (j.percent || 0) + '%';
      document.getElementById('jobLogs').textContent = (j.logs || []).join('\n');
      const logEl = document.getElementById('jobLogs');
      logEl.scrollTop = logEl.scrollHeight;
      if (j.status === 'running' && !flasherPollTimer) {
        flasherPollTimer = setInterval(loadFlasherStatus, 2500);
      } else if (j.status !== 'running' && flasherPollTimer) {
        clearInterval(flasherPollTimer);
        flasherPollTimer = null;
      }
    }
  } catch (e) {
    box.innerHTML = '<span class="pill warn">FLASHER UNAVAILABLE</span>';
  }
}
function renderDotBackups(list) {
  const el = document.getElementById('dotBackupsList');
  if (!el) return;
  if (!list.length) {
    el.innerHTML = '<div class="sub">No Echo Dot factory backups saved yet — they upload here automatically when you convert an Echo Dot.</div>';
    return;
  }
  el.innerHTML = list.map(b => {
    const ser = escapeHtml(b.serial);
    const dlUrl = `/api/factory-backup/download?serial=${encodeURIComponent(b.serial)}&token=${encodeURIComponent(backupUploadToken)}`;
    return `<div class="stat" style="margin-top:6px;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
      <div><strong>${ser}</strong> <span class="sub">(${escapeHtml(b.size_mb)} MB • ${escapeHtml(b.saved_at)})</span></div>
      <div style="display:flex;gap:6px;flex-wrap:wrap;">
        <a href="${dlUrl}" style="text-decoration:none;"><button type="button" style="padding:5px 10px;font-size:.8rem;">⬇️ Download</button></a>
        <button type="button" class="danger" style="padding:5px 10px;font-size:.8rem;" onclick="copyRestoreCmd('${ser}')">♻️ Copy Restore-to-Stock Command</button>
      </div>
    </div>`;
  }).join('');
}
async function copyRestoreCmd(serial) {
  const cmd = `curl -kfsSL "${window.location.origin}/restore-dot.sh?serial=${encodeURIComponent(serial)}&token=${encodeURIComponent(backupUploadToken)}" -o /tmp/restore-dot.sh && bash /tmp/restore-dot.sh`;
  await navigator.clipboard.writeText(cmd);
  toast(`1-line Stock Restore command copied for ${serial}!`);
}
async function copyRemoteFlashCmd() {
  const txt = document.getElementById('remoteFlashCmd').textContent;
  if (!txt) return;
  await navigator.clipboard.writeText(txt);
  toast('1-line flasher command copied!');
}
async function startUsbFlash() {
  if (!confirm('Start converting the plugged-in Echo Dot 2 to postmarketOS? Do NOT unplug the Dot once flashing starts.')) return;
  const res = await fetch('/api/flasher/flash-start', { method: 'POST' });
  const d = await res.json();
  if (!res.ok) { toast(d.error || 'Could not start flasher'); return; }
  toast('USB Echo Dot conversion started!');
  loadFlasherStatus();
}
async function discoverDots() {
  const btn = document.getElementById('btnFindDots');
  const box = document.getElementById('discoveredDotsBox');
  const hint = document.getElementById('provDotIp').value.trim();
  btn.disabled = true;
  btn.textContent = '⏳ Scanning LAN...';
  box.style.display = 'flex';
  box.innerHTML = '<span class="sub">Scanning your local network for Echo Dots (~2–3 seconds)...</span>';
  try {
    const res = await fetch('/api/flasher/discover-dots', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ hint }),
    });
    const d = await res.json();
    if (!res.ok) {
      box.innerHTML = `<span class="sub">${escapeHtml(d.error || 'Scan failed')}</span>`;
      return;
    }
    const dots = d.dots || [];
    if (!dots.length) {
      box.innerHTML = '<span class="sub">No Echo Dots found on this subnet yet. If your Dot is on another VLAN (e.g. 192.168.73), type the first 3 numbers above and click Find again.</span>';
      return;
    }
    box.innerHTML = dots.map(dot =>
      `<button type="button" class="secondary" style="font-size:.82rem;padding:6px 10px;" onclick="document.getElementById('provDotIp').value='${escapeJsAttr(dot.ip)}';toast('Selected ${escapeJsAttr(dot.ip)}');">${escapeHtml(dot.ip)} — ${escapeHtml(dot.label)}</button>`
    ).join('');
  } catch (e) {
    box.innerHTML = '<span class="sub">Network scan error.</span>';
  } finally {
    btn.disabled = false;
    btn.textContent = '🔍 Find My Echo Dot';
  }
}
async function startDotProvision() {
  const dot_ip = document.getElementById('provDotIp').value.trim();
  const dot_user = document.getElementById('provDotUser').value.trim() || 'user';
  const dot_pass = document.getElementById('provDotPass').value;
  const wake_words = document.getElementById('provWakeWords').value.trim() || 'hello muse, hey muse';
  const disable_ssh = document.getElementById('provDisableSsh').checked;
  if (!dot_ip || !dot_pass) { toast('Enter the Echo Dot IP and password first'); return; }
  const res = await fetch('/api/flasher/provision-start', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ dot_ip, dot_user, dot_pass, wake_words, disable_ssh }),
  });
  const d = await res.json();
  document.getElementById('provDotPass').value = '';
  if (!res.ok) { toast(d.error || 'Could not start provisioning'); return; }
  toast('Auto-provisioning Echo Dot...');
  loadFlasherStatus();
}
async function toggleKillSwitch() {
  const res = await fetch('/api/killswitch', { method: 'POST' });
  const d = await res.json();
  if (res.ok) {
    toast(d.paused ? 'All Echo Dots PAUSED (Kill Switch ON)' : 'Voice Bridge RESUMED');
    loadStatus();
  }
}
async function loadAuditLog() {
  try {
    const res = await fetch('/api/audit');
    if (!res.ok) return;
    const d = await res.json();
    document.getElementById('auditLogBox').textContent = (d.entries && d.entries.length) ? d.entries.join('\n') : 'No security events logged yet.';
  } catch (e) {}
}
function toggleToken() {
  tokenVisible = !tokenVisible;
  document.getElementById('tokenDisplay').textContent = tokenVisible ? rawToken : '••••••••••••••••••••••••••••••••';
}
async function copyToken() {
  if (!rawToken) { toast('No token available'); return; }
  await navigator.clipboard.writeText(rawToken);
  toast('Bridge Secret Code copied!');
}
async function rotateToken() {
  if (!confirm('Generate a new Bridge Secret Code? You will need to paste the new code into your Echo Dot(s).')) return;
  const res = await fetch('/api/token/rotate', { method: 'POST' });
  if (res.ok) { toast('New Bridge Secret Code generated!'); loadStatus(); }
}
async function uploadMuseFiles() {
  const files = document.getElementById('museFiles').files;
  if (!files.length) { toast('Select identity.json, pairing.json & sdk_token (or a .zip)'); return; }
  const payload = {};
  for (const f of files) {
    if (f.name.endsWith('.zip')) {
      const buf = await f.arrayBuffer();
      let bin = '';
      new Uint8Array(buf).forEach(b => bin += String.fromCharCode(b));
      payload.zip_base64 = btoa(bin);
    } else if (f.name === 'identity.json') {
      payload.identity_json = await f.text();
    } else if (f.name === 'pairing.json') {
      payload.pairing_json = await f.text();
    } else if (f.name === 'sdk_token') {
      payload.sdk_token = await f.text();
    }
  }
  const res = await fetch('/api/muse/upload', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  const d = await res.json();
  if (!res.ok) { toast(d.error || 'Upload failed'); return; }
  toast('Muse credentials saved & bridge started!');
  loadStatus();
}
async function recreateDailyChat() {
  const res = await fetch('/api/daily-chat/recreate', { method: 'POST' });
  const d = await res.json();
  toast(res.ok ? 'Fresh daily side chat ready!' : (d.error || 'Failed'));
  loadStatus();
}
async function saveSettings() {
  const res = await fetch('/api/settings', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      half_duplex: document.getElementById('halfDuplex').checked,
      idle_timeout_sec: parseInt(document.getElementById('idleTimeout').value, 10) || 90,
    }),
  });
  toast(res.ok ? 'Settings saved & bridge reloaded!' : 'Save failed');
  loadStatus();
}
checkAuth();
</script>
</body>
</html>
"""


class BridgeWebHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        return

    def _headers(self) -> None:
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")

    def _enforce_origin(self) -> bool:
        if not is_allowed_origin(self.headers.get("Origin", ""), self.headers.get("Host", "")):
            self.send_response(403)
            self._headers()
            self.end_headers()
            self.wfile.write(b"Forbidden: Cross-Origin Request Blocked")
            return False
        return True

    def _session_info(self) -> tuple[bool, bool]:
        """Return (authenticated, must_change_creds)."""
        raw_cookie = self.headers.get("Cookie", "")
        if not raw_cookie:
            return False, False
        c = cookies.SimpleCookie()
        c.load(raw_cookie)
        morsel = c.get("muse_bridge_session")
        if not morsel:
            return False, False
        tok = morsel.value
        now = time.monotonic()
        with STATE_LOCK:
            entry = SESSIONS.get(tok)
            if entry and entry[0] > now:
                # Sliding idle expiration (refresh deadline on active requests)
                ttl = get_session_timeout_min() * 60
                if self.path not in ("/api/flasher/status", "/api/auth/state"):
                    SESSIONS[tok] = (now + ttl, entry[1])
                return True, entry[1]
            SESSIONS.pop(tok, None)
        return False, False

    def _is_authenticated(self) -> bool:
        authed, must_change = self._session_info()
        return authed and not must_change

    def _send_json(self, code: int, obj: dict, set_cookie: str | None = None) -> None:
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if set_cookie is not None:
            self.send_header("Set-Cookie", set_cookie)
        self._headers()
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "Invalid Content-Length"})
            return None
        if length > MAX_BODY_BYTES:
            self._send_json(413, {"error": "Payload Too Large"})
            return None
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            self._send_json(400, {"error": "Invalid JSON"})
            return None

    def do_OPTIONS(self) -> None:
        if not self._enforce_origin():
            return
        self.send_response(204)
        self._headers()
        self.end_headers()

    def do_GET(self) -> None:
        if not self._enforce_origin():
            return
        parsed = urllib.parse.urlsplit(self.path)
        path_only = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path_only == "/health":
            self._send_json(200, {"ok": True})
            return
        if path_only == "/flash-dot.sh":
            tok = (qs.get("token", [""])[0] or "").strip()
            expected_tok = get_backup_upload_token()
            host_hdr = self.headers.get("Host", f"{detect_lan_ip()}:{WEB_PORT}")
            scheme = "https" if TLS_ACTIVE else "http"
            base = f"{scheme}://{host_hdr}" if hmac.compare_digest(tok, expected_tok) else ""
            safe_tok = tok if hmac.compare_digest(tok, expected_tok) else ""
            script = FLASH_DOT_SH.replace("__BRIDGE_BASE__", base).replace("__UPLOAD_TOKEN__", safe_tok)
            body = script.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/x-shellscript; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._headers()
            self.end_headers()
            self.wfile.write(body)
            return
        if path_only == "/restore-dot.sh":
            serial = (qs.get("serial", [""])[0] or "").strip()
            tok = (qs.get("token", [""])[0] or "").strip()
            if not SERIAL_RE.match(serial) or not hmac.compare_digest(tok, get_backup_upload_token()):
                self._send_json(403, {"error": "Invalid serial or token"})
                return
            host_hdr = self.headers.get("Host", f"{detect_lan_ip()}:{WEB_PORT}")
            scheme = "https" if TLS_ACTIVE else "http"
            script = (
                RESTORE_DOT_SH.replace("__SERIAL__", serial)
                .replace("__BRIDGE_BASE__", f"{scheme}://{host_hdr}")
                .replace("__UPLOAD_TOKEN__", tok)
            )
            body = script.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/x-shellscript; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._headers()
            self.end_headers()
            self.wfile.write(body)
            return
        if path_only == "/api/factory-backup/download":
            serial = (qs.get("serial", [""])[0] or "").strip()
            tok = (qs.get("token", [""])[0] or "").strip()
            if not SERIAL_RE.match(serial) or not (self._is_authenticated() or hmac.compare_digest(tok, get_backup_upload_token())):
                self._send_json(403, {"error": "Forbidden"})
                return
            bkp_file = DOT_BACKUPS_DIR / f"{serial}.zip"
            if not bkp_file.is_file():
                self._send_json(404, {"error": "Backup not found"})
                return
            size = bkp_file.stat().st_size
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="{serial}_factory_backup.zip"')
            self.send_header("Content-Length", str(size))
            self._headers()
            self.end_headers()
            with bkp_file.open("rb") as f:
                while True:
                    chunk = f.read(1024 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            return
        if self.path in ("/", "/index.html"):
            body = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._headers()
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/auth/state":
            authed, must_change = self._session_info()
            self._send_json(200, {
                "configured": ADMIN_PATH.is_file(),
                "authenticated": authed,
                "must_change_creds": must_change,
            })
            return
        if not self._is_authenticated():
            self._send_json(401, {"error": "Authentication required"})
            return
        if self.path == "/api/status":
            with STATE_LOCK:
                dots = list(CONNECTED_DOTS.values())
                running = BRIDGE_PROC is not None and BRIDGE_PROC.poll() is None
                paused = BRIDGE_PAUSED
            self._send_json(200, {
                "lan_ip": detect_lan_ip(),
                "ws_port": WS_PORT,
                "dotdot_token": read_dotdot_token(),
                "backup_upload_token": get_backup_upload_token(),
                "dot_factory_backups": list_dot_factory_backups(),
                "muse": get_muse_status(),
                "bridge_running": running,
                "bridge_paused": paused,
                "tls_active": TLS_ACTIVE,
                "session_timeout_min": get_session_timeout_min(),
                "connected_dots": dots,
                "daily_sidechat": read_daily_sidechat(),
                "settings": parse_bridge_settings(),
            })
        elif self.path == "/api/audit":
            with STATE_LOCK:
                entries = AUDIT_PATH.read_text(encoding="utf-8").splitlines()[-60:] if AUDIT_PATH.is_file() else []
            self._send_json(200, {"entries": entries})
        elif self.path == "/api/flasher/status":
            c1, usb = flasher_request("GET", "/api/usb-status", timeout=4)
            if c1 == 503 and usb.get("offline"):
                self._send_json(200, {"offline": True, "error": usb.get("error", "")})
                return
            _, job = flasher_request("GET", "/api/job-status", timeout=4)
            self._send_json(200, {"offline": False, "usb": usb, "job": job})
        elif self.path.startswith("/api/export-archive"):
            inc = "secrets=1" in self.path
            data = build_export_archive(include_secrets=inc)
            ts = time.strftime("%Y%m%d_%H%M%S")
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="muse_bridge_backup_{ts}.zip"')
            self.send_header("Content-Length", str(len(data)))
            self._headers()
            self.end_headers()
            self.wfile.write(data)
        else:
            self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        if not self._enforce_origin():
            return
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/api/factory-backup/upload":
            qs = urllib.parse.parse_qs(parsed.query)
            serial = (qs.get("serial", [""])[0] or "").strip()
            tok = (qs.get("token", [""])[0] or "").strip()
            client_ip = self.client_address[0] if self.client_address else ""
            if not SERIAL_RE.match(serial) or not hmac.compare_digest(tok, get_backup_upload_token()):
                self._send_json(403, {"error": "Forbidden"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(400, {"error": "Invalid Content-Length"})
                return
            if length <= 4 or length > MAX_FACTORY_BACKUP_BYTES:
                self._send_json(413, {"error": "Backup file size out of range"})
                return
            DOT_BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
            dest = DOT_BACKUPS_DIR / f"{serial}.zip"
            tmp = dest.with_suffix(".zip.tmp")
            remaining = length
            first4 = b""
            try:
                with tmp.open("wb") as f:
                    while remaining > 0:
                        chunk = self.rfile.read(min(1024 * 1024, remaining))
                        if not chunk:
                            break
                        if len(first4) < 4:
                            first4 += chunk[: 4 - len(first4)]
                        f.write(chunk)
                        remaining -= len(chunk)
                if first4[:4] != b"PK\x03\x04":
                    tmp.unlink(missing_ok=True)
                    self._send_json(400, {"error": "Invalid ZIP file magic bytes"})
                    return
                os.chmod(tmp, 0o600)
                os.replace(tmp, dest)
                audit_log("DOT_FACTORY_BACKUP_SAVED", client_ip, f"serial={serial} bytes={length}")
                self._send_json(200, {"ok": True, "serial": serial, "bytes": length})
            except Exception as exc:
                tmp.unlink(missing_ok=True)
                self._send_json(500, {"error": str(exc)})
            return
        if self.path == "/api/auth/setup":
            if ADMIN_PATH.is_file():
                self._send_json(409, {"error": "Admin account already configured"})
                return
            authed, must_change = self._session_info()
            if not (authed and must_change):
                self._send_json(401, {"error": "Sign in with default admin/admin first"})
                return
            body = self._read_json()
            if body is None:
                return
            username = re.sub(r"[^a-zA-Z0-9._-]", "", str(body.get("username", "")).strip())
            pw = str(body.get("password", ""))
            if len(username) < 3:
                self._send_json(400, {"error": "Username must be at least 3 characters"})
                return
            if len(pw) < 8:
                self._send_json(400, {"error": "New password must be at least 8 characters"})
                return
            if username.lower() == "admin" and pw == "admin":
                self._send_json(400, {"error": "Cannot keep default admin/admin credentials"})
                return
            atomic_write(ADMIN_PATH, json.dumps(hash_password(username, pw), indent=2) + "\n", mode=0o600)
            tok = secrets.token_urlsafe(32)
            with STATE_LOCK:
                SESSIONS.clear()
                SESSIONS[tok] = (time.monotonic() + get_session_timeout_min() * 60, False)
            client_ip = self.client_address[0] if self.client_address else ""
            clear_login_failures(client_ip)
            audit_log("ADMIN_CREDENTIALS_CREATED", client_ip, f"user={username}")
            sec_flag = "; Secure" if TLS_ACTIVE else ""
            self._send_json(200, {"ok": True}, set_cookie=f"muse_bridge_session={tok}; HttpOnly; SameSite=Strict{sec_flag}; Path=/")
            return
        if self.path == "/api/auth/login":
            client_ip = self.client_address[0] if self.client_address else ""
            limited, wait_s = is_login_rate_limited(client_ip)
            if limited:
                audit_log("LOGIN_RATE_LIMITED", client_ip, f"wait={wait_s}s")
                self._send_json(429, {"error": f"Too many failed attempts. Try again in {wait_s} seconds."})
                return
            body = self._read_json()
            if body is None:
                return
            uname = str(body.get("username", "")).strip()
            valid, must_change = verify_admin_credentials(uname, str(body.get("password", "")))
            if not valid:
                record_login_failure(client_ip)
                audit_log("LOGIN_FAILED", client_ip, f"user={uname[:32]}")
                time.sleep(0.5)
                self._send_json(401, {"error": "Incorrect username or password"})
                return
            clear_login_failures(client_ip)
            audit_log("LOGIN_OK", client_ip, f"user={uname[:32]} must_change={must_change}")
            tok = secrets.token_urlsafe(32)
            with STATE_LOCK:
                SESSIONS[tok] = (time.monotonic() + get_session_timeout_min() * 60, must_change)
            sec_flag = "; Secure" if TLS_ACTIVE else ""
            self._send_json(200, {"ok": True, "must_change_creds": must_change}, set_cookie=f"muse_bridge_session={tok}; HttpOnly; SameSite=Strict{sec_flag}; Path=/")
            return
        if self.path == "/api/auth/logout":
            sec_flag = "; Secure" if TLS_ACTIVE else ""
            self._send_json(200, {"ok": True}, set_cookie=f"muse_bridge_session=; Max-Age=0; HttpOnly; SameSite=Strict{sec_flag}; Path=/")
            return
        if not self._is_authenticated():
            self._send_json(401, {"error": "Authentication required"})
            return

        client_ip = self.client_address[0] if self.client_address else ""
        if self.path == "/api/token/rotate":
            new_tok = secrets.token_hex(32)
            with STATE_LOCK:
                atomic_write(ENV_PATH, f"DOTDOT_TOKEN={new_tok}\n", mode=0o600)
            restart_bridge_proc()
            audit_log("DOTDOT_TOKEN_ROTATED", client_ip)
            self._send_json(200, {"ok": True})
        elif self.path == "/api/killswitch":
            global BRIDGE_PAUSED
            with STATE_LOCK:
                BRIDGE_PAUSED = not BRIDGE_PAUSED
                paused = BRIDGE_PAUSED
            if paused:
                stop_bridge_proc()
            audit_log("VOICE_KILLSWITCH_PAUSED" if paused else "VOICE_KILLSWITCH_RESUMED", client_ip)
            self._send_json(200, {"ok": True, "paused": paused})
        elif self.path == "/api/security/timeout":
            body = self._read_json()
            if body is None:
                return
            try:
                mins = save_session_timeout_min(int(body.get("session_timeout_min", 15)))
            except (TypeError, ValueError):
                mins = save_session_timeout_min(15)
            audit_log("WEB_TIMEOUT_UPDATED", client_ip, f"minutes={mins}")
            self._send_json(200, {"ok": True, "session_timeout_min": mins})
        elif self.path == "/api/flasher/flash-start":
            code, resp = flasher_request("POST", "/api/flash-start", {}, timeout=10)
            audit_log("ECHO_USB_FLASH_STARTED", client_ip, f"http={code}")
            self._send_json(code, resp)
        elif self.path == "/api/flasher/discover-dots":
            body = self._read_json()
            if body is None:
                return
            hint = str(body.get("hint", "")).strip()
            subnets = [s for s in [hint, detect_lan_ip(), client_ip] if s]
            code, resp = flasher_request("POST", "/api/discover-dots", {"subnets": subnets}, timeout=15)
            self._send_json(code, resp)
        elif self.path == "/api/flasher/provision-start":
            body = self._read_json()
            if body is None:
                return
            payload = {
                "dot_ip": str(body.get("dot_ip", "")).strip(),
                "dot_user": str(body.get("dot_user", "user")).strip(),
                "dot_pass": str(body.get("dot_pass", "")),
                "bridge_ip": detect_lan_ip(),
                "bridge_port": WS_PORT,
                "dotdot_token": read_dotdot_token(),
                "wake_words": str(body.get("wake_words", "hello muse, hey muse")).strip() or "hello muse, hey muse",
                "disable_ssh": bool(body.get("disable_ssh", True)),
            }
            code, resp = flasher_request("POST", "/api/provision-start", payload, timeout=15)
            audit_log("ECHO_PROVISION_STARTED", client_ip, f"dot={payload['dot_ip']} disable_ssh={payload['disable_ssh']} http={code}")
            self._send_json(code, resp)
        elif self.path == "/api/muse/upload":
            body = self._read_json()
            if body is None:
                return
            try:
                status = handle_muse_upload(body)
                self._send_json(200, {"ok": True, "muse": status})
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})
        elif self.path == "/api/daily-chat/recreate":
            ok, detail = run_daily_sidechat(force_recreate=True)
            if ok:
                self._send_json(200, {"ok": True, "uuid": detail})
            else:
                self._send_json(500, {"error": detail})
        elif self.path == "/api/settings":
            body = self._read_json()
            if body is None:
                return
            half_duplex = bool(body.get("half_duplex", False))
            try:
                idle_sec = max(15, min(600, int(body.get("idle_timeout_sec", 90))))
            except (TypeError, ValueError):
                idle_sec = 90
            with STATE_LOCK:
                raw = CFG_PATH.read_text(encoding="utf-8") if CFG_PATH.is_file() else ""
                raw = re.sub(r"(?m)^half_duplex\s*=\s*(true|false)", f'half_duplex = {"true" if half_duplex else "false"}', raw)
                raw = re.sub(r"(?m)^idle_timeout_sec\s*=\s*\d+", f"idle_timeout_sec = {idle_sec}", raw)
                atomic_write(CFG_PATH, raw, mode=0o644)
            restart_bridge_proc()
            self._send_json(200, {"ok": True})
        else:
            self._send_json(404, {"error": "Not found"})


def main() -> None:
    def _shutdown(_signum, _frame):
        STOP_EVENT.set()
        stop_bridge_proc()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    threading.Thread(target=bridge_supervisor_loop, daemon=True).start()
    threading.Thread(target=daily_scheduler_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", WEB_PORT), BridgeWebHandler)
    proto = "http"
    if TLS_ACTIVE:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=TLS_CERT_FILE, keyfile=TLS_KEY_FILE)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        proto = "https"
    audit_log("BRIDGE_SERVER_STARTED", detail=f"proto={proto} port={WEB_PORT}")
    print(f"[bridge_web] Listening on {proto}://0.0.0.0:{WEB_PORT} (WS bridge on :{WS_PORT})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
