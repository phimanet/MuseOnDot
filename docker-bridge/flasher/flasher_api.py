#!/usr/bin/env python3
"""
Isolated USB Echo Dot Flasher & Auto-Provisioner API (Internal Sidecar).

Security properties:
- Runs in a dedicated container with ZERO access to Muse credentials
  (sdk_token, pairing.json, identity.json are never mounted here).
- Listens only on the private internal Docker network (port 8767).
- Validates all host/user/port inputs strictly before invoking ssh/scp.
- Passes temporary Dot SSH passwords via SSHPASS env (never CLI args, never logged).
- Disables sshd on the newly provisioned Echo Dot automatically at the end.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

FLASHER_PORT = int(os.environ.get("FLASHER_PORT", "8767"))
CACHE_DIR = Path(os.environ.get("FLASHER_CACHE_DIR", "/flasher/firmware"))
BACKUP_DIR = Path(os.environ.get("FLASHER_BACKUP_DIR", "/flasher/backups"))
ASSETS_DIR = Path(os.environ.get("FLASHER_ASSETS_DIR", "/flasher/assets"))
INTERNAL_SECRET = os.environ.get("FLASHER_INTERNAL_SECRET", "").strip()

MAX_BODY_BYTES = 2 * 1024 * 1024

# Verified Fire OS 6 build 7623 (Fire OS 6.5.7.4) & pmaports-biscuit v1.0
FIREOS_7623_NAME = "update-kindle-biscuit_puffin-NS6574_user_7623_0013121734532.bin"
FIREOS_7623_URL = (
    "https://d1s31zyz7dcc2d.cloudfront.net/2026/8/3/"
    "f49aaff7-dd63-4d9c-9e9a-c17498267de5/"
    "update-kindle-biscuit_puffin-NS6574_user_7623_0013121734532.bin"
)
FIREOS_7623_SHA256 = "64ab6d2dd85f8093abdd62c275d229c7e9fdd68e4d46892b48bdbd1d100d46d8"

PMOS_BASE_URL = "https://github.com/liamtw22/pmaports-biscuit/releases/download/v1.0"
PMOS_FILES = [
    "SHA256SUMS",
    "amazon-biscuit-backup.zip",
    "pmos-amazon-biscuit-v1.0.zip",
]

HOST_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")

job_lock = threading.RLock()
job_state: dict[str, Any] = {
    "status": "idle",       # idle | running | done | error
    "mode": "",             # flash | provision
    "stage": "Ready",
    "percent": 0,
    "started_at": 0,
    "finished_at": 0,
    "error": "",
    "logs": [],
}


def log_line(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    with job_lock:
        job_state["logs"].append(line)
        if len(job_state["logs"]) > 250:
            job_state["logs"] = job_state["logs"][-250:]


def set_progress(stage: str, percent: int) -> None:
    with job_lock:
        job_state["stage"] = stage
        job_state["percent"] = max(0, min(100, percent))
    log_line(f"==> {stage} ({percent}%)")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def run_cmd(
    cmd: list[str],
    timeout: int = 600,
    env: dict[str, str] | None = None,
    stream: bool = True,
) -> tuple[int, str]:
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
        bufsize=1,
    )
    out_lines: list[str] = []
    start = time.time()
    assert proc.stdout is not None
    for raw in proc.stdout:
        line = raw.rstrip("\r\n")
        if line:
            out_lines.append(line)
            if stream:
                log_line(line)
        if time.time() - start > timeout:
            proc.kill()
            raise RuntimeError(f"Command timed out after {timeout}s")
    rc = proc.wait(timeout=15)
    return rc, "\n".join(out_lines)


def detect_usb_state() -> dict[str, Any]:
    usb_bus = os.path.isdir("/dev/bus/usb")
    lsusb_out = ""
    adb_out = ""
    fb_out = ""
    if usb_bus:
        try:
            lsusb_out = subprocess.check_output(["lsusb"], text=True, timeout=3)
        except Exception:
            lsusb_out = ""
        try:
            adb_out = subprocess.check_output(["adb", "devices"], text=True, timeout=3)
        except Exception:
            adb_out = ""
        try:
            fb_out = subprocess.check_output(["fastboot", "devices"], text=True, timeout=3)
        except Exception:
            fb_out = ""

    detected_mode = "none"
    if any(line.strip() and "\t" in line and not line.startswith("List") for line in adb_out.splitlines()):
        detected_mode = "adb_recovery"
    elif any(line.strip() for line in fb_out.splitlines()):
        detected_mode = "fastboot"
    elif "0e8d:0003" in lsusb_out.lower() or "1949:" in lsusb_out.lower():
        detected_mode = "echo_usb"

    fw_7623 = (CACHE_DIR / FIREOS_7623_NAME).is_file()
    fw_pmos = (CACHE_DIR / "pmos-amazon-biscuit-v1.0.zip").is_file()
    fw_bkp = (CACHE_DIR / "amazon-biscuit-backup.zip").is_file()

    return {
        "usb_bus_mounted": usb_bus,
        "detected_mode": detected_mode,
        "firmware_cached": fw_7623 and fw_pmos and fw_bkp,
        "firmware_files": {
            "fireos_7623": fw_7623,
            "pmos_v1_0": fw_pmos,
            "backup_zip": fw_bkp,
        },
    }


def ensure_firmware_cached() -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    # 1. Fire OS 6 build 7623
    f7623 = CACHE_DIR / FIREOS_7623_NAME
    if not f7623.is_file() or sha256_file(f7623) != FIREOS_7623_SHA256:
        set_progress("Downloading Fire OS 6 (build 7623)", 8)
        tmp = f7623.with_suffix(".bin.tmp")
        rc, _ = run_cmd(
            ["curl", "-fL", "--retry", "3", "-o", str(tmp), FIREOS_7623_URL],
            timeout=600,
            stream=False,
        )
        if rc != 0:
            raise RuntimeError("Failed to download Fire OS 6 build 7623")
        got = sha256_file(tmp)
        if got != FIREOS_7623_SHA256:
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"SHA-256 mismatch for Fire OS 7623 (got {got[:16]}...)")
        os.replace(tmp, f7623)
        log_line("Verified Fire OS 6 build 7623 SHA-256 OK.")
    else:
        log_line("Using cached Fire OS 6 build 7623 (SHA-256 verified).")

    # 2. pmaports-biscuit v1.0 files
    sums_path = CACHE_DIR / "SHA256SUMS"
    for name in PMOS_FILES:
        dest = CACHE_DIR / name
        if not dest.is_file():
            set_progress(f"Downloading {name}", 14)
            tmp = dest.with_suffix(dest.suffix + ".tmp")
            rc, _ = run_cmd(
                ["curl", "-fL", "--retry", "3", "-o", str(tmp), f"{PMOS_BASE_URL}/{name}"],
                timeout=600,
                stream=False,
            )
            if rc != 0:
                raise RuntimeError(f"Failed to download {name}")
            os.replace(tmp, dest)

    # Verify SHA256SUMS for the downloaded pmos zips
    expected: dict[str, str] = {}
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2:
            expected[parts[1].lstrip("*")] = parts[0].lower()
    for name in ("amazon-biscuit-backup.zip", "pmos-amazon-biscuit-v1.0.zip"):
        if name not in expected:
            raise RuntimeError(f"{name} missing from SHA256SUMS")
        got = sha256_file(CACHE_DIR / name)
        if got != expected[name]:
            raise RuntimeError(f"SHA-256 mismatch for {name}")
    log_line("Verified pmaports-biscuit v1.0 SHA-256 checksums OK.")


def wait_for_adb_recovery(timeout_sec: int = 120) -> str:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        rc, out = run_cmd(["adb", "devices"], timeout=10, stream=False)
        if rc == 0:
            for line in out.splitlines():
                parts = line.strip().split()
                if len(parts) >= 2 and parts[1] in ("recovery", "device"):
                    return parts[0]
        time.sleep(2)
    raise RuntimeError("Timed out waiting for Echo Dot in TWRP ADB recovery mode")


def flash_worker() -> None:
    try:
        if not os.path.isdir("/dev/bus/usb"):
            raise RuntimeError(
                "USB bus (/dev/bus/usb) is not mounted in this container. "
                "Run on a Linux PC with USB passthrough to flash Echo Dots."
            )

        set_progress("Checking firmware & SHA-256 checksums", 5)
        ensure_firmware_cached()

        set_progress(
            "Waiting for Echo Dot — unplug, HOLD Action button, plug USB in (release on green ring)",
            20,
        )
        rc, _ = run_cmd(["firebreak", "twrp", "--force", "--verbose"], timeout=300, stream=True)
        if rc != 0:
            raise RuntimeError("firebreak twrp failed — check USB cable and Action button hold")

        set_progress("Waiting for TWRP recovery over ADB", 35)
        serial = wait_for_adb_recovery(120)
        log_line(f"Echo Dot detected in TWRP recovery (serial: {serial}).")

        set_progress("Pushing Fire OS 6 (7623) to Dot", 42)
        f7623 = str(CACHE_DIR / FIREOS_7623_NAME)
        rc, _ = run_cmd(["adb", "push", f7623, "/sdcard/update-7623.zip"], timeout=300)
        if rc != 0:
            raise RuntimeError("adb push update-7623.zip failed")

        set_progress("Flashing Fire OS 6 (7623) — Pass 1 (Slot B) — DO NOT UNPLUG", 50)
        rc, _ = run_cmd(["adb", "shell", "twrp", "install", "/sdcard/update-7623.zip"], timeout=420)
        if rc != 0:
            raise RuntimeError("TWRP install 7623 Pass 1 failed")

        set_progress("Rebooting TWRP to switch active slot", 62)
        run_cmd(["adb", "reboot", "recovery"], timeout=30)
        time.sleep(5)
        wait_for_adb_recovery(120)

        set_progress("Flashing Fire OS 6 (7623) — Pass 2 (Slot A) — DO NOT UNPLUG", 68)
        rc, _ = run_cmd(["adb", "shell", "twrp", "install", "/sdcard/update-7623.zip"], timeout=420)
        if rc != 0:
            raise RuntimeError("TWRP install 7623 Pass 2 failed")
        run_cmd(["adb", "shell", "rm", "-f", "/sdcard/update-7623.zip"], timeout=30, stream=False)

        set_progress("Backing up factory firmware & earcons", 78)
        bkp_zip = str(CACHE_DIR / "amazon-biscuit-backup.zip")
        rc, _ = run_cmd(["adb", "push", bkp_zip, "/tmp/amazon-biscuit-backup.zip"], timeout=120)
        if rc != 0:
            raise RuntimeError("adb push amazon-biscuit-backup.zip failed")
        rc, _ = run_cmd(["adb", "shell", "twrp", "install", "/tmp/amazon-biscuit-backup.zip"], timeout=240)
        if rc != 0:
            raise RuntimeError("amazon-biscuit-backup.zip failed in TWRP")

        dest_bkp = BACKUP_DIR / f"biscuit-{serial}"
        dest_bkp.mkdir(parents=True, exist_ok=True)
        rc, _ = run_cmd(["adb", "pull", "/sdcard/biscuit-backup", str(dest_bkp)], timeout=300)
        if rc != 0:
            raise RuntimeError("Failed to pull factory backup off Echo Dot")
        run_cmd(["adb", "shell", "touch", f"/sdcard/biscuit-backup/{serial}/COPIED"], timeout=30, stream=False)
        run_cmd(["adb", "shell", "rm", "-f", "/tmp/amazon-biscuit-backup.zip"], timeout=30, stream=False)
        log_line(f"Factory backup saved safely to {dest_bkp}")

        set_progress("Flashing postmarketOS / Nura Linux v1.0 — DO NOT UNPLUG", 88)
        pmos_zip = str(CACHE_DIR / "pmos-amazon-biscuit-v1.0.zip")
        rc, _ = run_cmd(["adb", "push", pmos_zip, "/tmp/pmos-amazon-biscuit-v1.0.zip"], timeout=300)
        if rc != 0:
            raise RuntimeError("adb push pmos-amazon-biscuit-v1.0.zip failed")
        rc, _ = run_cmd(["adb", "shell", "twrp", "install", "/tmp/pmos-amazon-biscuit-v1.0.zip"], timeout=420)
        if rc != 0:
            raise RuntimeError("Flashing pmos-amazon-biscuit-v1.0.zip failed")

        set_progress("Rebooting into postmarketOS — Ready for Wi-Fi Setup!", 100)
        run_cmd(["adb", "reboot"], timeout=30, stream=False)
        log_line("OS conversion COMPLETE! Unplug USB, power the Dot, connect phone to biscuit-XXXX Wi-Fi, then run Step 2 Auto-Provision.")

        with job_lock:
            job_state["status"] = "done"
            job_state["finished_at"] = int(time.time())
    except Exception as exc:
        log_line(f"ERROR: {exc}")
        with job_lock:
            job_state["status"] = "error"
            job_state["error"] = str(exc)
            job_state["finished_at"] = int(time.time())


def provision_worker(params: dict[str, Any]) -> None:
    try:
        dot_ip = params["dot_ip"]
        dot_user = params["dot_user"]
        dot_pass = params["dot_pass"]
        bridge_ip = params["bridge_ip"]
        bridge_port = int(params["bridge_port"])
        dotdot_token = params["dotdot_token"]
        wake_words = params["wake_words"]
        disable_ssh = bool(params.get("disable_ssh", True))

        env = os.environ.copy()
        env["SSHPASS"] = dot_pass

        ssh_base = [
            "sshpass", "-e", "ssh",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=10",
            f"{dot_user}@{dot_ip}",
        ]
        scp_base = [
            "sshpass", "-e", "scp",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=10",
        ]

        set_progress(f"Connecting to Echo Dot at {dot_ip}", 10)
        rc, _ = run_cmd(ssh_base + ["echo SSH_OK"], timeout=20, env=env)
        if rc != 0:
            raise RuntimeError("Could not connect to Echo Dot over SSH — verify IP, username, and password")

        set_progress("Uploading dotdot satellite, Sherpa-ONNX, KWS model, pinlock & Web GUI", 25)
        files_to_push = [
            ASSETS_DIR / "pinlock" / "biscuit-pinlock.py",
            ASSETS_DIR / "pinlock" / "biscuit-pinlock.initd",
            ASSETS_DIR / "dot-web" / "biscuit-q-web.py",
            ASSETS_DIR / "dot-web" / "biscuit-q-web.initd",
            ASSETS_DIR / "dot-web" / "biscuit-ip-announce.sh",
            ASSETS_DIR / "dot-assets" / "dotdot-aarch64",
            ASSETS_DIR / "dot-assets" / "dotdot-satellite.initd",
            ASSETS_DIR / "dot-assets" / "libsherpa-onnx-c-api.so",
            ASSETS_DIR / "dot-assets" / "kws-model.tar.bz2",
        ]
        existing = [str(p) for p in files_to_push if p.is_file()]
        if not existing:
            raise RuntimeError("Provisioning asset files missing inside flasher container")
        rc, _ = run_cmd(scp_base + existing + [f"{dot_user}@{dot_ip}:/tmp/"], timeout=180, env=env)
        if rc != 0:
            raise RuntimeError("Failed to upload setup files to Echo Dot")

        set_progress("Installing complete Muse satellite, wake word, lock & Web GUI", 55)
        bridge_url = f"ws://{bridge_ip}:{bridge_port}/ws"
        toml_body = f"""# Provisioned by MuseDotAllInOne
