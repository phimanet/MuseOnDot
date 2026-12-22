# 🎙️ Muse on Echo Dot (2nd Gen) — True Standalone All-in-One Version

Turn an **Amazon Echo Dot (2nd Gen, `RS03QR`)** into a **100% self-contained Meta Muse speaker** — with the **Muse Relay (`dotdot bridge`)**, **auto-refreshing Muse token**, **hardware-synced 240 ms AEC (`call.sock`)**, **True Full-Duplex**, **Multi-Wi-Fi Manager**, and **iPhone PWA (`:8090`)** running **directly inside the Echo Dot itself**!

After the one-time setup, **no Docker server and no Linux PC is needed** — just plug the Echo Dot into any wall outlet on Wi-Fi and talk!

---

## How It Works
- **On-Dot Relay (`127.0.0.1:8765`):** `dotdot-bridge` runs locally on loopback inside the Echo Dot (never exposed to the LAN), holds your Meta Muse credentials (`0600` in `/var/lib/dotdot/musegadget/`), and auto-refreshes tokens every 6 hours via `https://api.muse.ai/device_token/refresh`.
- **On-Dot Voice & AEC:** `dotdot-satellite` connects to `ws://127.0.0.1:8765/ws` with hardware-synced 240 ms AEC (`call.sock` +30 dB AGC), True Full-Duplex (`half_duplex = false`), 120s idle auto-hangup, and 2-core far-field wake-word detection.
- **iPhone PWA & Multi-Wi-Fi (`http://<DOT_IP>:8090`):** Manage saved Wi-Fi networks, wake words, auto-lock timeout, and Muse credentials from your iPhone (tap **Share → Add to Home Screen**).
- **Zero-Trust Hardware Lock:** Sensitive changes (adding Wi-Fi, uploading Muse credentials, enabling SSH) require physically unlocking the Echo Dot first (`Mic`, `+`, `+`, `−`), and SSH is automatically disabled after setup.

---

## Quick Start (Convert One or Multiple Echo Dots)

```bash
chmod +x standalone-dot/convert_standalone_dot.sh
./standalone-dot/convert_standalone_dot.sh
```

1. **Choose `[1]`** to convert your stock Echo Dot (2nd Gen) over micro-USB (automatically backs up factory firmware to `~/EchoDot_Backups/<SERIAL>/`).
2. Plug the Dot into wall power, join **`biscuit-XXXX`** Wi-Fi on your phone, set a Dot username/password, and join your home Wi-Fi.
3. **Choose `[2]`** to install the **Standalone All-in-One Muse Relay** onto the Dot over Wi-Fi (you can push your `identity.json` / `pairing.json` / `sdk_token` right during Step 2, or upload a `.zip` anytime via `http://<DOT_IP>:8090`).
4. Repeat for your second Echo Dot!
