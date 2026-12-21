# UAT / Production-Readiness Report — 2026-12-19 (round 2, live devices)

Test PC: Front Desk test machine, Wi-Fi `192.168.23.149`. SenseFace 3A `192.168.23.121`, CCTV 4 `.15`, Backup CCTV `.159`.
Build: `dist\PMS_Walkin_AutoPass.exe`, final build 12:47 (includes all fixes below).

**Verdict: functionally ready; NOT yet safe for production** until blockers B1-B3 (device / network security) and decision B4 are closed. All app-level security checks pass.

## 1. Live UAT

| # | Test | Result |
|---|------|--------|
| U1 | SenseFace reachable, status, 50 users, clock offset +8 s | PASS |
| U2 | Recent face events in dashboard | PASS |
| U3 | CCTV 4 live view + entrance ROI | PASS — ROI on glass door, overlay readable |
| U4 | Waiting detection with a real person at the door | PASS — "Waiting: 8.9 s" counted live |
| U5 | Door unlock 3 s (real door) | PASS — **5.1 s** response, even while the first 50 s device sync was running |
| U6 | Day Pass create on device | PASS — 17 s worst case (during first sync); ~8-10 s normal |
| U7 | Day Pass delete + verify gone from device | PASS — 9.9 s (was 16 s); ID 9542 and 9001 confirmed absent on device |
| U8 | SIP doorbell (INVITE simulated to :5060) | PASS — 180 Ringing at 0 ms, 480 final at 5.0 s, alert + snapshot recorded |
| U9 | Alert acknowledge | PASS |
| U10 | Camera dropdown from config (3 sources) | PASS |
| U11 | ADMS face enroll push to device | NOT RUN — device ADMS server not set to this PC (`ADMS: Waiting`) |
| U12 | SIP from the real call button | NOT RUN — device SIP target not set to this PC |

## 2. Device measurements (raw pyzk, 192.168.23.121)

Every device command takes ~2 s (ping 8 ms). connect 2.1 s · read_sizes 2.5 s · get_users 7.4 s · **get_attendance 37.7-52 s (10,356 records)**. The device accepts parallel connections; a second connection still answers in 1-3 s during a full attendance download.

## 3. Performance

| Item | Before | After fix |
|---|---|---|
| CPU, idle (4K HEVC entrance stream analysed) | **177 %** of one core | **60 %** |
| RAM | **907 MB** | 659 MB |
| Unlock while device sync runs | waited for sync (~50 s) | 5.1 s |
| Day Pass delete | 16 s | 9.9 s |
| `/api/status` p50 / p95 (live) | — | 7 / 12 ms |
| `/api/status` 20 concurrent | — | 181 req/s, 0 errors |
| MJPEG viewers 1 → 5 | — | no extra CPU, 2.6 Mbit/s each |

Fixes in this round: separate locks (poll / user writes / unlock) — verified the device allows parallel sessions; user list served from cache when the device user counter is unchanged; attendance download throttled to once per 60 s; CCTV loop uses `grab()` and analyses at most 1280 px wide.

## 4. Security (from LAN IP and Tailscale)

PASS: unauthenticated `/`, `/api/*`, stream → 302/401 · no CSRF header → 403 · wrong Bearer → 403 · `/iclock/*` from non-device IP → 403 · foreign Host → 403 · 20 MB body → 413 · path traversal → 404 · anti-framing / nosniff / no-referrer headers present · RTSP passwords masked in `/api/status` · idle sockets closed after 30 s · 32-char admin token (brute force not practical).

## 5. Blockers and actions

| ID | Sev | Finding | Action |
|---|---|---|---|
| B1 | High | SenseFace **Comm Key = 0**: anyone on the Wi-Fi can open port 4370 with a free tool and unlock the door, bypassing this app | Set Comm Key on device + `config.json senseface.comm_key` |
| B2 | High | Guest Wi-Fi = device LAN (`192.168.23.0/24`); cameras use default `admin:admin123` | Separate guest SSID/VLAN; change camera passwords |
| B3 | High | Firewall allows the EXE on **Public** profile; **reachable over Tailscale** (`100.91.114.127:8095` → 200). Old test rules left (`...\Temp\claude\...`, `...\.gemini\...`) | Limit rule to Private + LocalSubnet; delete stale rules |
| B4 | High | Legacy test passes without `expires_at` still active on device: **9130, 9137, 9434, 9848** (+ 9069, 9339, 9404 in Day-Pass range, origin unknown) | Decide: expire / delete |
| M1 | Med | Production `active_source` had been set to **Backup CCTV**: picture upside-down and ROI over the reception desk → false "guest waiting" alert seen at 12:40:12. Switched back to CCTV 4 | Keep CCTV 4; if Backup is used, set `flip_180: true` and a correct ROI |
| M1b | Fixed | Both cameras were upside down (ceiling mount). Rotated 180° (`flip_180: true`), ROI rotated with it so CCTV 4 still covers the area outside the glass door. New dashboard button **🔄 Rotate 180°**. Camera-burned OSD clock now appears upside down: turn off OSD on the camera if unwanted | — |
| M1c | Fixed | Two app copies could run at once on Windows (SO_REUSEADDR) → double polling / alerts. Second copy now exits and opens the running console | — |
| M2 | Med | SenseFace ONVIF RTSP (554) closed — "SenseFace" camera source cannot work | Enable ONVIF or remove the source |
| M3 | Med | 4K main stream still costs 60 % CPU / 659 MB; `/live/ch1` sub-stream not available | Enable a 720p H.264 sub-stream on the camera and point `cctv.sources.cctv4.rtsp_url` at it |
| M4 | Med | Attendance log 10,356 records → each full download ~40-50 s | Archive/clear old logs on the device, or enable ADMS realtime push |
| M5 | Low | Camera OSD clocks wrong (CCTV 4: 2026-12-17, Backup: 2026-12-05) | Set NTP on cameras |
| M6 | Low | Dashboard shows "SenseFace Offline" for the first ~50 s after start (initial sync) | Cosmetic; later show "Syncing…" |
| M7 | Low | Camera switch can take ~30 s when the previous RTSP open hangs | Later: shorter open timeout |

## 6. Still to test
ADMS face enroll (set device ADMS server = `192.168.23.149:8095`), real SIP call button (`sip:reception@192.168.23.149:5060`), unlock with Comm Key set (after B1).