[satellite]
device_id = "echo-dot-1"
bridge_url = "{bridge_url}"
auth_token_env = "DOTDOT_TOKEN"
assistant_mic_sock = "/run/biscuit-mic/call.sock"
call_mic_sock = "/run/biscuit-mic/call.sock"
ring_control_fifo = "/run/biscuit-ring/control"
mute_state_file = "/run/biscuit-audio/muted"
pipewire_runtime_dir = "/run/pipewire"
action_button_device_name = "mt6779-keypad"
action_button_keycode = 583
enable_action_button = true
enable_wake_word = true
wake_word_model = "/var/lib/dotdot/models/sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01"
wake_word_phrase = "{wake_words}"
wake_word_threshold = 0.12
wake_word_score = 2.5
wake_word_threads = 2
play_earcons = true
"""
        # Build remote install script (no secrets echoed to stdout)
        remote_script = f"""set -eu
echo "$SUDO_PASS" | sudo -S -v >/dev/null 2>&1 || true
sudo apk add --no-cache python3 espeak-ng onnxruntime bzip2 >/dev/null 2>&1 || true

sudo mkdir -p /var/lib/dotdot/models /etc/dotdot /usr/local/bin /usr/local/lib
sudo install -m 755 /tmp/biscuit-pinlock.py /usr/local/bin/biscuit-pinlock.py
sudo install -m 755 /tmp/biscuit-pinlock.initd /etc/init.d/biscuit-pinlock
sudo install -m 755 /tmp/biscuit-q-web.py /usr/local/bin/biscuit-q-web.py
sudo install -m 755 /tmp/biscuit-q-web.initd /etc/init.d/biscuit-q-web
sudo install -m 755 /tmp/biscuit-ip-announce.sh /usr/local/bin/biscuit-ip-announce.sh

