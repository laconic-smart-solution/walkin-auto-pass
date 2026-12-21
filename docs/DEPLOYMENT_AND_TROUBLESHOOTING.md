# Deployment, Device Setup & Troubleshooting Guide

## 1. Front Desk PC Deployment (Zero Python Required)
1. Ensure the Front Desk PC is connected to **`Zenichub_5Ghz`** (or wired into the `192.168.23.x` UDM-SE subnet).
2. Copy the contents of `dist\` to a permanent folder on the Front Desk PC (e.g., `C:\PMS_Walkin_AutoPass\`):
   - `PMS_Walkin_AutoPass.exe`
   - `config.json`
3. Double-click `PMS_Walkin_AutoPass.exe`.
   - If Windows Defender SmartScreen appears: click **More info → Run anyway**.
   - If Windows Firewall prompts: allow access on **Private** (and **Public** if Wi-Fi profile is Public) so ADMS (`8095`) and SIP (`5060`) can receive traffic from `192.168.23.121`.
   - Browser opens automatically at `http://localhost:8095`.
4. **Recommended Windows Settings on Front Desk PC:**
   - **Disable Sleep:** Set Power & Sleep → Sleep = **Never** when plugged in.
   - **Auto-Start on Boot:** Press `Win + R` → type `shell:startup` → create a shortcut to `PMS_Walkin_AutoPass.exe`.

---

## 1b. Ubuntu Server Deployment (systemd)
Runs from Python source as a background service, no EXE. Tested on Ubuntu 24.04 (Python 3.12); Ubuntu 22.04 (Python 3.10) also works.

1. Wired LAN on the `192.168.23.x` subnet with a fixed IP (DHCP reservation), e.g. `192.168.23.50`.
2. Get the code and install:
   ```bash
   git clone https://github.com/laconic-smart-solution/walkin-auto-pass.git
   cd walkin-auto-pass
   sudo bash deploy/install_ubuntu.sh 192.168.23.0/24 192.168.23.121
   ```
   The script installs Python packages in a venv, creates the `pms` service user, copies the code to `/opt/pms-walkin`, installs and starts the `pms-walkin` systemd service (auto-start on boot, restart on crash), adds `ufw` rules (TCP `8095` from the LAN, UDP `5060` from the SenseFace) and turns NTP on.
3. **Only one server may run.** Stop the Windows app and remove its startup shortcut first.
4. Move the data from the old PC into `/opt/pms-walkin/`: `config.json`, `day_passes.json`, `adms_queue.json`, `unlock_log.json` (and `alerts/` for snapshot history). Then:
   ```bash
   sudo chown -R pms:pms /opt/pms-walkin && sudo chmod 600 /opt/pms-walkin/config.json
   sudo systemctl restart pms-walkin
   ```
5. Open `http://<server-IP>:8095` from the front-desk browser and log in with `security.admin_token` from `config.json`. Alert sounds play in the browser (click the page once so the browser allows sound).
6. Point the SenseFace ADMS server address and SIP target to the server IP.

Operations:
- Logs: `journalctl -u pms-walkin -f` (the admin token is printed at start, so keep journal access to admins).
- Update: `git pull` in the checkout, then run `sudo bash deploy/install_ubuntu.sh` again (data files are kept).
- The dashboard **Stop** button exits the process; systemd starts it again after 5 s.
- The server itself plays no sound. Optional: `sudo apt install espeak-ng alsa-utils` on a machine with speakers enables the voice message and `custom_sound_path` WAV playback.

---

## 2. SenseFace 3A (`192.168.23.121`) Device Configuration

### A. Walk-in Keypad PIN Entry
- Always enter **2 steps** on the SenseFace 3A screen/keypad:
  1. Enter **User ID** (4–5 digits shown in Dashboard) → Press **OK**
  2. Enter **6-digit PIN** → Press **OK**
- Day Pass users get the lowest free internal `uid` and the default (empty) group, the same shape as users enrolled on the device. Verified 2026-12-21: a `uid` of 9000+ with `group_id="1"` made the keypad PIN fail.

