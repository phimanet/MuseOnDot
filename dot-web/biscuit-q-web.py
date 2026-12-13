#!/usr/bin/env python3
"""Mobile-friendly on-device Web Setup GUI for Echo Dot 2 (Muse / dotdot / biscuit-pinlock).

Listens on port 8090, authenticated against the Echo Dot owner account (/etc/shadow via cryptpw).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import ipaddress
import json
import os
import pwd
import re
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOST = "0.0.0.0"
PORT = 8090
MAX_REQUEST_BODY_BYTES = 1 * 1024 * 1024  # 1 MB ceiling

DOTDOT_DIR = Path("/var/lib/dotdot")
CONFIG_PATH = DOTDOT_DIR / "config.local.toml"
ENV_PATH = DOTDOT_DIR / ".env"
SHADOW_PATH = Path("/etc/shadow")
LOCK_STATE_PATH = Path("/run/biscuit-pinlock/locked")
MUTE_STATE_PATH = Path("/run/biscuit-audio/muted")
VOLUME_STATE_PATH = Path("/run/biscuit-audio/volume")

CFG_LOCK = threading.RLock()
SSH_TIMER_LOCK = threading.Lock()
SSH_TEMP_TIMER: threading.Timer | None = None
SSH_TEMP_UNTIL: float = 0.0


def local_users() -> set[str]:
    users = set()
    for entry in pwd.getpwall():
        if entry.pw_uid >= 1000 and entry.pw_name != "nobody":
            users.add(entry.pw_name)
    users.add("root")
    return users


def verify_password(username: str, password: str) -> bool:
    if not username or not password or username not in local_users():
        return False
    stored = None
    try:
        with open(SHADOW_PATH, encoding="utf-8") as fh:
            for line in fh:
                parts = line.split(":")
                if parts[0] == username:
                    stored = parts[1]
                    break
    except OSError:
        return False
    if not stored or stored[0] in "!*":
        return False
    fields = stored.split("$")
    if len(fields) < 4:
        return False
    algo, salt = fields[1], fields[2]
    try:
        out = subprocess.run(
            ["cryptpw", "-P", "0", "-m", "sha512" if algo == "6" else algo, "-S", salt],
            input=password,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except Exception:
        return False
    return hmac.compare_digest(out.stdout.strip(), stored)


def is_allowed_origin(origin: str, host_header: str) -> bool:
    if not origin:
        return True
    try:
        parsed = urllib.parse.urlparse(origin)
        hostname = (parsed.hostname or "").lower()
    except Exception:
        return False
    if not hostname:
        return False
    if host_header:
        req_host = host_header.split(":")[0].lower()
        if hostname == req_host:
            return True
    if hostname in ("localhost", "127.0.0.1", "::1") or hostname.endswith((".local", ".lan")):
        return True
    try:
        ip = ipaddress.ip_address(hostname)
        if ip.is_loopback or ip.is_private:
            return True
        if ip in ipaddress.ip_network("100.64.0.0/10"):
            return True
    except ValueError:
        pass
    return False


def atomic_write(path: Path, content: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def read_text(path: Path, default: str = "") -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return default


def get_wifi_info() -> dict:
    ip = ""
    ssid = ""
    freq = ""
    signal = ""
    try:
        out = subprocess.check_output(["ip", "-4", "addr", "show", "wlan0"], text=True, timeout=3)
        m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", out)
        if m:
            ip = m.group(1)
    except Exception:
        pass
    try:
        out = subprocess.check_output(["iw", "dev", "wlan0", "link"], text=True, timeout=3)
        for key, pat in (("ssid", r"SSID:\s*(.+)"), ("freq", r"freq:\s*([0-9.]+)"), ("signal", r"signal:\s*(.+)")):
            m = re.search(pat, out)
            if m:
                if key == "ssid":
                    ssid = m.group(1).strip()
                elif key == "freq":
                    freq = m.group(1).strip()
                elif key == "signal":
                    signal = m.group(1).strip()
    except Exception:
        pass
    return {"ip": ip, "ssid": ssid, "freq": freq, "signal": signal}


def parse_satellite_config() -> dict:
    raw = read_text(CONFIG_PATH)
    def get_str(key: str, default: str = "") -> str:
        m = re.search(rf'(?m)^{key}\s*=\s*"([^"]*)"', raw)
        return m.group(1) if m else default

    def get_bool(key: str, default: bool = True) -> bool:
        m = re.search(rf"(?m)^{key}\s*=\s*(true|false)", raw)
        return (m.group(1) == "true") if m else default

    def get_float(key: str, default: float = 0.2) -> float:
        m = re.search(rf"(?m)^{key}\s*=\s*([0-9.]+)", raw)
        try:
            return float(m.group(1)) if m else default
        except ValueError:
            return default

    token_set = ENV_PATH.is_file() and ("DOTDOT_TOKEN=" in read_text(ENV_PATH))
    bridge_url = get_str("bridge_url", "")
    bridge_host = ""
    bridge_port = 8765
    if bridge_url:
        try:
            p = urllib.parse.urlparse(bridge_url if "://" in bridge_url else f"ws://{bridge_url}")
            bridge_host = p.hostname or ""
            bridge_port = p.port or 8765
        except Exception:
            pass
    return {
        "device_id": get_str("device_id", "echo-dot-1"),
        "bridge_url": bridge_url,
        "bridge_host": bridge_host,
        "bridge_port": bridge_port,
        "wake_word_phrase": get_str("wake_word_phrase", "hello muse, hey muse"),
        "wake_word_threshold": get_float("wake_word_threshold", 0.20),
        "wake_word_score": get_float("wake_word_score", 2.0),
        "enable_wake_word": get_bool("enable_wake_word", True),
        "enable_action_button": get_bool("enable_action_button", True),
        "token_set": token_set,
    }


def test_bridge_tcp(bridge_url: str) -> dict:
    if not bridge_url:
        return {"reachable": False, "detail": "No bridge URL configured"}
    try:
        parsed = urllib.parse.urlparse(bridge_url)
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "wss" else 8765)
        if not host:
            return {"reachable": False, "detail": "Invalid bridge URL"}
        with socket.create_connection((host, port), timeout=2.5):
            return {"reachable": True, "detail": f"Connected to {host}:{port}"}
    except Exception as exc:
        return {"reachable": False, "detail": str(exc)}


def service_status(name: str) -> str:
    try:
        out = subprocess.run(["rc-service", name, "status"], capture_output=True, text=True, timeout=4, check=False)
        return "running" if out.returncode == 0 else "stopped"
    except Exception:
        return "unknown"


def get_full_status() -> dict:
    with CFG_LOCK:
        cfg = parse_satellite_config()
    wifi = get_wifi_info()
    hostname = socket.gethostname()
    bridge_check = test_bridge_tcp(cfg["bridge_url"])
    with SSH_TIMER_LOCK:
        rem = max(0, int(SSH_TEMP_UNTIL - time.monotonic())) if SSH_TEMP_UNTIL > 0 else 0
    return {
        "hostname": hostname,
        "mdns_url": f"http://{hostname}.local:{PORT}",
        "wifi": wifi,
        "locked": read_text(LOCK_STATE_PATH, "0") == "1",
        "muted": read_text(MUTE_STATE_PATH, "0") == "1",
        "volume": read_text(VOLUME_STATE_PATH, ""),
        "services": {
            "dotdot_satellite": service_status("dotdot-satellite"),
            "biscuit_pinlock": service_status("biscuit-pinlock"),
            "sshd": service_status("sshd"),
        },
        "ssh_temp_remaining_sec": rem,
        "auto_lock_minutes": read_auto_lock_minutes(),
        "bridge_check": bridge_check,
        "config": cfg,
    }


PINLOCK_CONF_PATH = Path("/etc/dotdot/pinlock.conf")


def read_auto_lock_minutes() -> int:
    try:
        if PINLOCK_CONF_PATH.is_file():
            for line in PINLOCK_CONF_PATH.read_text(encoding="utf-8").splitlines():
                if line.strip().startswith("AUTO_LOCK_MINUTES="):
                    return max(0, min(240, int(line.split("=", 1)[1].strip())))
    except Exception:
        pass
    return 15


def save_auto_lock_minutes(minutes: int) -> None:
    mins = max(0, min(240, int(minutes)))
    PINLOCK_CONF_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PINLOCK_CONF_PATH.with_suffix(".conf.tmp")
    tmp.write_text(f"AUTO_LOCK_MINUTES={mins}\n", encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, PINLOCK_CONF_PATH)


def _auto_disable_ssh() -> None:
    global SSH_TEMP_TIMER, SSH_TEMP_UNTIL
    with SSH_TIMER_LOCK:
        SSH_TEMP_TIMER = None
        SSH_TEMP_UNTIL = 0.0
    subprocess.run(["rc-service", "sshd", "stop"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)


def set_ssh_mode(mode: str) -> tuple[int, dict]:
    global SSH_TEMP_TIMER, SSH_TEMP_UNTIL
    if mode in ("temp30", "permanent"):
        # Hardware presence guard: Dot must be physically unlocked (Mic, +, +, -) before enabling SSH
        if read_text(LOCK_STATE_PATH, "0") == "1":
            return 403, {"error": "Echo Dot is LOCKED. Physically unlock it first (Mic, +, +, -) to enable SSH."}
    with SSH_TIMER_LOCK:
        if SSH_TEMP_TIMER is not None:
            SSH_TEMP_TIMER.cancel()
            SSH_TEMP_TIMER = None
            SSH_TEMP_UNTIL = 0.0

    if mode == "disable":
        subprocess.run(["rc-service", "sshd", "stop"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)
        subprocess.run(["rc-update", "del", "sshd", "default"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)
    elif mode == "temp30":
        subprocess.run(["rc-service", "sshd", "start"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)
        with SSH_TIMER_LOCK:
            SSH_TEMP_UNTIL = time.monotonic() + 1800.0
            SSH_TEMP_TIMER = threading.Timer(1800.0, _auto_disable_ssh)
            SSH_TEMP_TIMER.daemon = True
            SSH_TEMP_TIMER.start()
    elif mode == "permanent":
        subprocess.run(["rc-update", "add", "sshd", "default"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)
        subprocess.run(["rc-service", "sshd", "start"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)
    else:
        return 400, {"error": "Invalid mode"}
    return 200, get_full_status()


def save_config(payload: dict) -> dict:
    # Accept plain bridge_host + bridge_port (preferred) or legacy bridge_url, and auto-format ws://<host>:<port>/ws
    raw_host = str(payload.get("bridge_host", "") or payload.get("bridge_url", "")).strip()
    raw_host = re.sub(r"^(wss?|https?)://", "", raw_host, flags=re.IGNORECASE)
    raw_host = raw_host.split("/", 1)[0].strip()
    embedded_port = None
    if ":" in raw_host and not raw_host.startswith("["):
        host_part, port_part = raw_host.rsplit(":", 1)
        if port_part.isdigit():
            raw_host = host_part.strip()
            embedded_port = int(port_part)
    clean_host = re.sub(r"[^a-zA-Z0-9._:-]", "", raw_host)
    try:
        bridge_port = int(payload.get("bridge_port") or embedded_port or 8765)
        bridge_port = max(1, min(65535, bridge_port))
    except (TypeError, ValueError):
        bridge_port = 8765
    bridge_url = f"ws://{clean_host}:{bridge_port}/ws" if clean_host else ""

    device_id = re.sub(r"[^a-zA-Z0-9._-]", "-", str(payload.get("device_id", "echo-dot-1")).strip()) or "echo-dot-1"
    wake_phrase = str(payload.get("wake_word_phrase", "hello muse, hey muse")).strip()
    if "auto_lock_minutes" in payload:
        try:
            save_auto_lock_minutes(int(payload.get("auto_lock_minutes", 15)))
        except (TypeError, ValueError):
            pass
    wake_phrase = wake_phrase.replace('"', "").replace("\n", " ").replace("\r", " ")
    try:
        threshold = max(0.05, min(0.95, float(payload.get("wake_word_threshold", 0.20))))
    except (TypeError, ValueError):
        threshold = 0.20
    try:
        score = max(0.5, min(10.0, float(payload.get("wake_word_score", 2.0))))
    except (TypeError, ValueError):
        score = 2.0
    enable_ww = bool(payload.get("enable_wake_word", True))
    enable_btn = bool(payload.get("enable_action_button", True))
    new_token = str(payload.get("dotdot_token", "")).strip()

    with CFG_LOCK:
        raw = read_text(CONFIG_PATH)
        if not raw:
            raw = (
                '[satellite]\n'
                f'device_id = "{device_id}"\n'
                f'bridge_url = "{bridge_url}"\n'
                'auth_token_env = "DOTDOT_TOKEN"\n'
                'assistant_mic_sock = "/run/biscuit-mic/assistant.sock"\n'
                'call_mic_sock = "/run/biscuit-mic/assistant.sock"\n'
                'ring_control_fifo = "/run/biscuit-ring/control"\n'
                'mute_state_file = "/run/biscuit-audio/muted"\n'
                'pipewire_runtime_dir = "/run/pipewire"\n'
                'action_button_device_name = "mt6779-keypad"\n'
                'action_button_keycode = 583\n'
                f'enable_action_button = {"true" if enable_btn else "false"}\n'
                f'enable_wake_word = {"true" if enable_ww else "false"}\n'
                'wake_word_model = "/var/lib/dotdot/models/sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01"\n'
                f'wake_word_phrase = "{wake_phrase}"\n'
                f'wake_word_threshold = {threshold:.2f}\n'
                f'wake_word_score = {score:.2f}\n'
                'wake_word_threads = 1\n'
                'play_earcons = true\n'
            )
        else:
            replacements = [
                (r'(?m)^device_id\s*=\s*"[^"]*"', f'device_id = "{device_id}"'),
                (r'(?m)^bridge_url\s*=\s*"[^"]*"', f'bridge_url = "{bridge_url}"'),
                (r'(?m)^wake_word_phrase\s*=\s*"[^"]*"', f'wake_word_phrase = "{wake_phrase}"'),
                (r'(?m)^wake_word_threshold\s*=\s*[0-9.]+', f"wake_word_threshold = {threshold:.2f}"),
                (r'(?m)^wake_word_score\s*=\s*[0-9.]+', f"wake_word_score = {score:.2f}"),
                (r'(?m)^enable_wake_word\s*=\s*(true|false)', f'enable_wake_word = {"true" if enable_ww else "false"}'),
                (r'(?m)^enable_action_button\s*=\s*(true|false)', f'enable_action_button = {"true" if enable_btn else "false"}'),
            ]
            for pat, rep in replacements:
                raw = re.sub(pat, rep, raw)
            raw += "\n"
        atomic_write(CONFIG_PATH, raw, mode=0o644)

        if new_token:
            clean_tok = re.sub(r"[\r\n]", "", new_token)
            atomic_write(ENV_PATH, f"DOTDOT_TOKEN={clean_tok}\n", mode=0o600)

    subprocess.run(["rc-service", "dotdot-satellite", "restart"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False)
    return get_full_status()


def build_export_zip() -> bytes:
    """Build 1-click non-secret config archive (.zip) with manifest.json and SHA-256 checksums."""
    status = get_full_status()
    buf = io.BytesIO()
    entries: dict[str, bytes] = {
        "status.json": (json.dumps(status, indent=2) + "\n").encode("utf-8"),
    }
    if CONFIG_PATH.is_file():
        entries["config.local.toml"] = CONFIG_PATH.read_bytes()
    pinlock_path = Path("/usr/local/bin/biscuit-pinlock.py")
    if pinlock_path.is_file():
        entries["biscuit-pinlock.py"] = pinlock_path.read_bytes()

    manifest = {
        "app": "biscuit-q-web",
        "schema_version": 1,
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "includes_secrets": False,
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


def ask_gemini_helper(api_key: str, question: str) -> str:
    """Optional AI Setup Helper using user-supplied Gemini API key (thinkingBudget=0)."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={urllib.parse.quote(api_key)}"
    system = (
        "You are a concise, friendly Echo Dot 2 (postmarketOS + dotdot + Meta Muse) setup assistant. "
        "Explain steps in plain, simple English. Never ask users to share passwords or tokens publicly. "
        "Key facts: Muse SDK tokens come from https://gadgets.muse.ai/settings/sdk-tokens; "
        "in the Muse mobile app enable Settings > Devices > Developer mode > Allow community devices; "
        "dotdot bridge listens on port 8765 (ws://<bridge-ip>:8765/ws); "
        "hardware combos are Mic, +, +, - to unlock, Mic, -, - to lock, and hold + & - together 15s for handoff reset."
    )
    body = json.dumps({
        "system_instruction": {"parts": [{"text": system}]},
        "contents": [{"parts": [{"text": question[:1000]}]}],
        "generationConfig": {"thinkingConfig": {"thinkingBudget": 0}, "maxOutputTokens": 400},
    }).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
    return "\n".join(p.get("text", "") for p in parts if p.get("text")).strip() or "No response returned."


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Muse on Echo Dot — Device Setup</title>
<style>
  :root { --bg:#0f172a; --card:#1e293b; --border:#334155; --text:#f1f5f9; --muted:#94a3b8; --accent:#38bdf8; --ok:#22c55e; --warn:#f59e0b; --err:#ef4444; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--text); line-height:1.45; }
  .wrap { max-width:760px; margin:0 auto; padding:16px; }
  header { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:10px; margin-bottom:16px; }
  h1 { margin:0; font-size:1.35rem; }
  .actions { display:flex; gap:8px; flex-wrap:wrap; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:14px; padding:16px; margin-bottom:14px; }
  .card h2 { margin:0 0 12px; font-size:1.05rem; color:var(--accent); }
  .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(160px,1fr)); gap:10px; }
  .stat { background:#0b1220; border:1px solid var(--border); border-radius:10px; padding:10px 12px; }
  .stat .k { font-size:0.75rem; color:var(--muted); text-transform:uppercase; letter-spacing:.04em; }
  .stat .v { font-size:1rem; font-weight:600; margin-top:2px; word-break:break-all; }
  .pill { display:inline-block; padding:2px 9px; border-radius:999px; font-size:0.8rem; font-weight:600; }
  .ok { background:rgba(34,197,94,.18); color:#86efac; }
  .warn { background:rgba(245,158,11,.18); color:#fcd34d; }
  .err { background:rgba(239,68,68,.18); color:#fca5a5; }
  label { display:block; font-size:0.88rem; color:var(--muted); margin:10px 0 4px; }
  input[type=text], input[type=password], input[type=number], textarea {
    width:100%; padding:11px 12px; border-radius:10px; border:1px solid var(--border);
    background:#0b1220; color:var(--text); font-size:1rem;
  }
  .row { display:grid; grid-template-columns:1fr 1fr; gap:10px; }
  .check { display:flex; align-items:center; gap:8px; margin-top:12px; font-size:0.95rem; }
  .check input { width:20px; height:20px; }
  button, .btn {
    display:inline-flex; align-items:center; justify-content:center; gap:6px;
    padding:10px 15px; border-radius:10px; border:1px solid var(--border);
    background:#0b1220; color:var(--text); font-size:0.95rem; font-weight:600;
    cursor:pointer; text-decoration:none; min-height:44px;
  }
  button.primary { background:var(--accent); color:#082f49; border-color:transparent; }
  button.danger { background:rgba(239,68,68,.18); color:#fca5a5; border-color:rgba(239,68,68,.5); }
  button.danger-solid { background:#ef4444; color:#fff; border-color:transparent; }
  button:disabled { opacity:.5; cursor:wait; }
  .modal-bg { position:fixed; inset:0; background:rgba(0,0,0,.72); display:none; align-items:center; justify-content:center; padding:16px; z-index:100; }
  .modal-bg.open { display:flex; }
  .modal { background:var(--card); border:1px solid var(--border); border-radius:16px; padding:20px; max-width:440px; width:100%; }
  .tabs { display:flex; gap:8px; margin-bottom:14px; }
  .tab { flex:1; text-align:center; }
  .tab.active { background:var(--accent); color:#082f49; border-color:transparent; }
  .hidden { display:none; }
  .toast { position:fixed; bottom:16px; left:50%; transform:translateX(-50%); background:#0ea5e9; color:#082f49; padding:10px 18px; border-radius:999px; font-weight:600; display:none; z-index:99; }
  ol { padding-left:20px; margin:8px 0; }
  li { margin-bottom:8px; }
  code { background:#0b1220; padding:2px 6px; border-radius:6px; font-size:0.9em; }
  #aiAnswer { white-space:pre-wrap; background:#0b1220; border:1px solid var(--border); border-radius:10px; padding:12px; margin-top:10px; display:none; }
  @media (max-width:640px) { .row { grid-template-columns:1fr; } }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>🎙️ Muse on Echo Dot</h1>
      <div id="subtitle" style="color:var(--muted);font-size:.85rem;">Loading device status…</div>
    </div>
    <div class="actions">
      <button type="button" onclick="speakIp()">🔊 Speak IP</button>
      <a class="btn" href="/api/export-archive">📦 Export Archive</a>
    </div>
  </header>

  <div class="tabs">
    <button type="button" class="tab active" id="tabSetupBtn" onclick="showTab('setup')">⚙️ Setup & Status</button>
    <button type="button" class="tab" id="tabGuideBtn" onclick="showTab('guide')">🤖 Setup Guide & AI Help</button>
  </div>

  <div id="tabSetup">
    <div class="card">
      <h2>Live Device Status</h2>
      <div class="grid" id="statusGrid"></div>
    </div>

    <div class="card">
      <h2>Bridge & Wake-Word Configuration</h2>
      <form id="cfgForm" onsubmit="saveConfig(event)">
        <div class="row">
          <div>
            <label for="bridge_host">Bridge IP Address (or Hostname)</label>
            <input id="bridge_host" type="text" placeholder="192.168.1.100" autocomplete="off" oninput="updateUrlPreview()">
          </div>
          <div>
            <label for="bridge_port">Bridge Port</label>
            <input id="bridge_port" type="number" min="1" max="65535" value="8765" oninput="updateUrlPreview()">
          </div>
        </div>
        <div id="urlPreview" style="font-size:0.82rem;color:var(--muted);margin-top:4px;"></div>

        <label for="dotdot_token">Bridge Auth Token (<code>DOTDOT_TOKEN</code> — leave blank to keep saved token)</label>
        <input id="dotdot_token" type="password" placeholder="Leave blank to keep existing token" autocomplete="new-password">

        <div class="row">
          <div>
            <label for="device_id">Room / Device Name</label>
            <input id="device_id" type="text" placeholder="echo-dot-office">
          </div>
          <div>
            <label for="wake_word_phrase">Wake Word Phrase(s) (comma-separated)</label>
            <input id="wake_word_phrase" type="text" placeholder="hello muse, hey muse">
          </div>
        </div>

        <div class="row">
          <div>
            <label for="wake_word_threshold">Sensitivity Threshold (0.10 = sensitive, 0.35 = strict)</label>
            <input id="wake_word_threshold" type="number" step="0.01" min="0.05" max="0.95">
          </div>
          <div>
            <label for="wake_word_score">Keyword Boost Score (1.5 – 2.5)</label>
            <input id="wake_word_score" type="number" step="0.1" min="0.5" max="10.0">
          </div>
        </div>

        <label class="check"><input id="enable_wake_word" type="checkbox"> Enable hands-free wake word</label>
        <label class="check"><input id="enable_action_button" type="checkbox"> Enable Action button (•) fallback</label>

        <div style="margin-top:10px;">
          <label for="auto_lock_minutes">🔒 Idle Auto-Lock Timeout (automatically re-mutes mics when unused)</label>
          <select id="auto_lock_minutes" style="width:100%;padding:10px 12px;border-radius:10px;border:1px solid var(--border);background:#0c111d;color:var(--text);font-size:.95rem;">
            <option value="5">5 minutes</option>
            <option value="10">10 minutes</option>
            <option value="15">15 minutes (Recommended)</option>
            <option value="30">30 minutes</option>
            <option value="60">60 minutes</option>
            <option value="0">Off (Stay unlocked until manual lock or reboot)</option>
          </select>
        </div>

        <div style="margin-top:14px;display:flex;gap:10px;flex-wrap:wrap;">
          <button type="submit" class="primary" id="saveBtn">💾 Save & Apply</button>
          <button type="button" onclick="loadStatus()">🔄 Refresh Status</button>
        </div>
      </form>
    </div>

    <div class="card">
      <h2>Hardware Button Controls</h2>
      <ul style="margin:0;padding-left:18px;">
        <li><strong>Unlock (&lt;0.5s):</strong> Press <code>Mic</code>, then <code>+</code>, <code>+</code>, <code>−</code></li>
        <li><strong>Lock:</strong> Press <code>Mic</code>, then <code>−</code>, <code>−</code> (red Mic light turns ON)</li>
        <li><strong>Friend Handoff Reset:</strong> Hold <code>+</code> and <code>−</code> together for <strong>15 seconds</strong> (flashes warning at 10s; erases personal Wi-Fi/tokens/account and reboots to setup hotspot)</li>
      </ul>
      <div style="margin-top:14px;padding-top:12px;border-top:1px solid var(--border);display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;">
        <span style="color:var(--muted);font-size:.88rem;">Handing this Echo Dot to someone else? Erase personal Wi-Fi, tokens &amp; account:</span>
        <button type="button" class="danger" onclick="openResetModal()">⚠️ Factory Reset</button>
      </div>
    </div>

    <div class="card">
      <h2>🛠️ Advanced / Developer Access (SSH)</h2>
      <p style="color:var(--muted);font-size:.88rem;margin:0 0 10px;">
        SSH is disabled by default after a factory reset for security. To turn SSH on, the Echo Dot must be <strong>physically unlocked</strong> (<code>Mic, +, +, −</code>) first.
      </p>
      <div style="margin-bottom:10px;">Status: <span id="sshStatusPill" class="pill warn">Checking…</span></div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <button type="button" class="primary" onclick="setSsh('temp30')">🔓 Enable SSH (30 Min)</button>
        <button type="button" onclick="setSsh('permanent')">Enable SSH on Boot</button>
        <button type="button" class="danger" onclick="setSsh('disable')">🔒 Disable SSH</button>
      </div>
    </div>
  </div>

  <div id="tabGuide" class="hidden">
    <div class="card">
      <h2>Step-by-Step Guide: Getting Tokens & Connecting to Muse</h2>
      <ol>
        <li><strong>Enable Community Devices in the Muse App:</strong> Open the Muse app on your phone → <code>Settings → Devices → Developer mode → Allow community devices</code> (On).</li>
        <li><strong>Create a Muse SDK Token:</strong> Open <code>https://gadgets.muse.ai/settings/sdk-tokens</code>, accept the Gadget SDK Terms, and generate a free <code>mgst_...</code> token.</li>
        <li><strong>Pair Your Bridge Host (Once):</strong> On your Linux PC / Proxmox bridge host, run <code>pair_muse.sh</code>, paste the <code>mgst_...</code> token locally, and tap <strong>Add device</strong> in the Muse app to pair <code>MuseGadgetXXXXXX</code>.</li>
        <li><strong>Enter Bridge Details Here:</strong> Go back to the <strong>Setup & Status</strong> tab, enter your Bridge IP (e.g. <code>192.168.1.100</code>) and Port (<code>8765</code>) plus your <code>DOTDOT_TOKEN</code> from the bridge Web GUI, and tap <strong>Save & Apply</strong>.</li>
        <li><strong>Unlock & Talk:</strong> Press <code>Mic, +, +, −</code> to unlock (red light turns off), then say <strong>"Hello Muse"</strong>!</li>
      </ol>
    </div>

    <div class="card">
      <h2>🤖 Optional AI Setup Helper</h2>
      <p style="color:var(--muted);font-size:.9rem;margin-top:0;">Need help getting tokens or troubleshooting? Enter your own Gemini API key (used once, never saved on the Dot) and ask a question.</p>
      <label for="gemini_key">Your Gemini API Key (optional, not stored)</label>
      <input id="gemini_key" type="password" placeholder="AIza..." autocomplete="off">
      <label for="ai_question">Your Question</label>
      <textarea id="ai_question" rows="3" placeholder="How do I find my DOTDOT_TOKEN or pair my Muse app?"></textarea>
      <div style="margin-top:10px;">
        <button type="button" class="primary" id="askBtn" onclick="askAi()">✨ Ask Setup Assistant</button>
      </div>
      <div id="aiAnswer"></div>
    </div>
  </div>
</div>
<div class="toast" id="toast"></div>
<div class="modal-bg" id="resetModal" role="dialog" aria-modal="true">
  <div class="modal">
    <h2 style="margin:0 0 8px;color:#fca5a5;">⚠️ Are you sure you want to Factory Reset?</h2>
    <p style="font-size:.92rem;color:var(--muted);margin:0 0 12px;">
      This will erase your <strong>Wi-Fi password, Bridge IP &amp; token, SSH keys, and login account</strong>, reset the wake word to <code>hello muse, hey muse</code>, and reboot into the open <code>biscuit-XXXX</code> setup hotspot.<br><br>
      <em>postmarketOS, Muse satellite, wake word engine, lock combos, and this setup page will stay installed.</em>
    </p>
    <div style="display:flex;gap:10px;justify-content:flex-end;flex-wrap:wrap;">
      <button type="button" onclick="closeResetModal()">Cancel</button>
      <button type="button" class="danger-solid" id="confirmResetBtn" onclick="confirmFactoryReset()">Yes, Reset &amp; Reboot</button>
    </div>
  </div>
</div>
<script>
function escapeHtml(s) {
  return String(s ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#039;');
}
function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.display = 'block';
  setTimeout(() => { el.style.display = 'none'; }, 3000);
}
function showTab(name) {
  document.getElementById('tabSetup').classList.toggle('hidden', name !== 'setup');
  document.getElementById('tabGuide').classList.toggle('hidden', name !== 'guide');
  document.getElementById('tabSetupBtn').classList.toggle('active', name === 'setup');
  document.getElementById('tabGuideBtn').classList.toggle('active', name === 'guide');
}
function renderStatus(d) {
  document.getElementById('subtitle').textContent = `${d.hostname}.local • ${d.wifi.ip || 'No IP'}`;
  const lockPill = d.locked ? '<span class="pill err">LOCKED (Red Mic)</span>' : '<span class="pill ok">UNLOCKED</span>';
  const bridgePill = d.bridge_check.reachable ? '<span class="pill ok">REACHABLE</span>' : '<span class="pill warn">NOT REACHABLE</span>';
  const satPill = d.services.dotdot_satellite === 'running' ? '<span class="pill ok">RUNNING</span>' : '<span class="pill err">STOPPED</span>';
  const tokPill = d.config.token_set ? '<span class="pill ok">SET</span>' : '<span class="pill warn">MISSING</span>';
  const sshOn = d.services.sshd === 'running';
  const sshEl = document.getElementById('sshStatusPill');
  if (sshEl) {
    sshEl.className = 'pill ' + (sshOn ? 'warn' : 'ok');
    sshEl.textContent = sshOn
      ? (d.ssh_temp_remaining_sec > 0 ? `ENABLED (${Math.ceil(d.ssh_temp_remaining_sec/60)}m left)` : 'ENABLED')
      : 'DISABLED (Secure)';
  }
  document.getElementById('statusGrid').innerHTML = `
    <div class="stat"><div class="k">IP Address</div><div class="v">${escapeHtml(d.wifi.ip || '—')}</div></div>
    <div class="stat"><div class="k">Wi-Fi</div><div class="v">${escapeHtml(d.wifi.ssid || '—')} ${d.wifi.signal ? '(' + escapeHtml(d.wifi.signal) + ')' : ''}</div></div>
    <div class="stat"><div class="k">Security Lock</div><div class="v">${lockPill}</div></div>
    <div class="stat"><div class="k">Bridge Link</div><div class="v">${bridgePill}</div></div>
    <div class="stat"><div class="k">Muse Satellite</div><div class="v">${satPill}</div></div>
    <div class="stat"><div class="k">Bridge Token</div><div class="v">${tokPill}</div></div>
  `;
  document.getElementById('bridge_host').value = d.config.bridge_host || '';
  document.getElementById('bridge_port').value = d.config.bridge_port || 8765;
  updateUrlPreview();
  document.getElementById('device_id').value = d.config.device_id || '';
  document.getElementById('wake_word_phrase').value = d.config.wake_word_phrase || '';
  document.getElementById('wake_word_threshold').value = d.config.wake_word_threshold;
  document.getElementById('wake_word_score').value = d.config.wake_word_score;
  document.getElementById('enable_wake_word').checked = !!d.config.enable_wake_word;
  document.getElementById('enable_action_button').checked = !!d.config.enable_action_button;
  if (typeof d.auto_lock_minutes !== 'undefined') {
    document.getElementById('auto_lock_minutes').value = String(d.auto_lock_minutes);
  }
}
function updateUrlPreview() {
  const h = document.getElementById('bridge_host').value.trim().replace(/^(wss?|https?):\/\//i,'').split('/')[0].split(':')[0];
  const p = parseInt(document.getElementById('bridge_port').value, 10) || 8765;
  document.getElementById('urlPreview').textContent = h ? `Formatted URL: ws://${h}:${p}/ws` : 'Enter your Bridge IP address (e.g. 192.168.1.100)';
}
async function loadStatus() {
  const res = await fetch('/api/status');
  if (!res.ok) { toast('Failed to load status'); return; }
  renderStatus(await res.json());
}
async function saveConfig(e) {
  e.preventDefault();
  const btn = document.getElementById('saveBtn');
  btn.disabled = true;
  try {
    const body = {
      bridge_host: document.getElementById('bridge_host').value,
      bridge_port: parseInt(document.getElementById('bridge_port').value, 10) || 8765,
      dotdot_token: document.getElementById('dotdot_token').value,
      device_id: document.getElementById('device_id').value,
      wake_word_phrase: document.getElementById('wake_word_phrase').value,
      wake_word_threshold: parseFloat(document.getElementById('wake_word_threshold').value),
      wake_word_score: parseFloat(document.getElementById('wake_word_score').value),
      enable_wake_word: document.getElementById('enable_wake_word').checked,
      enable_action_button: document.getElementById('enable_action_button').checked,
      auto_lock_minutes: parseInt(document.getElementById('auto_lock_minutes').value, 10),
    };
    const res = await fetch('/api/config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!res.ok) { toast(data.error || 'Save failed'); return; }
    document.getElementById('dotdot_token').value = '';
    renderStatus(data);
    toast('Saved & applied!');
  } finally {
    btn.disabled = false;
  }
}
async function speakIp() {
  const res = await fetch('/api/speak-ip', { method: 'POST' });
  toast(res.ok ? 'Speaking IP address on Echo Dot…' : 'Could not speak IP');
}
async function setSsh(mode) {
  const res = await fetch('/api/ssh', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ mode }),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) { toast(data.error || 'SSH change failed'); return; }
  renderStatus(data);
  toast(mode === 'disable' ? 'SSH disabled' : (mode === 'temp30' ? 'SSH enabled for 30 minutes' : 'SSH enabled on boot'));
}
function openResetModal() {
  document.getElementById('resetModal').classList.add('open');
}
function closeResetModal() {
  document.getElementById('resetModal').classList.remove('open');
}
async function confirmFactoryReset() {
  const btn = document.getElementById('confirmResetBtn');
  btn.disabled = true;
  btn.textContent = 'Resetting…';
  try {
    const res = await fetch('/api/factory-reset', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ confirm: 'RESET' }),
    });
    if (res.ok) {
      closeResetModal();
      toast('Factory reset started — Echo Dot is rebooting to setup mode…');
    } else {
      const data = await res.json().catch(() => ({}));
      toast(data.error || 'Reset failed');
      btn.disabled = false;
      btn.textContent = 'Yes, Reset & Reboot';
    }
  } catch (_) {
    closeResetModal();
    toast('Echo Dot is rebooting into setup mode…');
  }
}
async function askAi() {
  const key = document.getElementById('gemini_key').value.trim();
  const q = document.getElementById('ai_question').value.trim();
  const box = document.getElementById('aiAnswer');
  if (!key || !q) { toast('Enter both API key and a question'); return; }
  const btn = document.getElementById('askBtn');
  btn.disabled = true;
  box.style.display = 'block';
  box.textContent = 'Thinking…';
  try {
    const res = await fetch('/api/ai-help', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ api_key: key, question: q }),
    });
    const data = await res.json();
    box.textContent = res.ok ? data.answer : ('Error: ' + (data.error || res.status));
  } finally {
    btn.disabled = false;
  }
}
loadStatus();
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        return  # quiet by default

    def _send_security_headers(self) -> None:
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")

    def _enforce_origin(self) -> bool:
        origin = self.headers.get("Origin", "")
        host = self.headers.get("Host", "")
        if not is_allowed_origin(origin, host):
            self.send_response(403)
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(b"Forbidden: Cross-Origin Request Blocked")
            return False
        return True

    def _require_auth(self) -> bool:
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Basic "):
            try:
                decoded = base64.b64decode(auth[6:]).decode("utf-8")
                user, pw = decoded.split(":", 1)
                if verify_password(user, pw):
                    return True
            except Exception:
                pass
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Muse on Echo Dot Setup"')
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(b"Authentication required")
        return False

    def _send_json(self, code: int, obj: dict) -> None:
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "Invalid Content-Length"})
            return None
        if length > MAX_REQUEST_BODY_BYTES:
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
        self._send_security_headers()
        self.end_headers()

    def do_GET(self) -> None:
        if not self._enforce_origin() or not self._require_auth():
            return
        if self.path in ("/", "/index.html"):
            body = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/status":
            self._send_json(200, get_full_status())
        elif self.path == "/api/export-archive":
            data = build_export_zip()
            ts = time.strftime("%Y%m%d_%H%M%S")
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="biscuit_q_config_{ts}.zip"')
            self.send_header("Content-Length", str(len(data)))
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(data)
        else:
            self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        if not self._enforce_origin() or not self._require_auth():
            return
        if self.path == "/api/config":
            payload = self._read_json_body()
            if payload is None:
                return
            try:
                self._send_json(200, save_config(payload))
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
        elif self.path == "/api/speak-ip":
            subprocess.Popen(["/usr/local/bin/biscuit-ip-announce.sh", "--force"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._send_json(200, {"ok": True})
        elif self.path == "/api/ssh":
            payload = self._read_json_body()
            if payload is None:
                return
            code, resp = set_ssh_mode(str(payload.get("mode", "")).strip())
            self._send_json(code, resp)
        elif self.path == "/api/factory-reset":
            payload = self._read_json_body()
            if payload is None:
                return
            if str(payload.get("confirm", "")) != "RESET":
                self._send_json(400, {"error": "Confirmation required"})
                return
            subprocess.Popen(
                ["/usr/bin/python3", "/usr/local/bin/biscuit-pinlock.py", "--factory-reset"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._send_json(200, {"ok": True, "status": "resetting"})
        elif self.path == "/api/ai-help":
            payload = self._read_json_body()
            if payload is None:
                return
            api_key = str(payload.get("api_key", "")).strip()
            question = str(payload.get("question", "")).strip()
            if not api_key or not question:
                self._send_json(400, {"error": "api_key and question are required"})
                return
            try:
                answer = ask_gemini_helper(api_key, question)
                self._send_json(200, {"answer": answer})
            except Exception as exc:
                self._send_json(502, {"error": str(exc)})
        else:
            self._send_json(404, {"error": "Not found"})


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.serve_forever()


if __name__ == "__main__":
    main()
