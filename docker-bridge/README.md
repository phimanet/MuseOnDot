# 🎙️ Muse on Echo Dot (2nd Gen) — Docker Version

One portable Docker stack that **converts stock Echo Dot 2nd Gen devices** and **runs the 24/7 Meta Muse Voice Bridge**, managed from a single layman-friendly Web GUI (`:8766`). Each day's conversations are automatically organized in their own daily side chat (`Echo MM-DD-YYYY`) in the Muse app.

## OS Requirements
- **Docker Bridge Server:** Any **Linux** host running **Docker Engine + Docker Compose v2** (`x86_64` or `arm64`) — e.g., Ubuntu 22.04/24.04+, Debian 12+, Proxmox LXC/VM, Raspberry Pi OS 64-bit, or a Linux NAS.
- **Echo Dot USB Conversion (One-Time per Dot):** Requires a **Linux** PC with a USB port (either the Docker host itself with `/dev/bus/usb` mounted, **or** any separate Linux desktop/laptop/Ubuntu Live USB using the 1-line converter command shown in Step A of the Bridge Web UI).
- **Management & Pairing:** Any phone (iOS/Android) or desktop browser (Windows, macOS, Linux) on your local network.

## Security Architecture (Top to Bottom)
- **Two Isolated Containers:**
  - `muse-dot-bridge` runs **non-root (`uid 1000`)**, `cap_drop: [ALL]`, `no-new-privileges:true`, **zero USB access**, and holds your Muse credentials (`0600`) in `./data/musegadget/`.
  - `muse-flasher` handles USB OS flashing & 1-click Echo Dot SSH provisioning on a **private internal Docker network only** (no host ports) and **never mounts your Muse tokens**.
- **First-Time Forced Credential Change:** Boots with `admin` / `admin` (displayed on first boot) and forces creation of your own username & strong password before unlocking the dashboard.
- **Brute-Force Lockout & Audit Log:** 5 failed logins trigger a 5-minute cooldown; all security events are recorded in `./data/audit.log` (`0600`, never logs passwords or tokens).
- **Master Voice Kill Switch:** Pause or resume all connected Echo Dots in 1 click from your phone.
- **Auto-Lockdown on Provisioning:** When Step B finishes setting up a new Echo Dot, `sshd` is automatically stopped and disabled by default (re-enable anytime via `:8090` after physical unlock `Mic, +, +, −`).
- **HTTPS Ready:** Drop your HomeLab Local CA `cert.pem` & `key.pem` into `./certs/` and set `TLS_CERT_FILE` / `TLS_KEY_FILE` in `.env`.

## Quick Start (1 Command)
```bash
./start.sh
```
- On a **Linux desk PC / Pro Mini** (`/dev/bus/usb` detected): starts **both** the Bridge and USB Echo Dot Converter automatically.
- On a **Proxmox LXC** (no USB bus): starts the Bridge + Wi-Fi Auto-Provisioner cleanly (pass USB through later if desired).

Then open `http://<host-ip>:8766`, sign in with `admin` / `admin`, set your new login, and follow the 3-step guided page.