### B. ADMS Cloud Server (Required for Phase 2 Phone Selfie `BIOPHOTO`)
1. Open **`⚙️ Settings`** in the Dashboard to view the Front Desk PC's LAN IP (e.g. `192.168.23.149`).
2. On SenseFace 3A screen: **Menu → Comm. → Cloud Server Setting (ADMS)**:
   - **Server Mode:** `ADMS`
   - **Enable Domain Name:** `Off`
   - **Server Address:** `<FrontDesk_PC_IP>` (e.g. `192.168.23.149`)
   - **Server Port:** `8095`
   - **HTTPS:** `Off`
3. Within 5–10 seconds, the Dashboard header badge will change from `ADMS: Waiting` to **`ADMS: Connected`**.

### C. SIP Doorbell / Video & Voice Call
- **For Dashboard Alert Only:** Set SenseFace 3A **Menu → Intercom → SIP Setting** to call `sip:reception@<FrontDesk_PC_IP>:5060`.
- **For 2-Way Voice/Video Softphone (MicroSIP / Linphone) on the same PC:**
  - Set `"sip": { "enabled": false, "port": 5060 }` in `config.json` so MicroSIP/Linphone can bind UDP `5060` without port conflict.

### D. ONVIF Camera Feed (`192.168.23.121`)
- Port `8000` (ONVIF) and Port `8554` (RTSP) are open on `192.168.23.121`, with ONVIF authentication enabled (`ter:NotAuthorized`).
- Check **Menu → Intercom / ONVIF** on the SenseFace 3A screen for the ONVIF username/password and RTSP path, enter the URL in **`⚙️ Settings` → `SenseFace 3A ONVIF RTSP URL`**, and click **Save Settings**.

---

## 3. Mobile Alerts (Telegram / LINE)
1. Open **`⚙️ Settings`** in the Dashboard.
2. **Telegram:** Create a bot via `@BotFather`, add it to your Staff Group, and enter **Telegram Bot Token** + **Telegram Chat ID**. Alerts will include the Entrance CCTV snapshot photo.
3. **LINE Official:** Enter **LINE Channel Access Token** + **LINE To User / Group ID**.

---

## 4. Rebuilding `PMS_Walkin_AutoPass.exe` from Source
If you edit `app.py`, `cctv_watcher.py`, `senseface_client.py`, `alerts.py`, `adms_manager.py`, or `sip_listener.py`:
```powershell
Stop-Process -Name "PMS_Walkin_AutoPass" -Force -ErrorAction SilentlyContinue
$env:OMP_NUM_THREADS = "1"
$env:OPENBLAS_NUM_THREADS = "1"
cd D:\laconic\PMS-walkin-auto-pass
C:\Users\ASUS\AppData\Local\Programs\Python\Python311\python.exe -m PyInstaller --onefile --name PMS_Walkin_AutoPass --clean --noconfirm app.py
Copy-Item config.json dist\config.json -Force
```
*(Setting `OMP_NUM_THREADS=1` and `OPENBLAS_NUM_THREADS=1` prevents OpenBLAS memory allocation failures during PyInstaller hook discovery on Windows.)*

---

## 5. Troubleshooting

| Symptom | Cause | Fix |
| :--- | :--- | :--- |
| Both SenseFace 3A & CCTV show `Offline (timed out)` | Host PC is on `192.168.0.x` or `192.168.7.x` instead of `192.168.23.x` | Connect PC to **`Zenichub_5Ghz`** (`192.168.23.x`) and check `ping 192.168.23.121`. |
| `[WinError 10040]` on SenseFace 3A | UDP socket buffer overflow on large `get_attendance` replies | Fixed in `senseface_client.py` (uses TCP `force_udp=False` primary). |
| Generated PIN doesn't open door | Typing 6-digit PIN without User ID, or a pass made by a build before 2026-12-21 (large `uid`, group 1) | Enter **ID → OK → PIN → OK**; re-create old passes with the current build. |
| False waiting alerts from corridor / indoor | Wide ROI capturing public hallway or glass reflection | Keep tight ROI `[0.42, 0.58, 0.72, 0.95]` & `min_person_height_ratio: 0.28`, or enable SenseFace 3A ONVIF. |
| SenseFace 3A ONVIF shows `Open ports: 8554, 8000` but no video | ONVIF `:8000` returns `401 NotAuthorized` for default passwords | Check ONVIF username/password on SenseFace 3A device menu. |
