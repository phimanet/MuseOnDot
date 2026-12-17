#!/usr/bin/env python3
"""Ensure today's Echo MM-DD-YYYY side chat exists in Muse and configure dotdot-bridge to use it.

Features:
- Uses an exclusive flock so concurrent midnight timer + bridge self-heal runs never race.
- Stores today's active UUID atomically with 0600 permissions in ~/.config/dotdot/daily_sidechat.json.
- If today's side chat was deleted in the Muse app (tombstoned UUID) or --force-recreate is passed,
  mints a fresh UUIDv4, creates a clean "Echo MM-DD-YYYY" side chat, and updates config.local.toml.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime
import fcntl
import json
import logging
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

STATE_DIR = Path(os.environ.get("MUSEGADGET_STATE_DIR", Path.home() / ".config/dotdot/musegadget"))
DAILY_STATE_FILE = Path.home() / ".config/dotdot/daily_sidechat.json"
LOCK_FILE = Path.home() / ".config/dotdot/.daily_sidechat.lock"
CONFIG_PATH = Path(
    os.environ.get(
        "DOTDOT_CONFIG",
        str(Path(__file__).resolve().parent / "dotdot-bridge/config.local.toml"),
    )
)


def atomic_write_text(path: Path, content: str, mode: int = 0o600) -> None:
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
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def load_daily_state(today_str: str) -> str | None:
    if not DAILY_STATE_FILE.exists():
        return None
    try:
        data = json.loads(DAILY_STATE_FILE.read_text(encoding="utf-8"))
        if data.get("date") == today_str and isinstance(data.get("uuid"), str) and data["uuid"].strip():
            return data["uuid"].strip()
    except Exception:
        pass
    return None


def save_daily_state(today_str: str, label: str, thread_uuid: str) -> None:
    payload = json.dumps({"date": today_str, "label": label, "uuid": thread_uuid}, indent=2) + "\n"
    atomic_write_text(DAILY_STATE_FILE, payload, mode=0o600)


async def ensure_sidechat(today_str: str, label: str, *, force_recreate: bool = False, quiet: bool = False) -> str:
    os.environ["MUSEGADGET_STATE_DIR"] = str(STATE_DIR)
    from musegadget import __version__, config, identity, muse_api, server_hosts, tls
    from musegadget.link_client import DeviceDescription, LinkSession

    tls.client_context()
    logging.getLogger("websockets").setLevel(logging.WARNING)

    pairing = config.load_json(config.PAIRING_FILE)
    if not pairing or not pairing.get("access_token"):
        raise RuntimeError(f"Not paired in {STATE_DIR}")

    ident = identity.load_or_create()
    node_id = ident.paired_node_id(pairing)
    if not node_id:
        raise RuntimeError("No paired node_id found")

    vms, status = await asyncio.wait_for(
        asyncio.to_thread(
            muse_api.fetch_vms_with_status,
            pairing["access_token"],
            muse_api.api_root(pairing.get("api_url_v2", "")),
        ),
        muse_api.FETCH_TIMEOUT_S,
    )
    if status == 401 and pairing.get("refresh_token"):
        sdk_path = STATE_DIR / "sdk_token"
        sdk_tok = sdk_path.read_text(encoding="utf-8").strip() if sdk_path.exists() else None
        if not quiet:
            print("Access token expired (401); refreshing via https://api.muse.ai/device_token/refresh...", file=sys.stderr)
        tokens, ref_status = await asyncio.wait_for(
            asyncio.to_thread(
                muse_api.refresh_device_token,
                pairing["refresh_token"],
                node_id,
                muse_api.api_root(),
                sdk_tok,
            ),
            muse_api.FETCH_TIMEOUT_S,
        )
        if tokens and ref_status == 200:
            import time
            pairing["access_token"] = tokens["access_token"]
            pairing["refresh_token"] = tokens["refresh_token"]
            pairing["access_token_saved_at"] = int(time.time())
            atomic_write_text(STATE_DIR / "pairing.json", json.dumps(pairing, indent=2) + "\n", mode=0o600)
            vms, status = await asyncio.wait_for(
                asyncio.to_thread(
                    muse_api.fetch_vms_with_status,
                    pairing["access_token"],
                    muse_api.api_root(pairing.get("api_url_v2", "")),
                ),
                muse_api.FETCH_TIMEOUT_S,
            )
    if status != 200 or not vms:
        raise RuntimeError(f"VM lookup failed (HTTP {status}, vms={len(vms) if vms else 0})")

    vm = vms[0]
    vm_id = muse_api.vm_session_id(vm)
    owner = config.pairing_owner(pairing)

    session = LinkSession(
        noise_host=server_hosts.noise_host(pairing.get("noise_host")),
        vm_id=vm_id,
        vm_auth_token=vm["vm_auth_token"],
        app_id="hatch-web",
        register_device=False,
        device=DeviceDescription(node_id, "Echo Dot Bridge", __version__, {}),
        run_command=lambda *unused: {"ok": False, "error": "unsupported"},
        owner_guard=lambda: config.pairing_is(owner),
    )

    saved_uuid = None if force_recreate else load_daily_state(today_str)
    stop = asyncio.Event()
    connection = asyncio.create_task(session.run(stop))
    try:
        await session.wait_transport_ready(20.0)
        if saved_uuid:
            sc = await session.open_side_chat(saved_uuid)
            if not quiet:
                print(f"Existing daily side chat check: label={label!r} uuid={saved_uuid} exists={sc.exists}", file=sys.stderr)
            if sc.exists:
                return saved_uuid
            if not quiet:
                print("Saved daily side chat was deleted; minting a fresh UUIDv4...", file=sys.stderr)

        new_uuid = str(uuid.uuid4())
        await session.send_chat(
            label,
            session_id=new_uuid,
            output_modality="text",
        )
        if not quiet:
            print(f"Created fresh daily side chat: label={label!r} uuid={new_uuid}", file=sys.stderr)
        save_daily_state(today_str, label, new_uuid)
        return new_uuid
    finally:
        stop.set()
        try:
            await asyncio.wait_for(connection, timeout=5.0)
        except Exception:
            connection.cancel()


def update_dotdot_config(thread_uuid: str, *, quiet: bool = False) -> bool:
    raw = CONFIG_PATH.read_text(encoding="utf-8")
    pattern = r'(^\[backends\.muse_gadget_call\][\s\S]*?^thread_id\s*=\s*)"[^"]*"'
    match = re.search(pattern, raw, flags=re.MULTILINE)
    if not match:
        raise RuntimeError(f"Could not find thread_id under [backends.muse_gadget_call] in {CONFIG_PATH}")
    current_val = match.group(0).rsplit('"', 2)[1]
    if current_val == thread_uuid:
        if not quiet:
            print(f"config.local.toml already set to thread_id={thread_uuid}", file=sys.stderr)
        return False
    updated = re.sub(pattern, rf'\1"{thread_uuid}"', raw, count=1, flags=re.MULTILINE)
    atomic_write_text(CONFIG_PATH, updated, mode=0o644)
    if not quiet:
        print(f"Updated {CONFIG_PATH} -> thread_id={thread_uuid}", file=sys.stderr)
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Ensure today's Echo MM-DD-YYYY Muse side chat exists.")
    parser.add_argument("--no-restart", action="store_true", help="Do not restart dotdot-bridge.service")
    parser.add_argument("--force-recreate", action="store_true", help="Always mint a fresh UUIDv4 for today")
    parser.add_argument("--print-uuid", action="store_true", help="Print only the active UUID to stdout")
    args = parser.parse_args()

    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "w", encoding="utf-8") as lock_fh:
        os.chmod(LOCK_FILE, 0o600)
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)

        today_str = datetime.datetime.now().strftime("%m-%d-%Y")
        label = f"Echo {today_str}"
        if not args.print_uuid:
            print(f"Ensuring daily side chat: {label}", file=sys.stderr)

        active_uuid = asyncio.run(
            ensure_sidechat(today_str, label, force_recreate=args.force_recreate, quiet=args.print_uuid)
        )
        changed = update_dotdot_config(active_uuid, quiet=args.print_uuid)
        if changed and not args.no_restart:
            subprocess.run(["systemctl", "--user", "restart", "dotdot-bridge.service"], check=True)
            if not args.print_uuid:
                print("Restarted dotdot-bridge.service", file=sys.stderr)

        if args.print_uuid:
            print(active_uuid)
    return 0


if __name__ == "__main__":
    sys.exit(main())
