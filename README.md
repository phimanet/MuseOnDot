# Muse on Echo Dot (2nd Gen) — All-in-One Converter & Voice Bridge

Turn a legacy **Amazon Echo Dot (2nd Generation, Model `RS03QR`, codename `biscuit`)** into a private, 100% Amazon-free, hardware-locked voice satellite for **Meta Muse** — complete with an **All-in-One Docker Converter & Bridge**, layman-friendly Web GUIs, **Smart Voice Barge-In**, and **zero first-word audio clipping**.

---

## Supported Hardware
- **Amazon Echo Dot (2nd Generation)** — Model **`RS03QR`** (2016 flat puck with micro-USB power, 3.5mm jack, and 4 buttons on top: `+`, `−`, `Mic`, `Action`).
- **Bridge Host:** Any Linux PC (e.g., Mini PC / Ubuntu / Linux Mint) or **Proxmox LXC** (`nesting=1`, 1–2 vCPU, 512 MB–1 GB RAM, 8 GB disk) with Docker & Docker Compose.
- **USB Cable:** A real **micro-USB data cable** (not charge-only) for the one-time OS conversion.

---

## Key Features
- **All-in-One Docker Stack (`docker-bridge/`):**
  - `muse-dot-bridge` (non-root `uid 1000`, `cap_drop: [ALL]`, zero USB access): runs the patched `dotdot` Rust bridge (`:8765`), Daily Side Chat scheduler (`Echo MM-DD-YYYY`), and Web GUI (`:8766`).
  - `muse-flasher` (isolated internal network, **zero access to Muse tokens**): flashes stock Echo Dot 2nd Gen devices over USB (`firebreak` → TWRP → Fire OS 6 `7623` on both slots → automatic factory backup → postmarketOS v1.0) and performs 1-click Wi-Fi auto-provisioning.
- **Studio-Grade Voice Experience:**
  - All 7 far-field beamformed microphones (`biscuit-mic-fireos6`).
  - **Zero First-Word Clipping:** Inaudible `biscuit-dsp` codec wake-dither + guarded `speech_started` handling.
  - **Ready-to-Speak Chime:** Soft ascending two-tone `"ba-ding!"` the instant Muse connects.
  - **Smart Voice Barge-In:** Adaptive residual echo gate + 1.5s stale-packet drop window so you can interrupt mid-sentence without self-echo cutouts.
  - **On-Device Wake Word:** Local `sherpa-onnx` (default `"Hello Muse, Hey Muse"`, customizable in the Dot Web GUI).
- **Top-to-Bottom Security:**
  - **Echo Dot Hardware Lock:** Boots locked (7 mics hardware-muted, red Mic LED ON, Action button blocked).
    - **Unlock (`<0.5s`):** `Mic`, `+`, `+`, `−`
    - **Lock:** `Mic`, `−`, `−`
    - **Idle Auto-Lock:** Configurable (`5–60 min`, default `15 min`) in the Dot Web GUI (`:8090`).
    - **Friend Handoff / Factory Reset:** Hold `+` and `−` together for **15 seconds** (or click **Factory Reset** in `:8090`).
  - **Hardware-Gated SSH:** Disabled automatically after provisioning or reset; can only be re-enabled from `:8090` after physically unlocking the Dot (`Mic, +, +, −`).
  - **Bridge Security:** Forced `admin / admin` credential change on first login, 5-attempt brute-force lockout, sliding Web GUI idle auto-logout, Master Voice Kill Switch, Security Audit Log (`0600`), HTTPS (`TLS_CERT_FILE` / `TLS_KEY_FILE`) support, and 1-click `.zip` backup export.
  - **Zero Transcript Logging:** Bridge and Dot logs record only anonymous technical telemetry — never spoken text, audio, or tokens.

---

## Total Setup Instructions (Start to Finish)

### Step 1 — Clone & Start the All-in-One Docker Stack
On your Linux PC (for USB flashing + Bridge) or Proxmox LXC (for Bridge):

```bash
git clone https://github.com/<YOUR_USERNAME>/Muse_on_Dot.git
cd Muse_on_Dot/docker-bridge
./start.sh
```
- On a **Linux PC with USB**: `./start.sh` automatically enables **both** the Bridge and the USB Echo Dot Converter.
- On a **Proxmox LXC (no USB)**: `./start.sh` starts the Bridge + Wi-Fi Auto-Provisioner cleanly.

