# System Architecture & Operational Workflow

## 1. Purpose
The **PMS Walk-in Auto Pass System** eliminates missed walk-in guests at the ZenicHub / Laconic Co-working Space entrance by integrating:
- **Entrance CCTV Monitoring (`192.168.23.15`)** — detects visitors waiting outside the glass entrance doors without requiring them to ring a doorbell.
- **ZKTeco SenseFace 3A (`192.168.23.121`)** — provides 1-click remote door unlock, Walk-in Access ID + PIN provisioning (TCP Port `4370`), ADMS Push facial enrollment (`BIOPHOTO`), and SIP v2.0 Call Button alerting (UDP Port `5060`).
- **Front Desk Web Console & Standalone EXE (`Port 8095`)** — provides live MJPEG video (with Hide/Show View toggle), musical alert songs with repeat-until-dismissed, desktop notifications, and Telegram / LINE / Webhook alerts.

---

## 2. Network & Hardware Topology

| Component | IP / Port | Protocol | Role |
| :--- | :--- | :--- | :--- |
| **Front Desk PC / Host** | `192.168.23.x:8095` | HTTP, MJPEG | Runs `PMS_Walkin_AutoPass.exe` (Web UI, ADMS Server, CCTV Watcher) |
| **SIP Doorbell Listener** | `0.0.0.0:5060` | SIP / UDP | Receives `INVITE` / `REGISTER` from SenseFace 3A Call Button |
| **ZKTeco SenseFace 3A** | `192.168.23.121:4370` | TCP (UDP fallback) | Remote Door Unlock, Clock Sync, User/PIN CRUD, Attendance Log Polling |
| **SenseFace 3A ONVIF/RTSP** | `192.168.23.121:8000 / 8554` | ONVIF SOAP / RTSP | Optional outdoor camera feed (`401` requires ONVIF credentials on device) |
| **CCTV 4 (Entrance Glass Door)** | `192.168.23.15:554` | RTSP (`/live/ch0`) | Primary entrance camera looking at double glass doors (`flip_180: false`) |
| **CCTV 1 (Reception Wide)** | `192.168.23.159:554` | RTSP (`/live/ch0`) | Backup wide-angle reception camera (`flip_180: true`) |

> **Subnet Requirement:** `192.168.23.121` and `192.168.23.15` are behind the UDM-SE (`192.168.23.1`). The host running `PMS_Walkin_AutoPass.exe` **must** be on `Zenichub_5Ghz` / `192.168.23.x` (or have inter-VLAN routing to `192.168.23.0/24`).

---

## 3. Module Architecture

| File | Responsibility |
| :--- | :--- |
| `app.py` | HTTP server (`ThreadingHTTPServer` on port `8095`), Web Console UI, `/enroll` mobile page, `/iclock/*` ADMS endpoints, background `senseface_poller`, and `expiry_worker`. |
| `cctv_watcher.py` | Connects to RTSP stream via `cv2.VideoCapture(CAP_FFMPEG)`, applies doorstep ROI & close-up contour filtering, renders MJPEG `/stream.mjpg`, and triggers waiting alerts. |
| `senseface_client.py` | Thread-safe `pyzk` client (TCP primary, UDP fallback) for `refresh_status()`, `unlock_door()`, `sync_time()`, `create_day_pass_pin()` (lowest free `uid`, default group), and `delete_user()`. |
| `adms_manager.py` | Resizes/encodes phone selfies (`prepare_biophoto_b64`, max `600px` JPEG) and manages the ZKTeco ADMS command queue (`DATA UPDATE USERINFO`, `DATA UPDATE BIOPHOTO`, `DATA DELETE USERINFO`). |
| `alerts.py` | Plays Windows `winsound` melodies + PowerShell `System.Speech` voice announcements, repeats unacknowledged alerts, saves JPEG snapshots to `alerts/`, and sends Telegram/LINE/Webhook alerts. |
| `sip_listener.py` | Lightweight UDP `:5060` SIP listener that replies `180 Ringing` to SenseFace 3A `INVITE` packets and fires a `"Doorbell Call from SenseFace 3A"` alert. |

---

## 4. CCTV Waiting Detection Logic (`cctv_watcher.py`)
1. **Doorstep-Only ROI (`[0.42, 0.58, 0.72, 0.95]`):** Crops out the upper public corridor and right-side decorations so passersby in the hallway do not trigger alerts.
2. **Close-Up Person Filter (`MOG2` + `cv2.findContours`):**
   - Uses `BackgroundSubtractorMOG2(history=120, varThreshold=45)` with morphological open/dilate.
   - Only counts contours where `area >= 8%` of ROI (`min_person_area_ratio: 0.08`) **and** `height >= 28%` of ROI (`min_person_height_ratio: 0.28`).
3. **Dwell Timer & Suppression:**
   - Tracks `dwell_seconds` with a `2.5s` grace period before resetting.
   - If `dwell_seconds >= wait_threshold_sec` (`15s`) and `alert_cooldown_sec` (`60s`) has elapsed:
     - Checks `senseface.seconds_since_last_access()`: if the door was unlocked within the last `30s`, suppresses the alert.
     - Otherwise captures a JPEG snapshot and triggers `AlertDispatcher`.

---

## 5. Phase 1 & Phase 2 Operational Workflows

### Phase 1: Waiting-Guest Auto-Alert & Walk-in PIN
1. Guest stands at the glass entrance door (`>= 15s`) without unlocking.
2. `CCTVWatcher` captures a snapshot and triggers `AlertDispatcher`.
3. Front Desk PC plays the selected **Alert Song + Voice**, flashes the **Alert Banner with Snapshot**, fires a **Desktop Notification**, and sends a **Telegram/LINE photo**.
4. Staff clicks **🔓 Unlock Door Now** (`3s / 5s / 10s`) OR generates a **Walk-in Day Pass (`ID + 6-Digit PIN`)**.
5. On SenseFace 3A keypad: Guest enters **`ID` → `OK` → `PIN` → `OK`**.

### Phase 2: Phone Selfie Auto-Face Pass (`/enroll` & PMS Webhook)
1. Guest opens `http://<PC_IP>:8095/enroll` on their phone (or PMS checkout calls `POST /api/pms/webhook`).
2. Guest enters Name, optional Booking ID, Valid Hours (default `12h`), and uploads a front-facing selfie.
3. `prepare_biophoto_b64()` normalizes the JPEG, `senseface_client` creates the backup `ID + PIN` on Port `4370`, and `adms_manager` queues `DATA UPDATE USERINFO` + `DATA UPDATE BIOPHOTO` (`Type=9`, `Format=0`) with `StartDatetime` and `EndDatetime`.
4. SenseFace 3A polls `GET /iclock/getrequest`, downloads the user & photo, and extracts the `ZKFace V4.0` template locally.
5. `expiry_worker()` automatically deletes expired passes from SenseFace 3A via both Port `4370` and ADMS.