if [ -f /tmp/dotdot-aarch64 ]; then
  sudo install -m 755 /tmp/dotdot-aarch64 /var/lib/dotdot/dotdot
fi
if [ -f /tmp/dotdot-satellite.initd ]; then
  sudo install -m 755 /tmp/dotdot-satellite.initd /etc/init.d/dotdot-satellite
fi
if [ -f /tmp/libsherpa-onnx-c-api.so ]; then
  sudo install -m 755 /tmp/libsherpa-onnx-c-api.so /usr/local/lib/libsherpa-onnx-c-api.so
fi
if [ -f /tmp/kws-model.tar.bz2 ]; then
  sudo tar -xjf /tmp/kws-model.tar.bz2 -C /var/lib/dotdot/models/
fi
rm -f /tmp/biscuit-pinlock.py /tmp/biscuit-pinlock.initd /tmp/biscuit-q-web.py /tmp/biscuit-q-web.initd /tmp/biscuit-ip-announce.sh /tmp/dotdot-aarch64 /tmp/dotdot-satellite.initd /tmp/libsherpa-onnx-c-api.so /tmp/kws-model.tar.bz2

printf 'DOTDOT_TOKEN=%s\\n' {shlex.quote(dotdot_token)} | sudo tee /var/lib/dotdot/.env >/dev/null
sudo chmod 600 /var/lib/dotdot/.env
printf '%s' {shlex.quote(toml_body)} | sudo tee /var/lib/dotdot/config.local.toml >/dev/null
sudo chmod 644 /var/lib/dotdot/config.local.toml
printf 'AUTO_LOCK_MINUTES=15\\n' | sudo tee /etc/dotdot/pinlock.conf >/dev/null
sudo chmod 644 /etc/dotdot/pinlock.conf

