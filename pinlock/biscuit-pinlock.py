#!/usr/bin/env python3
"""Silent physical button-combo power-up lock + 15s hardware handoff reset for Echo Dot 2.

Instant-unlock architecture (<0.5s unlock latency):
- dotdot-satellite stays running and warmed up (sherpa-onnx model already in RAM, bridge connected).
- While LOCKED:
  1. Hardware-mutes all 7 mics via /run/biscuit-audio/control (red Mic LED ON, zero audio).
  2. Holds an exclusive kernel EVIOCGRAB on mt6779-keypad (Action button), so pressing the
     Action button is completely blocked from reaching dotdot-satellite.
- Unlock combo (while LOCKED):   Press Mic (KEY_MUTE), then '+', '+', '-'.
- Lock combo   (while UNLOCKED): Press Mic (KEY_MUTE), then '-', '-'.
- Handoff / Factory Config Reset (anytime):
  Hold '+' (KEY_VOLUMEUP) and '-' (KEY_VOLUMEDOWN) TOGETHER for 15 seconds:
  - At 10s held: LED ring flashes amber warning (release either button to cancel).
  - At 15s held: LED ring flashes bright red, wipes all personal tokens/Wi-Fi/SSH/account
    data while preserving postmarketOS, factory firmware, dotdot, wake-word model, and
    biscuit-pinlock, then reboots into the open biscuit-XXXX setup hotspot.
"""
from __future__ import annotations

import fcntl
import glob
import os
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path

EV_KEY = 1
KEY_MUTE = 113
KEY_VOLUMEDOWN = 114
KEY_VOLUMEUP = 115
INPUT_EVENT_FMT = "qqHHi"
INPUT_EVENT_SIZE = struct.calcsize(INPUT_EVENT_FMT)

# Linux <linux/input.h>: #define EVIOCGRAB _IOW('E', 0x90, int)
EVIOCGRAB = 0x40044590

AUDIO_CONTROL = Path("/run/biscuit-audio/control")
AUDIO_MUTED = Path("/run/biscuit-audio/muted")
AUDIO_VOLUME = Path("/run/biscuit-audio/volume")
RING_CONTROL = Path("/run/biscuit-ring/control")
LOCK_RUN_DIR = Path("/run/biscuit-pinlock")
LOCK_STATE_FILE = LOCK_RUN_DIR / "locked"

UNLOCK_SEQ = (KEY_VOLUMEUP, KEY_VOLUMEUP, KEY_VOLUMEDOWN)
LOCK_SEQ = (KEY_VOLUMEDOWN, KEY_VOLUMEDOWN)
COMBO_TIMEOUT_S = 6.0

RESET_WARN_S = 10.0
RESET_HOLD_S = 15.0


def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"{ts} biscuit-pinlock: {msg}", flush=True)


def find_input_device(target_name: str) -> str | None:
    for path in sorted(glob.glob("/dev/input/event*")):
        sysfs = f"/sys/class/input/{os.path.basename(path)}/device/name"
        try:
            if Path(sysfs).read_text(encoding="utf-8").strip() == target_name:
                return path
        except OSError:
            continue
    return None


def write_fifo(path: Path, cmd: str) -> bool:
    if not path.exists():
        return False
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_NONBLOCK)
        try:
            os.write(fd, (cmd.strip() + "\n").encode("ascii"))
            return True
        finally:
            os.close(fd)
    except OSError as exc:
        log(f"fifo write failed ({path}: {cmd!r}): {exc}")
        return False


def send_audio_cmd(cmd: str) -> bool:
    return write_fifo(AUDIO_CONTROL, cmd)


def send_ring_cmd(cmd: str) -> bool:
    return write_fifo(RING_CONTROL, cmd)


def read_int_file(path: Path, default: int) -> int:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except Exception:
        return default


PINLOCK_CONF = Path("/etc/dotdot/pinlock.conf")
SATELLITE_LOG = Path("/tmp/dotdot-satellite.log")


def read_auto_lock_minutes() -> int:
    """Read idle auto-lock timeout in minutes from /etc/dotdot/pinlock.conf (0 = disabled, default 15)."""
    try:
        if PINLOCK_CONF.is_file():
            for line in PINLOCK_CONF.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith("AUTO_LOCK_MINUTES="):
                    val = int(line.split("=", 1)[1].strip())
                    return max(0, min(240, val))
    except Exception:
        pass
    return 15


def get_satellite_log_mtime() -> float:
    try:
        return SATELLITE_LOG.stat().st_mtime
    except OSError:
        return 0.0


