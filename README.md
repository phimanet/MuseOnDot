# 🎙️ Muse on Echo Dot (2nd Gen) — All-in-One on Personal Linux PC

Turn an old **Amazon Echo Dot (2nd Generation)** into a private, Amazon-free, full-duplex voice speaker for **Meta Muse** — featuring hardware-synced on-Dot echo cancellation, automatic **daily side chats** (each day's conversations are neatly organized in their own `Echo MM-DD-YYYY` side chat in the Muse app), guided 1-line OS conversion, automatic factory backups, 1-line Restore-to-Stock Alexa, and a simple web control center.

> **Looking for the Docker Server version?** See [`docker-bridge/README.md`](docker-bridge/README.md) for the **All-in-One Docker Version** (recommended for Proxmox / Docker home servers).
>
> **How traffic flows:** See the visual architecture diagrams in [`docs/`](docs/).
>
> **Open to Inspect & Improve:** Everyone is welcome to inspect every line of code, audit the security posture, open issues, fork, and submit pull requests to make this even better!

---

## OS Requirements (Both Versions)

| Version | Bridge Host OS | USB Conversion Computer (One-Time Flash) |
| :--- | :--- | :--- |
| **All-in-One on Personal Linux PC** *(this guide)* | **Linux** (Ubuntu 22.04/24.04+, Debian 12+, Linux Mint 21+, or Pop!_OS — `x86_64` or `arm64`) with `systemd`, Python 3.10+, and Bluetooth LE for initial Muse pairing. | Same Linux PC (uses a USB 2.0/3.0 port with a micro-USB data cable). |
| **Docker Version** ([`docker-bridge/README.md`](docker-bridge/README.md)) | **Any Linux Docker host** (Ubuntu/Debian, Proxmox LXC/VM, Raspberry Pi OS 64-bit, or Linux NAS) with Docker Engine + Docker Compose v2 (`x86_64` or `arm64`). | Any **Linux PC** with a USB port — either the Docker host itself (if USB is passed through) **or** any separate Linux desktop/laptop running the 1-line converter command from the Bridge Web GUI. |

> **Note for Windows / macOS users:** You can manage the Web Control Center and pair Muse from any phone, Windows, or Mac browser, but the one-time **USB Echo Dot OS conversion** currently requires a **Linux** computer (native Linux or a live Ubuntu USB stick) for reliable MediaTek BootROM / Fastboot / ADB USB access.

---

## What You Need
1. **An Amazon Echo Dot (2nd Generation)** — the flat plastic puck with a **micro-USB plug** and 4 buttons on top (`+`, `−`, `Mic`, `Action`). *(Model `RS03QR` printed on the rubber bottom.)*
2. **A micro-USB data cable** (one that can transfer files, not a charge-only cable).
3. **A Linux computer** (Ubuntu, Linux Mint, or a Mini PC) connected to your home Wi-Fi or Ethernet.
4. **Your phone** with the **Meta Muse** app installed.

---

## Step 1 — Run the 1-Command Installer on Your Linux Computer
> **What this step does:** Sets up your Linux computer as the private "Bridge" that connects your Echo Dot to Meta Muse, prepares USB/Bluetooth permissions, pairs your Muse account once, and starts the easy Web Control Center so you never need the terminal again.

Open the **Terminal** app on your Linux computer, paste these 3 lines, and press **Enter**:

```bash
git clone https://github.com/phimanet/MuseOnDot.git
cd MuseOnDot
./setup.sh
```

The guided installer will automatically:
- Prepare your computer's USB and Bluetooth permissions.
- Walk you through connecting your **Meta Muse** app (just paste your free token from `gadgets.muse.ai/settings/sdk-tokens` and tap **Add device** in the Muse app).
- Start the **Web Control Center** and print a link like **`http://192.168.1.100:8766`**.

*(That's the ONLY time you need the terminal — everything else happens in your web browser!)*

---

## Step 2 — Open the Web Control Center
> **What this step does:** Locks down your new Bridge Control Center with your own private username and password so nobody else on your network can change your settings or access your Muse connection.

1. Open the link shown in the terminal (**`http://<your-computer-ip>:8766`**) on your phone, iPad, or computer.
2. Sign in with the temporary first-time login: **`admin`** / **`admin`**.
3. Pick your own **new username and password** when prompted.

---

## Step 3 — Convert Your Echo Dot (Guided in the Web Page)
> **What this step does:** Safely backs up your Echo Dot's original factory software to your computer, removes Amazon/Alexa completely, and installs clean open-source Linux onto the Echo Dot over USB.

1. Scroll to **✨ Convert & Provision a New Echo Dot** on the web page.
2. **Unplug** your Echo Dot.
3. **Press and hold the Action button (`•`)** on top of the Echo Dot, then **plug the USB cable** into your Linux computer.
4. Click **⚡ Start USB OS Conversion** on the web page.
5. **Let go of the Action button** when the light ring turns green, and wait for the progress bar to reach **100%** *(do not unplug it while it's working!)*.

---

## Step 4 — Connect Your Echo Dot to Wi-Fi & Finish Setup
> **What this step does:** Connects your newly converted Echo Dot to your home Wi-Fi, then automatically installs the wake-word engine, hardware microphone lock, Echo Dot web settings page (`:8090`), and private link to your Bridge — and turns developer SSH access OFF for security.

1. Unplug the Echo Dot from your computer and plug it into **wall power**.
2. On your phone, open **Wi-Fi Settings** and join the open network named **`biscuit-XXXX`**.
3. Follow the screen on your phone to choose your **home Wi-Fi** and set a password for the Echo Dot.
4. Back in the Web Control Center (**`http://<your-computer-ip>:8766`**), scroll to **Step B — Auto-Provision**:
   - Type in your Echo Dot's **IP address**, **username**, and **password**.
   - Click **🚀 Finish Dot Setup (1-Click)**.
5. Wait ~1 minute — your Echo Dot will finish setting itself up and automatically lock down developer access.

---

## Everyday Controls (Cheat Sheet)
> **What this section does:** Quick reference for unlocking/locking the microphones, talking to Muse, changing your wake word, or wiping the Echo Dot if you ever give it to a friend.

| What you want to do | What to press or say |
| :--- | :--- |
| **Unlock the Echo Dot** *(red light turns OFF)* | Press **`Mic`**, then **`+`**, **`+`**, **`−`** |
| **Talk to Muse** | Say **"Hello Muse"** → wait ~2 seconds for the soft **"ba-ding!"** chime → ask your question |
| **Interrupt mid-sentence** | Speak clearly over the answer, or tap the **Action button (`•`)** |
| **Lock the Echo Dot** *(red light turns ON, mics off)* | Press **`Mic`**, then **`−`**, **`−`** *(or wait 15 min for automatic Idle Lock)* |
| **Change wake word or auto-lock time** | Open **`http://<echo-dot-ip>:8090`** in your browser |
| **Pause all Echo Dots from your phone** | Click **⏸️ Pause All Dots** in **`http://<computer-ip>:8766`** |
| **Wipe & hand off to a friend** | Hold **`+`** and **`−`** together for **15 seconds** (or click **Factory Reset** on `:8090`) |

---

## Privacy & Peace of Mind
- **100% Amazon-Free:** Alexa and Amazon's software are completely removed.
- **Microphones Off by Default:** Boots locked with all 7 microphones hardware-muted and the red light ON; auto-locks again after 15 minutes of inactivity.
- **No Hidden Recordings:** Neither the Echo Dot nor the Bridge saves audio recordings or voice transcripts.
- **Protected Tokens:** Your Meta Muse login stays only on your home computer — never stored on the Echo Dot.