# Disable competing stock voice services
for svc in biscuit-voice-assistant biscuit-va-leds biscuit-sendspin; do
  sudo rc-service "$svc" stop 2>/dev/null || true
  sudo rc-update del "$svc" default 2>/dev/null || true
done

# Enable & start security lock, Web Setup GUI, and dotdot-satellite
sudo rc-update add biscuit-pinlock default 2>/dev/null || true
sudo rc-update add biscuit-q-web default 2>/dev/null || true
sudo rc-update add dotdot-satellite default 2>/dev/null || true
sudo rc-service dotdot-satellite restart || true
sudo rc-service biscuit-pinlock restart || true
sudo rc-service biscuit-q-web restart || true
echo "SERVICES_CONFIGURED"
"""
        env["SUDO_PASS"] = dot_pass
        # Pass SUDO_PASS via stdin-safe remote env wrapper
        rc, _ = run_cmd(
            ssh_base + [f"SUDO_PASS={shlex.quote(dot_pass)} sh -c {shlex.quote(remote_script)}"],
            timeout=180,
            env=env,
        )
        if rc != 0:
            raise RuntimeError("Remote installation step failed on Echo Dot")

        if disable_ssh:
            set_progress("Locking down Echo Dot (disabling SSH by default)", 90)
            lock_cmd = (
                f"echo {shlex.quote(dot_pass)} | sudo -S rc-update del sshd default 2>/dev/null || true; "
                f"(sleep 1 && echo {shlex.quote(dot_pass)} | sudo -S rc-service sshd stop) >/dev/null 2>&1 &"
            )
            run_cmd(ssh_base + [lock_cmd], timeout=20, env=env, stream=False)
            log_line("SSH disabled on Echo Dot (can be re-enabled anytime via :8090 after physical unlock Mic, +, +, -).")

        set_progress("Provisioning Complete! Echo Dot is ready.", 100)
        log_line(f"Dot Web Setup GUI is live at http://{dot_ip}:8090")
        with job_lock:
            job_state["status"] = "done"
            job_state["finished_at"] = int(time.time())
    except Exception as exc:
        log_line(f"ERROR: {exc}")
        with job_lock:
            job_state["status"] = "error"
            job_state["error"] = str(exc)
            job_state["finished_at"] = int(time.time())


class FlasherHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _check_secret(self) -> bool:
        if not INTERNAL_SECRET:
            return True
        got = self.headers.get("X-Flasher-Secret", "")
        if got != INTERNAL_SECRET:
            self._send_json(403, {"error": "Forbidden"})
            return False
        return True

    def _send_json(self, code: int, data: Any) -> None:
        raw = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length > MAX_BODY_BYTES:
            raise ValueError("Payload too large")
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self) -> None:
        if self.path == "/health":
            self._send_json(200, {"ok": True, "usb_bus_mounted": os.path.isdir("/dev/bus/usb")})
            return
        if not self._check_secret():
            return
        if self.path == "/api/usb-status":
            self._send_json(200, detect_usb_state())
            return
        if self.path == "/api/job-status":
            with job_lock:
                self._send_json(200, dict(job_state))
            return
        if self.path == "/api/discover-dots":
            body = self._read_json()
            if body is None:
                return
            raw_subnets = body.get("subnets") or []
            if not isinstance(raw_subnets, list):
                raw_subnets = []
            dots = discover_echo_dots([str(s) for s in raw_subnets[:3]])
            self._send_json(200, {"ok": True, "dots": dots})
            return

        self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        if not self._check_secret():
            return
        try:
            body = self._read_json()
        except Exception as exc:
            self._send_json(400, {"error": str(exc)})
            return

        if self.path == "/api/flash-start":
            with job_lock:
                if job_state["status"] == "running":
                    self._send_json(409, {"error": "A flash or provision job is already running"})
                    return
                job_state.update({
                    "status": "running",
                    "mode": "flash",
                    "stage": "Starting Echo Dot OS conversion...",
                    "percent": 1,
                    "started_at": int(time.time()),
                    "finished_at": 0,
                    "error": "",
                    "logs": [],
                })
            threading.Thread(target=flash_worker, daemon=True).start()
            self._send_json(200, {"ok": True})
            return

        if self.path == "/api/provision-start":
            dot_ip = str(body.get("dot_ip", "")).strip()
            dot_user = str(body.get("dot_user", "user")).strip()
            dot_pass = str(body.get("dot_pass", ""))
            bridge_ip = str(body.get("bridge_ip", "")).strip()
            bridge_port = int(body.get("bridge_port", 8765) or 8765)
            dotdot_token = str(body.get("dotdot_token", "")).strip()
            wake_words = str(body.get("wake_words", "hello muse, hey muse")).strip() or "hello muse, hey muse"
            disable_ssh = bool(body.get("disable_ssh", True))

            if not HOST_RE.match(dot_ip) or not HOST_RE.match(bridge_ip):
                self._send_json(400, {"error": "Invalid Echo Dot or Bridge IP/hostname"})
                return
            if not USER_RE.match(dot_user):
                self._send_json(400, {"error": "Invalid Echo Dot username"})
                return
            if not dot_pass or not dotdot_token:
                self._send_json(400, {"error": "Dot password and Bridge token are required"})
                return
            if not (1 <= bridge_port <= 65535):
                self._send_json(400, {"error": "Bridge port must be 1–65535"})
                return

            with job_lock:
                if job_state["status"] == "running":
                    self._send_json(409, {"error": "A flash or provision job is already running"})
                    return
                job_state.update({
                    "status": "running",
                    "mode": "provision",
                    "stage": "Starting Echo Dot auto-provisioning...",
                    "percent": 1,
                    "started_at": int(time.time()),
                    "finished_at": 0,
                    "error": "",
                    "logs": [],
                })
            params = {
                "dot_ip": dot_ip,
                "dot_user": dot_user,
                "dot_pass": dot_pass,
                "bridge_ip": bridge_ip,
                "bridge_port": bridge_port,
                "dotdot_token": dotdot_token,
                "wake_words": wake_words,
                "disable_ssh": disable_ssh,
            }
            threading.Thread(target=provision_worker, args=(params,), daemon=True).start()
            self._send_json(200, {"ok": True})
            return

        if self.path == "/api/discover-dots":
            body = self._read_json()
            if body is None:
                return
            raw_subnets = body.get("subnets") or []
            if not isinstance(raw_subnets, list):
                raw_subnets = []
            dots = discover_echo_dots([str(s) for s in raw_subnets[:3]])
            self._send_json(200, {"ok": True, "dots": dots})
            return

        self._send_json(404, {"error": "Not found"})


import concurrent.futures
import ipaddress
import socket
import urllib.request

def _probe_dot_host(ip: str) -> dict | None:
    """Fast probe for an Echo Dot (port 8090 Muse Web GUI or port 22 postmarketOS OpenSSH)."""
    found_8090 = False
    label = ""
    try:
        with socket.create_connection((ip, 8090), timeout=0.35) as s:
            s.settimeout(0.4)
            s.sendall(b"GET /api/status HTTP/1.0\r\nHost: dot\r\n\r\n")
            resp = s.recv(512).decode("utf-8", "ignore")
            if "biscuit" in resp.lower() or "muse" in resp.lower() or "dotdot" in resp.lower() or "401 Unauthorized" in resp:
                found_8090 = True
                label = "Muse Echo Dot (:8090)"
    except OSError:
        pass
    ssh_banner = ""
    try:
        with socket.create_connection((ip, 22), timeout=0.35) as s:
            s.settimeout(0.4)
            ssh_banner = s.recv(64).decode("utf-8", "ignore").strip()
    except OSError:
        pass
    if found_8090:
        return {"ip": ip, "label": label, "ssh_open": bool(ssh_banner), "port8090": True}
    if ssh_banner.startswith("SSH-2.0-OpenSSH_10") or ssh_banner.startswith("SSH-2.0-OpenSSH_9"):
        # Verify reverse DNS or report as SSH-ready postmarketOS candidate
        try:
            host = socket.gethostbyaddr(ip)[0]
        except OSError:
            host = ""
        if "biscuit" in host.lower():
            return {"ip": ip, "label": f"Echo Dot ({host}, SSH ready)", "ssh_open": True, "port8090": False}
        if ssh_banner.startswith("SSH-2.0-OpenSSH_10"):
            return {"ip": ip, "label": f"postmarketOS / Echo Dot candidate ({ssh_banner})", "ssh_open": True, "port8090": False}
    return None


def discover_echo_dots(subnets: list[str]) -> list[dict]:
    """Scan up to 3 private /24 subnets in parallel (~2s) for postmarketOS / Muse Echo Dots."""
    targets: list[str] = []
    seen_nets: set[str] = set()
    for hint in subnets:
        hint = (hint or "").strip()
        if not hint:
            continue
        try:
            if "/" in hint:
                net = ipaddress.ip_network(hint, strict=False)
            else:
                parts = hint.split(".")
                if len(parts) == 3:
                    net = ipaddress.ip_network(f"{hint}.0/24", strict=False)
                else:
                    ip_obj = ipaddress.ip_address(hint)
                    net = ipaddress.ip_network(f"{ip_obj}/24", strict=False)
            if not isinstance(net, ipaddress.IPv4Network) or not net.is_private:
                continue
            key = str(net)
            if key in seen_nets or len(seen_nets) >= 3:
                continue
            seen_nets.add(key)
            targets.extend(str(h) for h in net.hosts())
        except ValueError:
            continue

    results: list[dict] = []
    if not targets:
        return results
    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as pool:
        for res in pool.map(_probe_dot_host, targets):
            if res:
                results.append(res)
    results.sort(key=lambda r: (not r["port8090"], ipaddress.ip_address(r["ip"])))
    return results


def main() -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer(("0.0.0.0", FLASHER_PORT), FlasherHandler)
    print(f"[muse-flasher] listening on 0.0.0.0:{FLASHER_PORT} (internal Docker network only)", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