def ensure_satellite_started() -> None:
    try:
        res = subprocess.run(
            ["rc-service", "dotdot-satellite", "status"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        if res.returncode != 0:
            subprocess.run(
                ["rc-service", "dotdot-satellite", "start"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
    except Exception as exc:
        log(f"ensure dotdot-satellite started error: {exc}")


def write_lock_state(locked: bool) -> None:
    try:
        LOCK_RUN_DIR.mkdir(parents=True, exist_ok=True)
        LOCK_STATE_FILE.write_text("1\n" if locked else "0\n", encoding="utf-8")
    except OSError:
        pass


def set_action_grab(action_fd: int | None, grab: bool) -> None:
    if action_fd is None:
        return
    try:
        fcntl.ioctl(action_fd, EVIOCGRAB, 1 if grab else 0)
        while True:
            try:
                if len(os.read(action_fd, INPUT_EVENT_SIZE)) < INPUT_EVENT_SIZE:
                    break
            except BlockingIOError:
                break
    except OSError as exc:
        log(f"EVIOCGRAB({int(grab)}) on Action button failed: {exc}")


def engage_lock(action_fd: int | None, restore_vol: int | None = None) -> None:
    t0 = time.monotonic()
    write_lock_state(True)
    set_action_grab(action_fd, True)
    if restore_vol is not None:
        send_audio_cmd(f"volume {restore_vol}")
    send_audio_cmd("mute")
    ms = int((time.monotonic() - t0) * 1000)
    log(f"LOCKED in {ms}ms (mics hardware-muted, red Mic LED ON, Action button grabbed, dotdot-satellite kept warm)")


def engage_unlock(action_fd: int | None, restore_vol: int | None = None) -> None:
    t0 = time.monotonic()
    write_lock_state(False)
    if restore_vol is not None:
        send_audio_cmd(f"volume {restore_vol}")
    send_audio_cmd("unmute")
    set_action_grab(action_fd, False)
    ms = int((time.monotonic() - t0) * 1000)
    log(f"UNLOCKED in {ms}ms (mics unmuted, red Mic LED OFF, Action button released — ready immediately)")


def _rm_path(p: Path) -> None:
    try:
        if p.is_symlink() or p.is_file():
            p.unlink(missing_ok=True)
        elif p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
    except OSError as exc:
        log(f"reset cleanup warning for {p}: {exc}")


def _clear_dir_contents(d: Path) -> None:
    if not d.is_dir():
        return
    for child in d.iterdir():
        _rm_path(child)


def perform_handoff_reset() -> None:
    """Erase all personal tokens, Wi-Fi, SSH keys, and owner account; preserve OS & software; reboot."""
    log("HANDOFF RESET TRIGGERED (+ and - held 15s) — wiping personal config and tokens!")
    send_ring_cmd("stop act_error")
    send_ring_cmd("play act_error 4 #FF0000")
    send_audio_cmd("mute")

    # 1. Stop dotdot-satellite and disable SSH by default for handoff security
    subprocess.run(
        ["rc-service", "dotdot-satellite", "stop"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=10,
        check=False,
    )
    subprocess.run(
        ["rc-service", "sshd", "stop"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=10,
        check=False,
    )
    subprocess.run(
        ["rc-update", "del", "sshd", "default"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=10,
        check=False,
    )

    # 2. Wipe personal Muse tokens & scrub config (preserve loopback relay in Standalone Mode)
    _clear_dir_contents(Path("/var/lib/dotdot/musegadget"))
    standalone_mode = Path("/var/lib/dotdot/bridge.toml").is_file()
    if standalone_mode:
        import secrets
        env_path = Path("/var/lib/dotdot/.env")
        try:
            fd = os.open(str(env_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(f"DOTDOT_TOKEN={secrets.token_hex(32)}\n")
        except OSError as exc:
            log(f"standalone .env regen warning: {exc}")
    else:
        _rm_path(Path("/var/lib/dotdot/.env"))
    cfg_path = Path("/var/lib/dotdot/config.local.toml")
    if cfg_path.is_file():
        try:
            raw = cfg_path.read_text(encoding="utf-8")
            new_url = 'bridge_url = "ws://127.0.0.1:8765/ws"' if standalone_mode else 'bridge_url = ""'
            raw = re.sub(r'(?m)^bridge_url\s*=\s*"[^"]*"', new_url, raw)
            raw = re.sub(r'(?m)^device_id\s*=\s*"[^"]*"', 'device_id = "echo-dot-1"', raw)
            raw = re.sub(r'(?m)^wake_word_phrase\s*=\s*"[^"]*"', 'wake_word_phrase = "hello muse, hey muse"', raw)
            cfg_path.write_text(raw, encoding="utf-8")
        except OSError as exc:
            log(f"config scrub warning: {exc}")

    # 3. Wipe Wi-Fi credentials
    _rm_path(Path("/etc/wpa_supplicant/wpa_supplicant.conf"))
    _clear_dir_contents(Path("/opt/persist/wpa_supplicant"))

    # 4. Wipe SSH authorized_keys, persisted SSH/account/Bluetooth state, and provisioned marker
    for auth_keys in glob.glob("/home/*/.ssh/authorized_keys") + ["/root/.ssh/authorized_keys"]:
        _rm_path(Path(auth_keys))
    _clear_dir_contents(Path("/opt/persist/account"))
    _clear_dir_contents(Path("/opt/persist/ssh"))
    _clear_dir_contents(Path("/opt/persist/bluetooth"))
    _rm_path(Path("/opt/persist/provisioned"))

    # 5. Clear logs so zero session traces remain
    for log_file in ("/tmp/dotdot-satellite.log", "/tmp/biscuit-pinlock.log"):
        try:
            Path(log_file).write_text("", encoding="utf-8")
        except OSError:
            pass

    os.sync()
    time.sleep(1.5)
    subprocess.run(["reboot"], check=False)


def main() -> int:
    running = True

    def handle_sig(_signum, _frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)

    deadline = time.monotonic() + 30.0
    pmic_path = None
    gpio_path = None
    action_path = None
    while time.monotonic() < deadline and running:
        pmic_path = find_input_device("mtk-pmic-keys")
        gpio_path = find_input_device("gpio-keys")
        action_path = find_input_device("mt6779-keypad")
        if pmic_path and gpio_path and AUDIO_CONTROL.exists():
            break
        time.sleep(0.5)

    if not pmic_path or not gpio_path:
        log(f"ERROR: missing input devices (mtk-pmic-keys={pmic_path}, gpio-keys={gpio_path})")
        return 1

    log(f"Watching mtk-pmic-keys={pmic_path}, gpio-keys={gpio_path}, action={action_path}")
    pmic_fd = os.open(pmic_path, os.O_RDONLY | os.O_NONBLOCK)
    gpio_fd = os.open(gpio_path, os.O_RDONLY | os.O_NONBLOCK)
    action_fd = os.open(action_path, os.O_RDONLY | os.O_NONBLOCK) if action_path else None
    watch_fds = [pmic_fd, gpio_fd] + ([action_fd] if action_fd is not None else [])

    # Power-up default: LOCKED, while keeping dotdot-satellite running & warmed up in background.
    locked = True
    engage_lock(action_fd)
    ensure_satellite_started()

    combo_active = False
    combo_deadline = 0.0
    combo_count = 0
    saved_volume: int | None = None
    re_mute_at: float | None = None
    last_guard_check = time.monotonic()
    last_activity_at: float | None = None
    last_sat_mtime = get_satellite_log_mtime()
    auto_lock_min = read_auto_lock_minutes()
    last_conf_check = time.monotonic()

    # Track simultaneous '+' and '-' hold for 15s handoff reset
    vol_up_held = False
    vol_down_held = False
    reset_hold_start: float | None = None
    reset_warned = False

    try:
        while running:
            now = time.monotonic()

            # Check 15-second simultaneous '+' and '-' hold
            if reset_hold_start is not None:
                held_s = now - reset_hold_start
                if not reset_warned and held_s >= RESET_WARN_S:
                    reset_warned = True
                    log("Reset hold warning (10s/15s) — flashing ring; release to cancel")
                    send_ring_cmd("play act_error 6")
                elif held_s >= RESET_HOLD_S:
                    perform_handoff_reset()
                    break

            # Delayed re-mute right after a Mic press while LOCKED
            if re_mute_at is not None and now >= re_mute_at:
                re_mute_at = None
                if locked and read_int_file(AUDIO_MUTED, 1) == 0:
                    send_audio_cmd("mute")

            # Combo timeout expiry
            if combo_active and now >= combo_deadline:
                if locked and combo_count > 0 and saved_volume is not None:
                    send_audio_cmd(f"volume {saved_volume}")
                combo_active = False
                combo_count = 0
                saved_volume = None

            # Periodic safeguard while LOCKED, and idle auto-lock check while UNLOCKED
            if (now - last_conf_check) >= 5.0:
                last_conf_check = now
                auto_lock_min = read_auto_lock_minutes()
                if not locked:
                    cur_mtime = get_satellite_log_mtime()
                    if cur_mtime > last_sat_mtime:
                        last_sat_mtime = cur_mtime
                        last_activity_at = now
                    if auto_lock_min > 0 and last_activity_at is not None:
                        if (now - last_activity_at) >= (auto_lock_min * 60.0):
                            log(f"Idle auto-lock triggered after {auto_lock_min} min of inactivity")
                            locked = True
                            combo_active = False
                            combo_count = 0
                            saved_volume = None
                            last_activity_at = None
                            engage_lock(action_fd)

            if locked and (now - last_guard_check) >= 1.0:
                last_guard_check = now
                if read_int_file(AUDIO_MUTED, 1) == 0:
                    send_audio_cmd("mute")

            rlist, _, _ = select.select(watch_fds, [], [], 0.1)
            for fd in rlist:
                while True:
                    try:
                        chunk = os.read(fd, INPUT_EVENT_SIZE)
                    except BlockingIOError:
                        break
                    if len(chunk) < INPUT_EVENT_SIZE:
                        break
                    if fd == action_fd:
                        continue

                    _sec, _usec, ev_type, code, value = struct.unpack(INPUT_EVENT_FMT, chunk)
                    if ev_type != EV_KEY:
                        continue

                    now = time.monotonic()

                    # Track '+' and '-' hold state (value=1 press, value=0 release)
                    if code == KEY_VOLUMEUP:
                        if value == 1:
                            vol_up_held = True
                        elif value == 0:
                            vol_up_held = False
                    elif code == KEY_VOLUMEDOWN:
                        if value == 1:
                            vol_down_held = True
                        elif value == 0:
                            vol_down_held = False

                    if vol_up_held and vol_down_held:
                        if reset_hold_start is None:
                            reset_hold_start = now
                            reset_warned = False
                            combo_active = False
                            combo_count = 0
                            log("Both '+' and '-' held — hold 15s for handoff reset")
                    elif reset_hold_start is not None:
                        held_s = now - reset_hold_start
                        reset_hold_start = None
                        if reset_warned:
                            send_ring_cmd("stop act_error")
                            reset_warned = False
                        log(f"Handoff reset cancelled after {held_s:.1f}s")

                    # Only process lock/unlock combos on key-down (value == 1)
                    if value != 1:
                        continue
                    if not locked:
                        last_activity_at = now

                    if code == KEY_MUTE:
                        saved_volume = read_int_file(AUDIO_VOLUME, 50)
                        combo_active = True
                        combo_count = 0
                        combo_deadline = now + COMBO_TIMEOUT_S
                        if locked:
                            re_mute_at = now + 0.08
                            log("Mic pressed while LOCKED — waiting for '+', '+', '-' to unlock")
                        else:
                            log("Mic pressed while UNLOCKED — waiting for '-', '-' to lock (or normal mute)")

                    elif combo_active and locked:
                        expected = UNLOCK_SEQ[combo_count]
                        if code == expected:
                            combo_count += 1
                            combo_deadline = now + COMBO_TIMEOUT_S
                            log(f"Unlock progress: {combo_count}/{len(UNLOCK_SEQ)}")
                            if combo_count >= len(UNLOCK_SEQ):
                                locked = False
                                combo_active = False
                                combo_count = 0
                                last_activity_at = now
                                last_sat_mtime = get_satellite_log_mtime()
                                engage_unlock(action_fd, restore_vol=saved_volume)
                                saved_volume = None
                                re_mute_at = None
                        else:
                            if combo_count > 0 and saved_volume is not None:
                                send_audio_cmd(f"volume {saved_volume}")
                            combo_active = False
                            combo_count = 0
                            saved_volume = None

                    elif combo_active and not locked:
                        expected = LOCK_SEQ[combo_count]
                        if code == expected:
                            combo_count += 1
                            combo_deadline = now + COMBO_TIMEOUT_S
                            log(f"Lock progress: {combo_count}/{len(LOCK_SEQ)}")
                            if combo_count >= len(LOCK_SEQ):
                                locked = True
                                combo_active = False
                                combo_count = 0
                                engage_lock(action_fd, restore_vol=saved_volume)
                                saved_volume = None
                        else:
                            combo_active = False
                            combo_count = 0
                            saved_volume = None
    finally:
        set_action_grab(action_fd, False)
        for fd in watch_fds:
            try:
                os.close(fd)
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--factory-reset":
        perform_handoff_reset()
        sys.exit(0)
    sys.exit(main())