### Step 2 — Sign In & Secure the Bridge Web GUI
1. Open **`http://<bridge-host-ip>:8766`** in your browser (phone, iPad, or PC).
2. Sign in with the temporary first-boot login: **`admin`** / **`admin`**.
3. You will immediately be prompted to **create your own username and strong password** (min 8 characters).

### Step 3 — Connect Meta Muse (One Time)
1. In the **Muse phone app**, enable: `Settings → Devices → Developer mode → Allow community devices`.
2. Get a free Muse SDK token (`mgst_...`) at `https://gadgets.muse.ai/settings/sdk-tokens`.
3. On any Linux PC with Bluetooth, run once:
   ```bash
   sudo ./bluez_prep.sh
   ./pair_muse.sh
   ```
   Paste your `mgst_...` token at the hidden prompt and tap **Add device** in the Muse app to pair `MuseGadgetXXXXXX`.
4. Upload the generated 3 files (`identity.json`, `pairing.json`, `sdk_token` from `~/.config/dotdot/musegadget/`) into **Step 1 — Connect to Meta Muse** in the Bridge Web GUI (`:8766`).
   - *These Muse credentials stay **only** on the Bridge (`0600`) — they are never copied to any Echo Dot.*

### Step 4 — Convert a Stock Echo Dot 2nd Gen (via Web GUI)
*(Linux PC with USB cable connected; first run `sudo ./host_prep.sh` once on the host to install udev rules and stop ModemManager.)*

1. In the Bridge Web GUI (`:8766`), scroll to **✨ Convert & Provision a New Echo Dot (All-in-One)**.
2. Unplug the Echo Dot, **press and hold the Action button (`•`)**, and plug the micro-USB cable into your PC.
3. Click **⚡ Start USB OS Conversion** and release the Action button when the Dot's light ring turns green.
   - The isolated `muse-flasher` container automatically verifies SHA-256 checksums, unlocks via `firebreak`, flashes Fire OS 6 (`7623`) to both slots, saves your 108 MB factory backup into `docker-bridge/dot-factory-backups/`, and installs postmarketOS v1.0.
   - **Do not unplug the Echo Dot** until the progress bar hits `100%`.

### Step 5 — Join Wi-Fi & 1-Click Auto-Provision
1. Unplug the Echo Dot from USB and plug it into wall power.
2. On your phone, join the open **`biscuit-XXXX`** Wi-Fi hotspot, open the setup page, set your Dot username/password, and connect it to your **trusted home Wi-Fi**.
3. After reboot, the Dot connects to your Wi-Fi (and speaks its IP address out loud once provisioned).
4. Back in the Bridge Web GUI (`:8766`) under **Step B — Auto-Provision After Wi-Fi Setup**:
   - Enter the Dot's **IP address**, **username**, and **password**.
   - Keep **"Disable SSH automatically when finished"** checked.
   - Click **🚀 Finish Dot Setup (1-Click)**.
   - The container installs `dotdot-satellite`, `libsherpa-onnx-c-api.so`, the wake-word model, `biscuit-pinlock`, and the `:8090` Dot Web GUI, pre-configures your Bridge IP & secret token, and locks down SSH automatically.

### Step 6 — Unlock & Talk!
1. On top of the Echo Dot, press **`Mic` → `+` → `+` → `−`** (red Mic light turns OFF in `<0.5s`).
2. Say **"Hello Muse"** (or whatever wake word you set at `http://<dot-ip>:8090`).
3. Wait ~2 seconds for the soft **"ba-ding!"** ready chime, then ask your question!
4. To interrupt mid-sentence, speak clearly over the reply (Smart Voice Barge-In) or tap the **Action button (`•`)**.
5. When done, press **`Mic` → `−` → `−`** to lock immediately — or let **Idle Auto-Lock** lock it automatically after 15 minutes.

---

## Backup & Restore
- **Bridge Web GUI (`:8766`):** Click **📦 Export Backup** to download a portable `.zip`.
- **Echo Dot Web GUI (`:8090`):** Click **📦 Export Archive** to download your Dot settings.
- **CLI Archive:** Run `./export_archive.sh` (excludes secrets by default; pass `--include-secrets` for private offline vault storage).
