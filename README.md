# PMS Walk-in Auto Pass System (`D:\laconic\PMS-walkin-auto-pass`)

Integrated Entrance Monitoring, Multi-Channel Guest-Waiting Alert System, 1-Click Remote Door Unlock, Walk-in Day Pass Auto-PIN, ADMS Phone Selfie Face Enrollment, and SIP Doorbell Listener for **ZenicHub / Laconic Co-working Space**.

## Quick Start
- **Standalone EXE (No Python Needed):** Copy `dist\PMS_Walkin_AutoPass.exe` + `dist\config.json` to the Front Desk PC (`Zenichub_5Ghz` / `192.168.23.x`) and double-click `PMS_Walkin_AutoPass.exe`.
- **From Source (Python 3.11):** Run `start_walkin_system.bat` or `python app.py`.
- **Ubuntu server (systemd):** `sudo bash deploy/install_ubuntu.sh` (see the Deployment guide, section 1b).
- **Web Console:** `http://localhost:8095` (or `http://<FrontDesk_PC_IP>:8095` from other `192.168.23.x` devices)
- **Login from other devices:** enter the Admin Token (printed in the server console, also in ⚙️ Settings). The Front Desk PC itself (`localhost`) needs no login.
- **Phone Selfie Enrollment:** click **📱 Phone Selfie Link** in the console to get a one-time `http://<FrontDesk_PC_IP>:8095/enroll?t=...` link (30 min, single use).
- **PMS webhook:** `POST /api/pms/webhook` with header `Authorization: Bearer <admin_token>`. See [API reference](docs/API_AND_CONFIG_REFERENCE.md).

## Project Structure
```text
D:\laconic\PMS-walkin-auto-pass\
├── app.py                     # Main HTTP server, Web Console, /enroll, /iclock/* ADMS endpoints
├── cctv_watcher.py            # Entrance CCTV RTSP watcher, doorstep ROI & close-up person filter
├── senseface_client.py        # ZKTeco SenseFace 3A TCP/UDP (4370) client (Unlock, Clock Sync, PINs)
├── adms_manager.py            # ZKTeco ADMS Push command queue & BIOPHOTO JPEG encoder
├── alerts.py                  # Musical alert songs, TTS voice, repeat-until-ack & Telegram/LINE
├── sip_listener.py            # Lightweight SIP UDP (:5060) Call Button listener
├── config.json                # Runtime configuration (saved automatically from UI Settings)
├── start_walkin_system.bat    # Python auto-setup & launcher
├── requirements.txt           # Python dependencies (Linux / source installs)
├── deploy/
│   ├── install_ubuntu.sh      # Ubuntu installer: venv, service user, systemd, ufw
│   └── pms-walkin.service     # systemd unit
├── dist\
│   ├── PMS_Walkin_AutoPass.exe
│   └── config.json
└── docs\
    ├── ARCHITECTURE_AND_WORKFLOW.md
    ├── API_AND_CONFIG_REFERENCE.md
    └── DEPLOYMENT_AND_TROUBLESHOOTING.md
```

## Detailed Documentation
1. [Architecture & Operational Workflow](docs/ARCHITECTURE_AND_WORKFLOW.md) — Hardware topology, detection logic, Phase 1 & Phase 2 workflows.
2. [API & Configuration Reference](docs/API_AND_CONFIG_REFERENCE.md) — `config.json` schema, sound profiles, REST API, and ADMS `/iclock/*` endpoints.
3. [Deployment & Troubleshooting Guide](docs/DEPLOYMENT_AND_TROUBLESHOOTING.md) — Front Desk PC and Ubuntu server setup, SenseFace 3A menu config, PyInstaller rebuild steps, and troubleshooting.
