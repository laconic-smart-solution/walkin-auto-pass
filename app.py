"""PMS Walk-in Auto Pass System — Phase 1 & Phase 2 Console, ADMS Push & SIP Doorbell."""
import base64
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import webbrowser
from datetime import datetime, timedelta
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from adms_manager import ADMSManager, prepare_biophoto_b64
from alerts import AlertDispatcher
from cctv_watcher import CCTVWatcher, probe_onvif_ports
from senseface_client import SenseFaceClient
from sip_listener import SIPCallListener

BASE_DIR = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
ALERTS_DIR = os.path.join(BASE_DIR, "alerts")
PASSES_PATH = os.path.join(BASE_DIR, "day_passes.json")

with open(CONFIG_PATH, "r", encoding="utf-8") as f:
    CFG = json.load(f)


def save_cfg():
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(CFG, f, indent=2)


# ---- Security settings -------------------------------------------------------
SEC_CFG = CFG.setdefault("security", {})
if not SEC_CFG.get("admin_token"):
    SEC_CFG["admin_token"] = secrets.token_urlsafe(24)
    save_cfg()
ADMIN_TOKEN = str(SEC_CFG["admin_token"])
TRUST_LOCALHOST = bool(SEC_CFG.get("trust_localhost", True))
MAX_PASS_HOURS = max(1, int(SEC_CFG.get("max_pass_hours", 24)))
ENROLL_LINK_TTL_SEC = max(1, int(SEC_CFG.get("enroll_link_ttl_min", 30))) * 60
ADMS_ALLOWED_IPS = set(SEC_CFG.get("adms_allowed_ips") or [CFG["senseface"]["ip"]])
AUTH_COOKIE = "pms_auth"
SECRET_MASK = "\u2022\u2022\u2022\u2022"
SECRET_KEYS = ("telegram_bot_token", "line_channel_access_token")

ENROLL_INVITES: dict[str, float] = {}
INVITES_LOCK = threading.Lock()


def token_matches(candidate: str) -> bool:
    return bool(candidate) and hmac.compare_digest(candidate.encode("utf-8"), ADMIN_TOKEN.encode("utf-8"))


def create_enroll_invite() -> str:
    tok = secrets.token_urlsafe(16)
    now = time.time()
    with INVITES_LOCK:
        for k in [k for k, exp in ENROLL_INVITES.items() if exp < now]:
            del ENROLL_INVITES[k]
        ENROLL_INVITES[tok] = now + ENROLL_LINK_TTL_SEC
    return tok


def consume_enroll_invite(tok: str) -> bool:
    """Atomically use up a one-time enrollment invite. Returns False if unknown/expired."""
    if not tok:
        return False
    with INVITES_LOCK:
        exp = ENROLL_INVITES.pop(tok, None)
    return exp is not None and exp >= time.time()


def clamp_hours(value) -> int:
    default = min(12, MAX_PASS_HOURS)
    try:
        hours = int(value) if value not in (None, "") else default
    except (TypeError, ValueError):
        hours = default
    return max(1, min(MAX_PASS_HOURS, hours))


def clean_pin(value) -> str | None:
    pin = str(value or "").strip()
    return pin if pin.isdigit() and 4 <= len(pin) <= 8 else None


def mask_secret(value: str) -> str:
    value = str(value or "")
    return (SECRET_MASK + value[-4:]) if value else ""

sf_cfg = CFG["senseface"]
senseface = SenseFaceClient(
    ip=sf_cfg["ip"],
    port=sf_cfg["port"],
    comm_key=sf_cfg.get("comm_key", 0),
    timeout=sf_cfg.get("timeout_sec", 5),
)
DEFAULT_ROI = [0.10, 0.10, 0.90, 0.95]


def migrate_camera_sources() -> bool:
    """Build cctv.sources (all selectable cameras) from the legacy flat keys, once.
    Afterwards every camera's URL / ROI / flip lives in config.json, nothing is hardcoded."""
    cc = CFG["cctv"]
    if isinstance(cc.get("sources"), dict) and cc["sources"]:
        return False
    active = cc.get("active_source", "cctv4")
    door_roi = cc.get("entrance_roi") if active == "cctv4" and cc.get("entrance_roi") else [0.42, 0.58, 0.72, 0.95]
    sources = {
        "cctv4": {
            "name": cc.get("name") if active == "cctv4" and cc.get("name") else "CCTV 4 - Entrance Glass Door",
            "rtsp_url": cc.get("rtsp_url") if active == "cctv4" and cc.get("rtsp_url") else "rtsp://admin:admin123@192.168.23.15:554/live/ch0",
            "flip_180": bool(cc.get("flip_180", False)) if active == "cctv4" else False,
            "entrance_roi": door_roi,
        },
        "senseface": {
            "name": "SenseFace 3A ONVIF",
            "rtsp_url": cc.get("senseface_rtsp_url") or f"rtsp://admin:123456@{CFG['senseface']['ip']}:554/live/ch0",
            "flip_180": False,
            "entrance_roi": list(DEFAULT_ROI),
        },
    }
    if cc.get("backup_rtsp_url"):
        sources["backup"] = {"name": "Backup CCTV", "rtsp_url": cc["backup_rtsp_url"], "flip_180": False,
                             "entrance_roi": list(door_roi)}
    cc["sources"] = sources
    return True


def apply_active_camera():
    """Copy the active source's settings into the flat keys CCTVWatcher reads."""
    cc = CFG["cctv"]
    key = cc.get("active_source", "cctv4")
    if key not in cc["sources"]:
        key = next(iter(cc["sources"]))
        cc["active_source"] = key
    src = cc["sources"][key]
    cc["rtsp_url"] = src.get("rtsp_url", "")
    cc["name"] = src.get("name", key)
    cc["flip_180"] = bool(src.get("flip_180", False))
    cc["entrance_roi"] = list(src.get("entrance_roi") or DEFAULT_ROI)


if migrate_camera_sources():
    save_cfg()
apply_active_camera()

dispatcher = AlertDispatcher(CFG["alerts"], ALERTS_DIR)
watcher = CCTVWatcher(CFG["cctv"], senseface, dispatcher)
adms = ADMSManager(state_path=os.path.join(BASE_DIR, "adms_queue.json"))
sip_cfg = CFG.get("sip", {"enabled": True, "port": 5060})
sip_listener = SIPCallListener(dispatcher, watcher.get_latest_jpeg, port=int(sip_cfg.get("port", 5060)),
                               ring_sec=float(sip_cfg.get("ring_sec", 5)))

PASSES_LOCK = threading.Lock()
CFG_LOCK = threading.Lock()
CLOCK_DRIFT_SYNC_SEC = 120      # auto-sync the device clock when it drifts more than this
CLOCK_SYNC_MIN_INTERVAL = 3600  # ...but at most once per hour


def get_lan_ip() -> str:
    """This PC's LAN address, as seen on the route to the SenseFace device."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect((sf_cfg["ip"], int(sf_cfg.get("port", 4370))))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "<this-PC-IP>"


KEEP_REMOVED_HISTORY = 50  # finished (removed-from-device) passes kept for the dashboard history


def load_passes() -> list[dict]:
    if not os.path.exists(PASSES_PATH):
        return []
    try:
        with open(PASSES_PATH, "r", encoding="utf-8") as f:
            items = json.load(f)
        return items if isinstance(items, list) else []
    except Exception:
        # Keep the unreadable file instead of silently overwriting it with an empty list,
        # otherwise active passes would be forgotten and never removed from the device.
        try:
            os.replace(PASSES_PATH, f"{PASSES_PATH}.corrupt-{datetime.now().strftime('%Y%m%d%H%M%S')}")
        except OSError:
            pass
        return []


def save_passes(items: list[dict]):
    """Persist passes atomically. Passes still active on the device are never dropped;
    only removed-pass history beyond KEEP_REMOVED_HISTORY is pruned."""
    kept, removed_seen = [], 0
    for p in items:
        if p.get("removed"):
            removed_seen += 1
            if removed_seen > KEEP_REMOVED_HISTORY:
                continue
        kept.append(p)
    tmp_path = PASSES_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(kept, f, indent=2)
    os.replace(tmp_path, PASSES_PATH)


# Double-click guards: a second request while one is running is rejected (409), not queued.
UNLOCK_BUSY = threading.Lock()
DAYPASS_BUSY = threading.Lock()
UNLOCK_LOG_PATH = os.path.join(BASE_DIR, "unlock_log.json")
UNLOCK_LOG_LOCK = threading.Lock()
KEEP_UNLOCK_LOG = 500  # newest entries kept in unlock_log.json


def load_unlock_log() -> list[dict]:
    try:
        with open(UNLOCK_LOG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def append_unlock_log(entry: dict):
    """Audit trail of every door unlock the system sends (newest first), written atomically."""
    with UNLOCK_LOG_LOCK:
        items = ([entry] + load_unlock_log())[:KEEP_UNLOCK_LOG]
        tmp_path = UNLOCK_LOG_PATH + ".tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(items, f, indent=2)
            os.replace(tmp_path, UNLOCK_LOG_PATH)
        except OSError as exc:
            print(f"[unlock-log] write failed: {exc}")


def recent_unlocks(limit: int = 10) -> list[dict]:
    with UNLOCK_LOG_LOCK:
        return load_unlock_log()[:limit]


def new_offline_user_id() -> str:
    """Keypad ID for a pass created while pyzk could not reach the device (user is created via ADMS).
    Uses the 90000-99999 range so it cannot clash with pyzk-created Day Pass IDs (9000-19999)."""
    with PASSES_LOCK:
        used = {str(p.get("user_id") or "") for p in load_passes()}
    while True:
        candidate = str(90000 + secrets.randbelow(10000))
        if candidate not in used:
            return candidate


def pass_key(p: dict) -> tuple[str, str]:
    return (str(p.get("user_id") or p.get("uid") or ""), str(p.get("created_at") or ""))


def remove_pass_from_device(p: dict) -> tuple[bool, str]:
    """Try to remove one pass's user from SenseFace 3A.

    Returns (done, message). done=False means the device could not be reached and the
    caller must retry later. Mutates p["adms_delete_queued"] when an ADMS delete is queued.
    """
    user_id = str(p.get("user_id") or p.get("uid") or "")
    if not user_id:
        return True, "No device user for this pass"
    status, msg = senseface.delete_user_by_user_id(user_id, expected_name=str(p.get("name") or ""))
    if status == "mismatch":
        return True, msg  # ID now belongs to someone else: never delete it, stop retrying
    if not p.get("adms_delete_queued"):
        # Also delete via ADMS, so a USERINFO still waiting in the ADMS queue cannot re-create the user.
        adms.queue_delete_user(user_id)
        p["adms_delete_queued"] = True
    return status in ("deleted", "absent"), msg


def apply_removal_result(items: list[dict], key: tuple[str, str], done: bool, msg: str, adms_queued: bool):
    for p in items:
        if pass_key(p) == key and not p.get("removed"):
            p["expired"] = True
            p["adms_delete_queued"] = bool(p.get("adms_delete_queued") or adms_queued)
            p["delete_attempts"] = int(p.get("delete_attempts") or 0) + 1
            if done:
                p["removed"] = True
                p["removed_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                p["last_delete_error"] = ""
            else:
                p["last_delete_error"] = msg
            p["last_delete_message"] = msg


def process_expired_passes():
    """Remove every expired pass that is still on the device. Failed removals stay pending
    and are retried on the next run."""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with PASSES_LOCK:
        todo = [dict(p) for p in load_passes()
                if not p.get("removed") and p.get("expires_at") and p["expires_at"] <= now_str]
    if not todo:
        return
    results = []
    for p in todo:  # device calls happen outside the lock: they can take seconds each
        done, msg = remove_pass_from_device(p)
        results.append((pass_key(p), done, msg, bool(p.get("adms_delete_queued"))))
    with PASSES_LOCK:
        items = load_passes()
        for key, done, msg, adms_queued in results:
            apply_removal_result(items, key, done, msg, adms_queued)
        save_passes(items)


def parse_push_access_log(body: str) -> list[tuple[str, str, str]]:
    """Parse ADMS realtime access logs into (user_id, 'YYYY-MM-DD HH:MM:SS', method).

    Supports ATTLOG lines ('PIN<TAB>time<TAB>status<TAB>verify...') and AC-push rtlog lines
    ('time=...<TAB>pin=...<TAB>verifytype=...'). Lines without a real user (pin 0/empty) are skipped.
    """
    events = []
    for line in body.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("\t")
        if "=" in parts[0]:
            kv = {}
            for part in parts:
                if "=" in part:
                    k, v = part.split("=", 1)
                    kv[k.strip().lower()] = v.strip()
            user_id, ts, verify = kv.get("pin", ""), kv.get("time", ""), kv.get("verifytype", "")
        else:
            user_id = parts[0].strip()
            ts = parts[1].strip() if len(parts) > 1 else ""
            verify = parts[3].strip() if len(parts) > 3 else ""
        if not user_id or user_id == "0":
            continue
        try:
            datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        try:
            method = SenseFaceClient.STATUS_MAP.get(int(verify), f"Type({verify})")
        except ValueError:
            method = "Push"
        events.append((user_id, ts, method))
    return events


def senseface_poller():
    """Poll the device every 10 s; auto-sync its clock when it drifts (at most hourly)."""
    last_sync = 0.0
    while True:
        try:
            st = senseface.refresh_status()
            offset = st.get("clock_offset_sec")
            if (st.get("online") and offset is not None and abs(offset) > CLOCK_DRIFT_SYNC_SEC
                    and time.time() - last_sync >= CLOCK_SYNC_MIN_INTERVAL):
                last_sync = time.time()
                ok, msg = senseface.sync_time()
                print(f"[clock] device drift {offset:+.0f}s -> {msg}")
        except Exception as exc:
            print(f"[senseface_poller] error: {exc}")
        time.sleep(10)


def expiry_worker():
    """Every minute: remove expired Day Passes from the device, retrying failures."""
    while True:
        time.sleep(60)
        try:
            process_expired_passes()
        except Exception as exc:  # never let one bad run kill the worker thread
            print(f"[expiry_worker] error: {exc}")


ENROLL_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ZenicHub — Day Pass Face Self-Enrollment</title>
<style>
  * { box-sizing:border-box; font-family:'Segoe UI',system-ui,sans-serif; }
  body { margin:0; min-height:100vh; background:#0f172a; color:#f8fafc; display:flex; align-items:center; justify-content:center; padding:18px; }
  .card { width:100%; max-width:430px; background:#1e293b; border:1px solid #334155; border-radius:16px; padding:22px; box-shadow:0 20px 45px rgba(0,0,0,.45); }
  h1 { margin:0 0 6px 0; font-size:1.3rem; color:#38bdf8; }
  p { margin:0 0 16px 0; font-size:.88rem; color:#94a3b8; line-height:1.45; }
  label { display:block; font-size:.82rem; color:#cbd5e1; margin-bottom:5px; font-weight:600; }
  input[type=text], input[type=number] { width:100%; padding:11px 12px; border-radius:10px; border:1px solid #334155; background:#0f172a; color:#f8fafc; font-size:.95rem; margin-bottom:13px; }
  .selfie-box { border:2px dashed #38bdf8; border-radius:12px; padding:18px; text-align:center; background:#0b1120; margin-bottom:14px; cursor:pointer; }
  .selfie-box img { max-width:160px; max-height:160px; border-radius:10px; margin-top:10px; display:none; margin-left:auto; margin-right:auto; }
  button { width:100%; padding:13px; border:none; border-radius:10px; font-size:1rem; font-weight:700; cursor:pointer; background:linear-gradient(135deg,#22c55e,#16a34a); color:#052e16; }
  .result { margin-top:16px; padding:14px; border-radius:10px; background:#0f172a; border:1px solid #22c55e; display:none; }
  .pin { font-size:1.4rem; font-weight:800; color:#4ade80; letter-spacing:2px; font-family:monospace; }
</style>
</head>
<body>
<div class="card">
  <h1>🪪 ZenicHub Day Pass Face Setup</h1>
  <p>Take a bright, front-facing selfie (no mask/sunglasses). Your Face Pass &amp; Backup PIN will be sent to the entrance terminal.</p>
  <label>Full Name *</label>
  <input id="gname" type="text" placeholder="e.g. Somchai / Alex">
  <label>Booking / Pass Reference (optional)</label>
  <input id="gbook" type="text" placeholder="e.g. PMS-DAY-102">
  <label>Valid Hours</label>
  <input id="ghours" type="number" value="12" min="1" max="24">

  <div class="selfie-box" onclick="document.getElementById('gfile').click()">
    <div>📸 Tap to Take Selfie or Upload Photo</div>
    <input id="gfile" type="file" accept="image/*" capture="user" style="display:none" onchange="previewImg(event)">
    <img id="gprev" alt="Selfie preview">
  </div>

  <button id="sub-btn" onclick="submitEnroll()">Submit &amp; Create Auto Pass</button>

  <div id="res" class="result"></div>
</div>
<script>
function esc(v) {
  return String(v ?? '').replace(/[&<>"'`]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;','`':'&#96;'}[c]));
}
let imgB64 = '';
const inviteTok = new URLSearchParams(location.search).get('t') || '';
if (!inviteTok) {
  document.addEventListener('DOMContentLoaded', () => {
    const box = document.getElementById('res');
    box.style.display = 'block';
    box.style.borderColor = '#ef4444';
    box.innerHTML = '<div style="color:#fca5a5;">❌ This page needs a one-time link from Reception. Please ask the front desk for a new enrollment link.</div>';
    document.getElementById('sub-btn').disabled = true;
  });
}
function previewImg(ev) {
  const f = ev.target.files[0];
  if (!f) return;
  const r = new FileReader();
  r.onload = () => {
    imgB64 = r.result.split(',')[1] || '';
    const p = document.getElementById('gprev');
    p.src = r.result;
    p.style.display = 'block';
  };
  r.readAsDataURL(f);
}
async function submitEnroll() {
  const name = document.getElementById('gname').value.trim();
  if (!name) { alert('Please enter your name'); return; }
  if (!imgB64) { alert('Please take or upload a selfie photo'); return; }
  const btn = document.getElementById('sub-btn');
  btn.disabled = true; btn.textContent = 'Enrolling...';
  try {
    const r = await fetch('/api/enroll', {
      method:'POST',
      headers:{'Content-Type':'application/json', 'X-PMS-Client':'1'},
      body: JSON.stringify({
        invite: inviteTok,
        guest_name: name,
        booking_id: document.getElementById('gbook').value.trim(),
        valid_hours: parseInt(document.getElementById('ghours').value || '12', 10),
        selfie_base64: imgB64
      })
    });
    const d = await r.json();
    const box = document.getElementById('res');
    box.style.display = 'block';
    if (d.ok) {
      box.innerHTML = `<div style="color:#4ade80;font-weight:700;margin-bottom:6px;">✅ Day Pass Ready!</div>
        <div>Scan your <b>Face</b> at the entrance terminal, or use Backup PIN:</div>
        <div style="margin:8px 0;">ID: <span class="pin">${esc(d.pass.user_id)}</span> &nbsp;|&nbsp; PIN: <span class="pin">${esc(d.pass.pin)}</span></div>
        <div style="font-size:.78rem;color:#94a3b8;">Keypad: Enter ID → OK → Enter PIN → OK<br>Expires: ${esc(d.pass.expires_at)}</div>`;
    } else {
      box.style.borderColor = '#ef4444';
      box.innerHTML = `<div style="color:#fca5a5;">❌ ${esc(d.error || 'Failed')}</div>`;
    }
  } finally {
    btn.disabled = false; btn.textContent = 'Submit & Create Auto Pass';
  }
}
</script>
</body>
</html>
"""


LOGIN_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ZenicHub — Console Login</title>
<style>
  * { box-sizing:border-box; font-family:'Segoe UI',system-ui,sans-serif; }
  body { margin:0; min-height:100vh; background:#0f172a; color:#f8fafc; display:flex; align-items:center; justify-content:center; padding:18px; }
  .card { width:100%; max-width:380px; background:#1e293b; border:1px solid #334155; border-radius:16px; padding:22px; }
  h1 { margin:0 0 6px 0; font-size:1.2rem; color:#38bdf8; }
  p { margin:0 0 14px 0; font-size:.85rem; color:#94a3b8; line-height:1.45; }
  input { width:100%; padding:11px 12px; border-radius:10px; border:1px solid #334155; background:#0f172a; color:#f8fafc; font-size:.95rem; margin-bottom:12px; }
  button { width:100%; padding:12px; border:none; border-radius:10px; font-size:1rem; font-weight:700; cursor:pointer; background:linear-gradient(135deg,#38bdf8,#0284c7); color:#082f49; }
  .err { color:#fca5a5; font-size:.85rem; margin-top:10px; min-height:1em; }
</style>
</head>
<body>
<form class="card" onsubmit="doLogin(event)">
  <h1>🔐 Staff Console Login</h1>
  <p>Enter the Admin Token (shown in the server console window, or in ⚙️ Settings on the Front Desk PC).</p>
  <input id="tok" type="password" placeholder="Admin Token" autocomplete="current-password" autofocus>
  <button type="submit">Login</button>
  <div id="err" class="err"></div>
</form>
<script>
async function doLogin(ev) {
  ev.preventDefault();
  const r = await fetch('/api/login', {
    method:'POST',
    headers:{'Content-Type':'application/json', 'X-PMS-Client':'1'},
    body: JSON.stringify({token: document.getElementById('tok').value.trim()})
  });
  if (r.ok) { location.href = '/'; }
  else { document.getElementById('err').textContent = 'Invalid token.'; }
}
</script>
</body>
</html>
"""


DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ZenicHub — PMS Walk-in Auto Pass Console</title>
<style>
  :root {
    --bg:#0b1120; --bg2:#111827; --card:rgba(30,41,59,0.78); --border:rgba(148,163,184,0.18);
    --text:#f8fafc; --muted:#94a3b8; --accent:#38bdf8; --gold:#f59e0b; --green:#22c55e; --red:#ef4444;
  }
  * { box-sizing:border-box; font-family:'Segoe UI',system-ui,-apple-system,sans-serif; }
  body {
    margin:0; min-height:100vh; color:var(--text); padding:18px 22px;
    background:radial-gradient(circle at 12% 8%, rgba(56,189,248,0.12), transparent 35%),
               radial-gradient(circle at 88% 12%, rgba(245,158,11,0.10), transparent 35%),
               var(--bg);
  }
  header {
    display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px;
    margin-bottom:16px; padding:14px 18px; border-radius:14px;
    background:var(--card); backdrop-filter:blur(12px); border:1px solid var(--border);
  }
  .brand { display:flex; align-items:center; gap:12px; }
  .brand-logo {
    width:38px; height:38px; border-radius:10px; display:flex; align-items:center; justify-content:center;
    background:linear-gradient(135deg,#2667AC,#f59e0b); font-size:1.25rem; box-shadow:0 4px 14px rgba(38,103,172,0.35);
  }
  h1 { margin:0; font-size:1.2rem; font-weight:700; letter-spacing:.2px; }
  .sub { font-size:.78rem; color:var(--muted); margin-top:2px; }
  .pill {
    padding:5px 11px; border-radius:999px; font-size:.77rem; font-weight:600;
    background:rgba(15,23,42,0.75); border:1px solid var(--border); display:inline-flex; align-items:center; gap:6px;
  }
  .dot { width:8px; height:8px; border-radius:50%; background:var(--muted); }
  .ok { color:#4ade80; border-color:rgba(34,197,94,.4); }
  .ok .dot { background:#22c55e; box-shadow:0 0 8px #22c55e; }
  .err { color:#fca5a5; border-color:rgba(239,68,68,.45); }
  .err .dot { background:#ef4444; box-shadow:0 0 8px #ef4444; }
  .btn:disabled, .btn.busy { opacity:.55; cursor:not-allowed; filter:grayscale(.3); }
  .warn { color:#fcd34d; border-color:rgba(245,158,11,.45); }
  .warn .dot { background:#f59e0b; box-shadow:0 0 8px #f59e0b; animation:blink 1s infinite; }
  @keyframes blink { 50% { opacity:.25; } }
  .grid { display:grid; grid-template-columns:1.35fr 1fr; gap:16px; }
  @media(max-width:980px){ .grid { grid-template-columns:1fr; } }
  .card {
    background:var(--card); backdrop-filter:blur(10px); border:1px solid var(--border);
    border-radius:14px; padding:16px; margin-bottom:16px; box-shadow:0 8px 24px rgba(2,6,23,0.35);
  }
  .card h2 {
    margin:0 0 12px 0; font-size:.98rem; font-weight:700; color:#e2e8f0;
    display:flex; justify-content:space-between; align-items:center; gap:8px;
  }
  .cam-wrap {
    background:#020617; border-radius:10px; overflow:hidden; min-height:290px;
    display:flex; align-items:center; justify-content:center; border:1px solid var(--border);
  }
  .cam-wrap img { width:100%; display:block; }
  .btn {
    border:none; border-radius:9px; padding:9px 14px; font-weight:600; cursor:pointer;
    font-size:.86rem; transition:all .15s ease; display:inline-flex; align-items:center; justify-content:center; gap:6px;
  }
  .btn:hover { transform:translateY(-1px); filter:brightness(1.08); }
  .btn:active { transform:translateY(0); }
  .btn-unlock {
    background:linear-gradient(135deg,#22c55e,#16a34a); color:#052e16;
    font-size:1.05rem; padding:14px 20px; width:100%; box-shadow:0 6px 20px rgba(34,197,94,0.28);
  }
  .btn-primary { background:linear-gradient(135deg,#38bdf8,#0284c7); color:#082f49; }
  .btn-warn { background:linear-gradient(135deg,#fbbf24,#d97706); color:#451a03; }
  .btn-danger { background:rgba(239,68,68,0.18); color:#fca5a5; border:1px solid rgba(239,68,68,0.4); }
  .btn-ghost { background:rgba(51,65,85,0.7); color:var(--text); border:1px solid var(--border); }
  .btn-xs { padding:4px 8px; font-size:.75rem; border-radius:6px; }
  .pager { display:flex; justify-content:flex-end; align-items:center; gap:8px; margin-top:8px; font-size:.75rem; color:var(--muted); }
  .pager:empty { display:none; }
  input.search { padding:5px 10px; font-size:.78rem; width:170px; min-width:0; }
  input.invalid { border-color:#ef4444 !important; box-shadow:0 0 0 2px rgba(239,68,68,.35); }
  .row { display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
  input, select {
    background:#0f172a; border:1px solid var(--border); color:var(--text);
    padding:9px 12px; border-radius:8px; font-size:.88rem; outline:none;
  }
  input:focus, select:focus { border-color:var(--accent); }
  input.grow { flex:1; min-width:140px; }
  table { width:100%; border-collapse:collapse; font-size:.82rem; }
  th, td { text-align:left; padding:8px 6px; border-bottom:1px solid var(--border); }
  th { color:var(--muted); font-weight:600; font-size:.76rem; text-transform:uppercase; letter-spacing:.4px; }
  .alert-banner {
    display:none; background:linear-gradient(135deg,#7f1d1d,#dc2626); color:#fff;
    padding:14px 18px; border-radius:12px; margin-bottom:16px; border:1px solid rgba(254,202,202,0.4);
    justify-content:space-between; align-items:center; gap:14px; flex-wrap:wrap;
    box-shadow:0 10px 30px rgba(220,38,38,0.35); animation:pulse 1.5s infinite;
  }
  @keyframes pulse { 0%,100%{transform:scale(1)} 50%{transform:scale(1.005)} }
  .alert-thumb { width:84px; height:52px; object-fit:cover; border-radius:8px; border:2px solid rgba(255,255,255,0.5); }
  .small { font-size:.79rem; color:var(--muted); }
  .pin-box { font-size:1.15rem; font-weight:800; letter-spacing:2px; color:#4ade80; font-family:monospace; }
  .modal-bg {
    display:none; position:fixed; inset:0; background:rgba(2,6,23,0.75); backdrop-filter:blur(4px);
    z-index:99; align-items:center; justify-content:center; padding:16px;
  }
  .modal {
    background:#1e293b; border:1px solid var(--border); border-radius:14px; padding:20px;
    width:100%; max-width:540px; max-height:90vh; overflow:auto; box-shadow:0 20px 50px rgba(0,0,0,0.6);
  }
  .field { margin-bottom:11px; }
  .field label { display:block; font-size:.78rem; color:var(--muted); margin-bottom:4px; }
  .field input, .field select { width:100%; }
  .toast {
    position:fixed; bottom:18px; right:18px; background:#0f172a; border:1px solid var(--accent);
    color:#f8fafc; padding:10px 16px; border-radius:10px; font-size:.85rem; display:none; z-index:120;
    box-shadow:0 10px 25px rgba(0,0,0,0.45);
  }
  .code-chip { background:#0b1120; border:1px solid var(--border); padding:3px 7px; border-radius:6px; font-family:monospace; color:#38bdf8; font-size:.78rem; }
</style>
</head>
<body>
<header>
  <div class="brand">
    <div class="brand-logo">🚪</div>
    <div>
      <h1>ZenicHub — PMS Walk-in Auto Pass</h1>
      <div class="sub">Phase 1 &amp; Phase 2: CCTV AI Guard, ADMS Phone Face Pass &amp; SIP Doorbell</div>
    </div>
  </div>
  <div class="row">
    <span id="sf-pill" class="pill"><span class="dot"></span>SenseFace 3A: Checking...</span>
    <span id="cam-pill" class="pill"><span class="dot"></span>Entrance CCTV: Checking...</span>
    <span id="adms-pill" class="pill"><span class="dot"></span>ADMS: Waiting</span>
    <span id="sip-pill" class="pill"><span class="dot"></span>SIP :5060</span>
    <select id="sound-profile" onchange="changeSoundProfile()" title="Alert Song">
      <option value="hotel_bell">🎵 Hotel Chime</option>
      <option value="doorbell_chime">🔔 Classic Ding-Dong</option>
      <option value="urgent_melody">🚨 Urgent Melody</option>
      <option value="mute">🔇 Mute</option>
    </select>
    <button class="btn btn-primary" onclick="createEnrollLink()" title="Create a one-time enrollment link for a guest">📱 Phone Selfie Link</button>
    <button class="btn btn-warn" onclick="testAlert()">🔔 Test Alert</button>
    <button class="btn btn-ghost" onclick="openSettings()">⚙️ Settings</button>
    <button class="btn btn-danger" onclick="shutdownServer()" title="Stop Server">⏻ Stop</button>
  </div>
</header>

<div id="alert-banner" class="alert-banner">
  <div class="row" style="gap:12px;">
    <img id="alert-thumb" class="alert-thumb" src="" alt="" style="display:none;">
    <div>
      <div style="font-size:1.05rem;font-weight:700;" id="alert-title">🔔 Guest Waiting!</div>
      <div style="font-size:.88rem;opacity:.92;" id="alert-msg"></div>
    </div>
  </div>
  <div class="row">
    <button class="btn btn-unlock" style="width:auto;padding:10px 18px;font-size:.95rem;" onclick="unlockDoor(true)">🔓 Unlock Door Now</button>
    <button class="btn btn-ghost" onclick="ackAlerts()">✓ Dismiss</button>
  </div>
</div>

<div class="grid">
  <div>
    <div class="card">
      <h2>
        <span>📹 Entrance Monitor</span>
        <span class="row" style="gap:6px;">
          <select id="cam-source" onchange="switchCamera()" style="padding:4px 8px;font-size:.76rem;"></select>
          <button class="btn btn-ghost btn-xs" onclick="flipCamera()" title="Rotate this camera 180° (entrance zone rotates with it)">🔄 Rotate 180°</button>
          <button id="toggle-cam-btn" class="btn btn-ghost btn-xs" onclick="toggleCamView()">🙈 Hide View</button>
          <span id="dwell-badge" class="pill"><span class="dot"></span>Clear</span>
        </span>
      </h2>
      <div id="cam-wrap" class="cam-wrap">
        <img id="cam-img" src="/stream.mjpg" alt="Entrance CCTV waiting for stream...">
      </div>
      <div id="cam-hidden-box" class="small" style="display:none;padding:34px;text-align:center;background:#020617;border-radius:10px;border:1px dashed var(--border);">
        🙈 CCTV preview hidden — Background waiting detection &amp; alert songs remain <strong>ACTIVE</strong>.
      </div>
      <div id="cam-err" class="small" style="margin-top:8px;"></div>
    </div>

    <div class="card">
      <h2>🚨 Alert History</h2>
      <table>
        <thead><tr><th>Time</th><th>Source</th><th>Message</th><th>Snapshot</th></tr></thead>
        <tbody id="alert-tbody"></tbody>
      </table>
    </div>
  </div>

  <div>
    <div class="card">
      <h2>
        <span>🔓 Quick Door Control</span>
        <span class="row" style="gap:6px;">
          <button class="btn btn-ghost btn-xs" onclick="syncClock()" title="Sync SenseFace 3A clock to PC time">🕒 Sync Clock</button>
          <select id="unlock-sec" style="padding:4px 8px;font-size:.78rem;">
            <option value="3">3 sec</option>
            <option value="5">5 sec</option>
            <option value="10">10 sec</option>
          </select>
        </span>
      </h2>
      <button class="btn btn-unlock" onclick="unlockDoor(false)">🔓 UNLOCK ENTRANCE DOOR</button>
      <div id="unlock-msg" class="small" style="margin-top:8px;"></div>
      <div id="sf-meta" class="small" style="margin-top:4px;"></div>
    </div>

    <div class="card">
      <h2>🎫 Walk-in Day Pass Auto-PIN &amp; Face
        <select id="pass-filter" style="padding:4px 8px;font-size:.78rem;" onchange="pages.passes=0; rerender('passes')" title="Which passes to list">
          <option value="active" selected>Active</option>
          <option value="removed">Archived</option>
          <option value="all">All</option>
        </select>
      </h2>
      <div class="row" style="margin-bottom:8px;">
        <input id="guest-name" class="grow" placeholder="Guest Name * (required, e.g. John Smith)" required maxlength="40" aria-required="true"
               oninput="this.classList.remove('invalid'); document.getElementById('name-err').textContent='';"
               onkeydown="if (event.key === 'Enter') createPass();">
        <button id="push-btn" class="btn btn-primary" onclick="createPass()">Generate &amp; Push</button>
      </div>
      <div id="name-err" class="small" style="color:#f87171;"></div>
      <div id="pin-result" class="small"></div>
      <div class="row" style="margin-top:4px;justify-content:space-between;gap:8px;">
        <div class="small">On SenseFace 3A keypad: Enter <b>ID</b> → OK → Enter <b>PIN</b> → OK</div>
        <input id="pass-search" class="search" type="search" placeholder="🔍 Search name / ID" oninput="pages.passes=0; renderPasses()">
      </div>
      <table style="margin-top:10px;">
        <thead><tr><th>Guest</th><th>ID</th><th>PIN</th><th>Type</th><th>Actions</th></tr></thead>
        <tbody id="pass-tbody"></tbody>
      </table>
      <div id="pass-tbody-pager" class="pager"></div>
    </div>

    <div class="card">
      <h2>🪪 Recent Face / Door Events
        <span class="row" style="gap:6px;">
          <input id="event-search" class="search" type="search" placeholder="🔍 Search name" oninput="pages.events=0; renderEvents()">
          <select id="event-method" style="padding:4px 8px;font-size:.78rem;" onchange="pages.events=0; renderEvents()" title="Filter by method">
            <option value="">All methods</option>
          </select>
        </span>
      </h2>
      <table>
        <thead><tr><th>Time</th><th>Name</th><th>Method</th></tr></thead>
        <tbody id="events-tbody"></tbody>
      </table>
      <div id="events-tbody-pager" class="pager"></div>
    </div>

    <div class="card">
      <h2>🔓 Recent System Unlocks</h2>
      <div class="small">Door unlocks sent by this app (Unlock button). Face / PIN opens are in the list above.</div>
      <table>
        <thead><tr><th>Time</th><th>From</th><th>Sec</th><th>Result</th></tr></thead>
        <tbody id="unlocks-tbody"></tbody>
      </table>
      <div id="unlocks-tbody-pager" class="pager"></div>
    </div>
  </div>
</div>

<!-- Settings & Phase 2 Setup Modal -->
<div id="settings-modal" class="modal-bg">
  <div class="modal">
    <h2 style="margin:0 0 12px 0;font-size:1.05rem;">⚙️ System, Alert &amp; Phase 2 Setup</h2>
    <div style="background:#0f172a;padding:10px 12px;border-radius:10px;border:1px solid var(--border);margin-bottom:12px;font-size:.8rem;line-height:1.5;">
      <b>SenseFace 3A Phase 2 Settings (on Device Menu):</b><br>
      • <b>ADMS Cloud Server:</b> IP <span id="lan-ip-chip" class="code-chip">...</span> Port <span class="code-chip">8095</span><br>
      • <b>SIP Call Target:</b> <span id="sip-uri-chip" class="code-chip">sip:reception@...:5060</span><br>
      • <b>Phone Selfie Enroll:</b> use the 📱 Phone Selfie Link button (one-time link)<br>
      • <b>Admin Token (login from other devices):</b> <span id="admin-token-chip" class="code-chip">...</span>
    </div>
    <div class="row" style="gap:10px;">
      <div class="field" style="flex:1;">
        <label>Waiting Threshold (sec)</label>
        <input id="cfg-wait" type="number" min="5" max="120">
      </div>
      <div class="field" style="flex:1;">
        <label>Repeat Alert Interval (sec)</label>
        <input id="cfg-rep-int" type="number" min="8" max="120">
      </div>
    </div>
    <div class="field">
      <label>SenseFace 3A ONVIF RTSP URL</label>
      <div class="row">
        <input id="cfg-sf-rtsp" class="grow" placeholder="rtsp://user:password@device-ip:554/live/ch0">
        <button class="btn btn-primary btn-xs" onclick="probeOnvif()" style="padding:9px 12px;">🔍 Probe ONVIF</button>
      </div>
      <div id="probe-res" class="small" style="margin-top:4px;"></div>
    </div>
    <div class="field">
      <label>Voice Announcement Message</label>
      <input id="cfg-voice">
    </div>
    <div class="field">
      <label>Telegram Bot Token (optional mobile alerts)</label>
      <input id="cfg-tg-token" placeholder="123456:ABC-DEF...">
    </div>
    <div class="field">
      <label>Telegram Chat ID</label>
      <input id="cfg-tg-chat" placeholder="-1001234567890">
    </div>
    <div class="field">
      <label>LINE Channel Access Token (optional)</label>
      <input id="cfg-line-token">
    </div>
    <div class="field">
      <label>LINE To User / Group ID</label>
      <input id="cfg-line-to">
    </div>
    <div class="row" style="justify-content:flex-end;margin-top:14px;">
      <button class="btn btn-ghost" onclick="closeSettings()">Cancel</button>
      <button class="btn btn-primary" onclick="saveSettings()">Save Settings</button>
    </div>
  </div>
</div>

<div id="toast" class="toast"></div>

<script>
// Escape every server/guest-supplied value before it goes into innerHTML (XSS protection).
function esc(v) {
  return String(v ?? '').replace(/[&<>"'`]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;','`':'&#96;'}[c]));
}

// All API calls carry the CSRF header; a 401 sends the user to the login page.
const _rawFetch = window.fetch.bind(window);
window.fetch = (url, opts = {}) => {
  opts.headers = Object.assign({'X-PMS-Client': '1'}, opts.headers || {});
  return _rawFetch(url, opts).then(r => {
    if (r.status === 401) { location.href = '/login'; }
    return r;
  });
};

async function createEnrollLink() {
  const r = await fetch('/api/enroll-link', {method:'POST'});
  const d = await r.json();
  if (!d.ok) { showToast('Could not create link'); return; }
  try { await navigator.clipboard.writeText(d.url); } catch (e) {}
  window.prompt(`One-time guest enrollment link (valid ${d.expires_in_min} min, single use). Copied to clipboard:`, d.url);
}

let lastAlertId = null;
let camHidden = localStorage.getItem('camHidden') === '1';

if ('Notification' in window && Notification.permission === 'default') {
  Notification.requestPermission();
}

function showToast(msg) {
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.style.display = 'block';
  setTimeout(() => { t.style.display = 'none'; }, 2800);
}

function applyCamView() {
  const wrap = document.getElementById('cam-wrap');
  const img = document.getElementById('cam-img');
  const box = document.getElementById('cam-hidden-box');
  const btn = document.getElementById('toggle-cam-btn');
  if (camHidden) {
    img.src = '';
    wrap.style.display = 'none';
    box.style.display = 'block';
    btn.textContent = '👁️ Show View';
  } else {
    wrap.style.display = 'flex';
    box.style.display = 'none';
    if (!img.src || !img.src.includes('/stream.mjpg')) {
      img.src = '/stream.mjpg?t=' + Date.now();
    }
    btn.textContent = '🙈 Hide View';
  }
}

function toggleCamView() {
  camHidden = !camHidden;
  localStorage.setItem('camHidden', camHidden ? '1' : '0');
  applyCamView();
}

const SONG_MAP = {
  hotel_bell: [
    [523.25, 0.00, 0.22], [659.25, 0.14, 0.22], [783.99, 0.28, 0.22],
    [1046.5, 0.42, 0.36], [783.99, 0.64, 0.18], [1046.5, 0.80, 0.50]
  ],
  doorbell_chime: [
    [659.25, 0.00, 0.32], [523.25, 0.28, 0.55],
    [659.25, 0.90, 0.32], [523.25, 1.18, 0.60]
  ],
  urgent_melody: [
    [783.99, 0.00, 0.16], [880.00, 0.13, 0.16], [987.77, 0.26, 0.16],
    [1174.66, 0.39, 0.30], [987.77, 0.62, 0.16], [1174.66, 0.78, 0.40]
  ]
};

function playAlertSong(profile) {
  const p = profile || document.getElementById('sound-profile').value;
  if (p === 'mute') return;
  const notes = SONG_MAP[p] || SONG_MAP.hotel_bell;
  try {
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    notes.forEach(([freq, offset, dur]) => {
      const osc = ctx.createOscillator();
      const harm = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = 'sine';
      harm.type = 'triangle';
      osc.frequency.value = freq;
      harm.frequency.value = freq * 2;
      const t0 = ctx.currentTime + offset;
      gain.gain.setValueAtTime(0.001, t0);
      gain.gain.exponentialRampToValueAtTime(0.20, t0 + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.001, t0 + dur);
      osc.connect(gain); harm.connect(gain); gain.connect(ctx.destination);
      osc.start(t0); harm.start(t0);
      osc.stop(t0 + dur + 0.03); harm.stop(t0 + dur + 0.03);
    });
  } catch (e) {}
}

async function changeSoundProfile() {
  const profile = document.getElementById('sound-profile').value;
  await fetch('/api/settings', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({sound_profile: profile})
  });
  playAlertSong(profile);
  showToast('Alert sound set to: ' + profile);
}

async function refresh() {
  try {
    const r = await fetch('/api/status');
    const d = await r.json();

    const sf = d.senseface;
    const sfPill = document.getElementById('sf-pill');
    const sfMeta = document.getElementById('sf-meta');
    const lastCheck = sf.checked_at ? String(sf.checked_at).slice(11) : '';
    if (!sf.checked_at) {
      // First device check still running (connect + user list can take 10 s or more).
      sfPill.innerHTML = '<span class="dot"></span>SenseFace 3A: Connecting...';
      sfPill.className = 'pill warn';
      sfMeta.textContent = `⏳ Loading... connecting to SenseFace 3A${sf.ip ? ' at ' + sf.ip : ''}`;
      sfMeta.style.color = '#fbbf24';
    } else if (sf.online) {
      sfPill.innerHTML = `<span class="dot"></span>SenseFace 3A: Online (${esc(sf.users_count)} users)`;
      sfPill.className = 'pill ok';
      sfMeta.textContent = `IP: ${sf.ip || ''} | Device Time: ${sf.device_time}` + (sf.clock_offset_sec != null && Math.abs(sf.clock_offset_sec) > 5 ? ` (clock off by ${Math.round(sf.clock_offset_sec)}s)` : '');
      sfMeta.style.color = '';
    } else {
      sfPill.innerHTML = '<span class="dot"></span>SenseFace 3A: Offline';
      sfPill.className = 'pill err';
      sfMeta.textContent = `❌ Cannot reach SenseFace 3A${sf.ip ? ' (' + sf.ip + ')' : ''}: ${sf.error || 'unknown error'}` + (lastCheck ? ` — last try ${lastCheck}, retrying` : '');
      sfMeta.style.color = '#f87171';
    }

    const camPill = document.getElementById('cam-pill');
    camPill.innerHTML = `<span class="dot"></span>${d.cctv.connected ? `Entrance CCTV: Live (${esc(d.cctv.last_frame_at)})` : 'Entrance CCTV: Offline'}`;
    camPill.className = 'pill ' + (d.cctv.connected ? 'ok' : 'err');
    document.getElementById('cam-err').textContent = d.cctv.error || '';

    const admsPill = document.getElementById('adms-pill');
    admsPill.innerHTML = `<span class="dot"></span>${d.adms.connected ? `ADMS: Connected (${esc(d.adms.pending_cmds)} queued)` : 'ADMS: Waiting'}`;
    admsPill.className = 'pill ' + (d.adms.connected ? 'ok' : '');

    const sipPill = document.getElementById('sip-pill');
    sipPill.innerHTML = `<span class="dot"></span>${d.sip_running ? 'SIP :5060 Listening' : 'SIP :5060 Off'}`;
    sipPill.className = 'pill ' + (d.sip_running ? 'ok' : 'err');

    const dwell = document.getElementById('dwell-badge');
    dwell.innerHTML = `<span class="dot"></span>${d.cctv.person_present ? `Waiting: ${esc(d.cctv.dwell_seconds)}s` : 'Clear'}`;
    dwell.className = 'pill ' + (d.cctv.person_present ? 'err' : 'ok');

    const camSel = document.getElementById('cam-source');
    const srcKeys = (d.camera_sources || []).map(s => s.key).join('|');
    if (camSel.dataset.keys !== srcKeys) {
      camSel.innerHTML = (d.camera_sources || []).map(s => `<option value="${esc(s.key)}">📹 ${esc(s.name)}</option>`).join('');
      camSel.dataset.keys = srcKeys;
    }
    if (d.cctv.active_source && document.activeElement !== camSel) {
      camSel.value = d.cctv.active_source;
    }

    if (d.sound_profile && document.activeElement !== document.getElementById('sound-profile')) {
      document.getElementById('sound-profile').value = d.sound_profile;
    }

    lastEvents = d.senseface.recent_events || [];
    renderEvents();

    renderPaged('unlocks', 'unlocks-tbody', d.unlocks || [], 4, 'No system unlocks yet', u =>
      `<tr><td>${esc(u.time)}</td><td>${esc(u.client)}</td><td>${esc(u.duration_sec)}</td>` +
      `<td><span class="pill" title="${esc(u.message)}">${u.ok ? 'OK' : 'FAILED'}</span></td></tr>`
    );

    const alerts = d.alerts || [];
    const active = alerts.find(a => !a.acknowledged);
    const banner = document.getElementById('alert-banner');
    if (active) {
      banner.style.display = 'flex';
      document.getElementById('alert-title').textContent = '🔔 ' + active.title;
      document.getElementById('alert-msg').textContent = active.message + ' (' + active.timestamp + ')';
      const thumb = document.getElementById('alert-thumb');
      if (active.snapshot) {
        thumb.src = '/alerts/' + encodeURIComponent(active.snapshot);
        thumb.style.display = 'block';
      } else {
        thumb.style.display = 'none';
      }
      if (lastAlertId !== active.id) {
        lastAlertId = active.id;
        playAlertSong();
        if ('Notification' in window && Notification.permission === 'granted') {
          new Notification(active.title, {body: active.message});
        }
      }
    } else {
      banner.style.display = 'none';
    }

    document.getElementById('alert-tbody').innerHTML = alerts.slice(0, 8).map(a =>
      `<tr><td>${esc(a.timestamp)}</td><td>${esc(a.source)}</td><td>${esc(a.message)}</td><td>${a.snapshot ? `<a href="/alerts/${esc(encodeURIComponent(a.snapshot))}" target="_blank" rel="noopener" style="color:var(--accent)">View</a>` : '-'}</td></tr>`
    ).join('') || '<tr><td colspan="4" class="small">No alerts yet</td></tr>';

    lastPasses = d.passes || [];
    renderPasses();
  } catch (e) {}
}

let lastEvents = [];
function renderEvents() {
  // Method dropdown lists the methods seen in the data; keep the current choice across refreshes.
  const sel = document.getElementById('event-method');
  const methods = [...new Set(lastEvents.map(e => e.method).filter(Boolean))].sort();
  const known = [...sel.options].slice(1).map(o => o.value);
  if (methods.join('|') !== known.join('|')) {
    const cur = sel.value;
    sel.innerHTML = '<option value="">All methods</option>' + methods.map(m => `<option value="${esc(m)}">${esc(m)}</option>`).join('');
    sel.value = methods.includes(cur) ? cur : '';
  }
  const q = document.getElementById('event-search').value.trim().toLowerCase();
  const m = sel.value;
  const list = lastEvents.filter(e =>
    (!m || e.method === m) &&
    (!q || String(e.name || '').toLowerCase().includes(q) || String(e.user_id || '').includes(q)));
  renderPaged('events', 'events-tbody', list, 3, (q || m) ? 'No matching events' : 'No recent events', e =>
    `<tr><td>${esc(e.timestamp)}</td><td>${esc(e.name)}</td><td><span class="pill">${esc(e.method)}</span></td></tr>`
  );
}

let lastPasses = [];
function renderPasses() {
  const filter = document.getElementById('pass-filter').value;
  const q = document.getElementById('pass-search').value.trim().toLowerCase();
  const list = lastPasses.filter(p =>
    (filter === 'all' || (filter === 'removed' ? p.removed : !p.removed)) &&
    (!q || String(p.name || '').toLowerCase().includes(q) || String(p.user_id || p.uid || '').includes(q)));
  const nActive = lastPasses.filter(p => !p.removed).length;
  const sel = document.getElementById('pass-filter');
  sel.options[0].text = `Active (${nActive})`; sel.options[1].text = `Archived (${lastPasses.length - nActive})`; sel.options[2].text = `All (${lastPasses.length})`;
  const empty = q ? 'No matching passes' : filter === 'removed' ? 'No archived passes' : (filter === 'active' ? 'No active passes' : 'No walk-in passes created');
    renderPaged('passes', 'pass-tbody', list, 5, empty, p =>
      `<tr>
        <td>${esc(p.name)}${p.removed ? ' <span class="small">(Archived)</span>' : (p.expired ? ' <span class="small" title="Expired: removing from device…">(Exp, removing…)</span>' : '')}</td>
        <td><b>${esc(p.user_id || p.uid || '-')}</b></td>
        <td class="pin-box" style="font-size:.92rem;${p.removed ? 'opacity:.4;text-decoration:line-through;' : ''}">${esc(p.pin)}</td>
        <td>${p.has_face ? '🤳 Face+PIN' : (p.synced ? '✅ PIN' : '⚠️')}</td>
        <td class="row" style="gap:4px;">
          ${p.removed ? `<span class="small" title="PIN removed from SenseFace 3A">${esc(p.removed_at || 'archived')}</span>` : `<button class="btn btn-ghost btn-xs" data-id="${esc(p.user_id || p.uid)}" data-pin="${esc(p.pin)}" onclick="copyPass(this.dataset.id, this.dataset.pin)">Copy</button>`}
          ${(!p.removed && p.user_id) ? `<button class="btn btn-danger btn-xs" data-user-id="${esc(p.user_id)}" onclick="deletePass(this.dataset.userId)">Del</button>` : ''}
        </td>
      </tr>`
    );
}

// Client-side pagination for the dashboard lists (5 rows per page). The page is kept across refreshes.
const PAGE_SIZE = 5;
const pages = {};
const pagedArgs = {};
function renderPaged(key, tbodyId, items, colspan, emptyMsg, rowFn) {
  pagedArgs[key] = [key, tbodyId, items, colspan, emptyMsg, rowFn];
  const nPages = Math.max(1, Math.ceil(items.length / PAGE_SIZE));
  const page = Math.min(Math.max(pages[key] || 0, 0), nPages - 1);
  pages[key] = page;
  document.getElementById(tbodyId).innerHTML =
    items.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE).map(rowFn).join('') ||
    `<tr><td colspan="${colspan}" class="small">${esc(emptyMsg)}</td></tr>`;
  const pager = document.getElementById(tbodyId + '-pager');
  pager.innerHTML = nPages <= 1 ? '' :
    `<button class="btn btn-ghost btn-xs" ${page === 0 ? 'disabled' : ''} onclick="goPage('${key}', -1)">‹ Prev</button>` +
    `<span>Page ${page + 1} / ${nPages} · ${items.length} total</span>` +
    `<button class="btn btn-ghost btn-xs" ${page >= nPages - 1 ? 'disabled' : ''} onclick="goPage('${key}', 1)">Next ›</button>`;
}
function goPage(key, delta) {
  pages[key] = (pages[key] || 0) + delta;
  rerender(key);
}
function rerender(key) {
  if (key === 'passes') { renderPasses(); return; }
  if (pagedArgs[key]) renderPaged(...pagedArgs[key]);
}

function copyPass(id, pin) {
  const txt = `ZenicHub Entrance Access -> ID: ${id} | PIN: ${pin} (Enter ID -> OK -> PIN -> OK)`;
  navigator.clipboard.writeText(txt).then(() => showToast('Copied ID & PIN!'));
}

// Double-click guard: one request per action at a time; the buttons stay disabled until it finishes.
const busy = {};
async function guarded(key, buttons, busyText, fn) {
  if (busy[key]) return;
  busy[key] = true;
  const saved = buttons.map(b => [b, b.innerHTML]);
  saved.forEach(([b]) => { b.disabled = true; b.classList.add('busy'); if (busyText) b.textContent = busyText; });
  try {
    await fn();
  } catch (e) {
    showToast('⚠️ Request failed: ' + (e && e.message ? e.message : e));
  } finally {
    saved.forEach(([b, html]) => { b.disabled = false; b.classList.remove('busy'); b.innerHTML = html; });
    busy[key] = false;
  }
}

async function deletePass(userId) {
  if (busy['del-' + userId]) return;
  if (!confirm('Remove access for pass ID ' + userId + '?')) return;
  const btns = [...document.querySelectorAll('button[data-user-id]')].filter(b => b.dataset.userId === String(userId));
  await guarded('del-' + userId, btns, '...', async () => {
    const r = await fetch('/api/daypass/delete', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({user_id: userId})});
    const d = await r.json();
    showToast(d.message || ('Removed pass ID ' + userId));
    refresh();
  });
}

async function syncClock() {
  const btns = [...document.querySelectorAll('button[onclick="syncClock()"]')];
  await guarded('sync', btns, '⏳ Syncing...', async () => {
    const r = await fetch('/api/sync-time', {method:'POST'});
    const d = await r.json();
    showToast(d.message);
    refresh();
  });
}

let unlockTimer = null;
function showUnlockState(ok, sec, message) {
  // The device relocks by itself after `sec` seconds; show that instead of leaving "unlocked" on screen.
  const el = document.getElementById('unlock-msg');
  if (unlockTimer) { clearInterval(unlockTimer); unlockTimer = null; }
  if (!ok) { el.textContent = '⚠️ ' + message; el.style.color = '#f87171'; return Promise.resolve(); }
  return new Promise(resolve => {
    let left = sec;
    const tick = () => {
      if (left > 0) {
        el.textContent = `🔓 Unlocked — auto-locks in ${left}s`;
        el.style.color = '#fbbf24';
        left -= 1;
      } else {
        clearInterval(unlockTimer); unlockTimer = null;
        el.textContent = `🔒 Locked again (auto) at ${new Date().toLocaleTimeString()}`;
        el.style.color = '#4ade80';
        resolve();
      }
    };
    tick();
    unlockTimer = setInterval(tick, 1000);
  });
}

async function unlockDoor(ack) {
  const btns = [...document.querySelectorAll('.btn-unlock')];
  // Buttons stay disabled while the device is working AND while the door is open (it relocks by itself).
  await guarded('unlock', btns, '⏳ Unlocking...', async () => {
    const sec = parseInt(document.getElementById('unlock-sec').value || '3', 10);
    const el = document.getElementById('unlock-msg');
    el.textContent = '⏳ Sending unlock to SenseFace 3A...'; el.style.color = '#fbbf24';
    const r = await fetch('/api/unlock', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({duration_sec: sec})});
    const d = await r.json();
    if (ack) await ackAlerts();
    showToast(d.message);
    refresh();
    btns.forEach(b => { if (d.ok) b.textContent = '🔓 Door open...'; });
    await showUnlockState(d.ok, sec, d.message);
  });
}

async function createPass() {
  const btn = document.getElementById('push-btn');
  await guarded('daypass', [btn], 'Pushing...', async () => {
    const input = document.getElementById('guest-name');
    const name = input.value.trim();
    if (!name) {
      input.classList.add('invalid');
      document.getElementById('name-err').textContent = '⚠️ Guest name is required';
      input.focus();
      return;
    }
    const r = await fetch('/api/daypass', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({name})});
    const d = await r.json();
    if (!r.ok) {
      document.getElementById('pin-result').innerHTML = `<span style="color:#fca5a5;">⚠️ ${esc(d.error || 'Could not create Day Pass')}</span>`;
      showToast(d.error || 'Could not create Day Pass');
      return;
    }
    document.getElementById('pin-result').innerHTML = `Guest <b>${esc(d.name)}</b> | ID: <span class="pin-box">${esc(d.user_id || d.uid)}</span> | PIN: <span class="pin-box">${esc(d.pin)}</span> ` + (d.synced ? '<span style="color:#4ade80;">(✅ Pushed to SenseFace 3A)</span>' : `<span style="color:#fca5a5;">(⚠️ Not synced now, queued via ADMS: ${esc(d.error || 'Offline')})</span>`);
    document.getElementById('guest-name').value = '';
    showToast(d.synced ? 'Walk-in Pass pushed!' : 'Saved locally (SenseFace offline)');
    refresh();
  });
}

async function testAlert() {
  await fetch('/api/test-alert', {method:'POST'});
  refresh();
}

async function ackAlerts() {
  await fetch('/api/ack-alerts', {method:'POST'});
  refresh();
}

async function switchCamera() {
  const source = document.getElementById('cam-source').value;
  const r = await fetch('/api/camera/switch', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({source})});
  const d = await r.json();
  showToast(d.message || 'Switched camera');
  refresh();
}

async function flipCamera() {
  const r = await fetch('/api/camera/flip', {method:'POST'});
  const d = await r.json();
  showToast(d.message || 'Rotated');
  refresh();
}

async function probeOnvif() {
  const el = document.getElementById('probe-res');
  el.textContent = 'Scanning SenseFace 3A ports (554, 8554, 80, 8000, 8080)...';
  const r = await fetch('/api/camera/probe-onvif', {method:'POST'});
  const d = await r.json();
  if (d.found_rtsp) {
    document.getElementById('cfg-sf-rtsp').value = d.found_rtsp;
    el.innerHTML = `<span style="color:#4ade80;">✅ Found live stream: ${esc(d.found_rtsp)}</span>`;
  } else if (d.open_ports && d.open_ports.length) {
    el.innerHTML = `<span style="color:#fbbf24;">Open ports: ${esc(d.open_ports.join(', '))} — RTSP stream requires ONVIF/password check.</span>`;
  } else {
    el.innerHTML = `<span style="color:#fca5a5;">❌ No ONVIF/RTSP ports open on ${esc(d.ip)} — please enable ONVIF in SenseFace 3A Menu.</span>`;
  }
}

async function openSettings() {
  const r = await fetch('/api/settings');
  const c = await r.json();
  document.getElementById('lan-ip-chip').textContent = c.lan_ip;
  document.getElementById('sip-uri-chip').textContent = `sip:reception@${c.lan_ip}:5060`;
  document.getElementById('admin-token-chip').textContent = c.admin_token || '';
  document.getElementById('cfg-wait').value = c.wait_threshold_sec;
  document.getElementById('cfg-rep-int').value = c.repeat_interval_sec;
  document.getElementById('cfg-sf-rtsp').value = c.senseface_rtsp_url || '';
  document.getElementById('cfg-voice').value = c.voice_message;
  document.getElementById('cfg-tg-token').value = c.telegram_bot_token;
  document.getElementById('cfg-tg-chat').value = c.telegram_chat_id;
  document.getElementById('cfg-line-token').value = c.line_channel_access_token;
  document.getElementById('cfg-line-to').value = c.line_to_id;
  document.getElementById('settings-modal').style.display = 'flex';
}

function closeSettings() {
  document.getElementById('settings-modal').style.display = 'none';
}

async function saveSettings() {
  const payload = {
    wait_threshold_sec: parseInt(document.getElementById('cfg-wait').value || '15', 10),
    repeat_interval_sec: parseInt(document.getElementById('cfg-rep-int').value || '20', 10),
    senseface_rtsp_url: document.getElementById('cfg-sf-rtsp').value,
    voice_message: document.getElementById('cfg-voice').value,
    telegram_bot_token: document.getElementById('cfg-tg-token').value,
    telegram_chat_id: document.getElementById('cfg-tg-chat').value,
    line_channel_access_token: document.getElementById('cfg-line-token').value,
    line_to_id: document.getElementById('cfg-line-to').value,
  };
  await fetch('/api/settings', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
  closeSettings();
  showToast('Settings saved!');
  refresh();
}

async function shutdownServer() {
  if (!confirm('Stop PMS Walk-in Auto Pass Server?')) return;
  try { await fetch('/api/shutdown', {method:'POST'}); } catch (e) {}
  document.body.innerHTML = '<div style="padding:40px;text-align:center;color:#f8fafc;"><h2>Server Stopped</h2><p>You can close this tab or reopen PMS_Walkin_AutoPass.exe anytime.</p></div>';
}

applyCamView();
setInterval(refresh, 2500);
refresh();
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    # Drop clients that open a connection and then send nothing (slowloris / idle socket exhaustion).
    timeout = 30

    def log_message(self, format, *args):
        return

    def end_headers(self):
        # Clickjacking: the console must never be framed by another site (it controls the door).
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        # The enrollment URL carries a one-time token: never leak it in Referer headers.
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    PUBLIC_GET = {"/login", "/enroll"}
    PUBLIC_POST = {"/api/login", "/api/enroll"}

    def _send_json(self, code: int, payload: dict, extra_headers: dict | None = None):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    # ---- Security helpers ----------------------------------------------------
    def _host_ok(self) -> bool:
        """Accept only IP-literal or localhost Host headers (blocks DNS-rebinding attacks)."""
        host = (self.headers.get("Host") or "").strip()
        if host.startswith("["):
            hostname = host[1:].split("]", 1)[0]
        else:
            hostname = host.rsplit(":", 1)[0] if ":" in host else host
        if hostname.lower() == "localhost":
            return True
        try:
            ipaddress.ip_address(hostname)
            return True
        except ValueError:
            return False

    def _is_loopback(self) -> bool:
        try:
            return ipaddress.ip_address(self.client_address[0]).is_loopback
        except ValueError:
            return False

    def _auth_state(self) -> tuple[bool, bool]:
        """Return (authenticated, via_header). Header auth is for server-to-server (PMS webhook)."""
        auth = self.headers.get("Authorization") or ""
        hdr_tok = auth[7:].strip() if auth.lower().startswith("bearer ") else (self.headers.get("X-Auth-Token") or "").strip()
        if hdr_tok:
            return token_matches(hdr_tok), token_matches(hdr_tok)
        try:
            morsel = SimpleCookie(self.headers.get("Cookie") or "").get(AUTH_COOKIE)
        except CookieError:
            morsel = None
        if morsel and token_matches(morsel.value):
            return True, False
        if TRUST_LOCALHOST and self._is_loopback():
            return True, False
        return False, False

    def _guard(self, path: str, method: str) -> bool:
        """Gatekeeper for every request. Sends the error response itself and returns False on deny."""
        if path.startswith("/iclock/"):
            if self.client_address[0] in ADMS_ALLOWED_IPS:
                return True
            self._send_text(403, "Forbidden")
            return False
        if not self._host_ok():
            self._send_text(403, "Forbidden: invalid Host header")
            return False
        authed, via_header = self._auth_state()
        # CSRF: browsers cannot add custom headers cross-site without a CORS preflight we never allow.
        if method == "POST" and not via_header and self.headers.get("X-PMS-Client") != "1":
            self._send_json(403, {"ok": False, "error": "Missing X-PMS-Client header"})
            return False
        public = path in (self.PUBLIC_GET if method == "GET" else self.PUBLIC_POST)
        if public or authed:
            return True
        if method == "GET" and path == "/":
            self.send_response(302)
            self.send_header("Location", "/login")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._send_json(401, {"ok": False, "error": "Authentication required"})
        return False

    def _send_text(self, code: int, text: str, ctype: str = "text/plain; charset=utf-8"):
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        if not self._guard(parsed.path, "GET"):
            return

        if parsed.path == "/":
            self._send_text(200, DASHBOARD_HTML, "text/html; charset=utf-8")
        elif parsed.path == "/login":
            self._send_text(200, LOGIN_HTML, "text/html; charset=utf-8")
        elif parsed.path == "/enroll":
            self._send_text(200, ENROLL_HTML, "text/html; charset=utf-8")
        elif parsed.path == "/iclock/cdata":
            sn = (qs.get("SN") or [""])[0]
            adms.record_checkin(sn)
            handshake = (
                f"GET OPTION FROM: {sn}\n"
                "Stamp=9999\nOpStamp=9999\nPhotoStamp=9999\n"
                "ErrorDelay=30\nDelay=5\nTransTimes=00:00;14:05\n"
                "TransInterval=1\nTransFlag=TransData AttLog\tOpLog\tAttPhoto\tEnrollUser\tEnrollFP\tFPImag\tBIODATA\tFACE\n"
                "Realtime=1\nEncrypt=0\n"
            )
            self._send_text(200, handshake)
        elif parsed.path == "/iclock/getrequest":
            sn = (qs.get("SN") or [""])[0]
            adms.record_checkin(sn)
            self._send_text(200, adms.pop_pending_commands())
        elif parsed.path == "/api/status":
            with PASSES_LOCK:
                passes = load_passes()
            self._send_json(200, {
                "senseface": senseface.get_status(),
                "camera_sources": [{"key": k, "name": v.get("name", k)} for k, v in CFG["cctv"]["sources"].items()],
                "cctv": dict(watcher.get_status(), rtsp_url=re.sub(r"//[^/@]*@", "//***@", watcher.get_status().get("rtsp_url", ""))),
                "alerts": dispatcher.get_history(),
                "passes": passes,
                "unlocks": recent_unlocks(50),
                "adms": adms.get_status(),
                "sip_running": sip_listener.running,
                "sound_profile": CFG["alerts"].get("sound_profile", "hotel_bell"),
            })
        elif parsed.path == "/api/settings":
            with CFG_LOCK:
                self._send_json(200, {
                    "lan_ip": get_lan_ip(),
                    "server_port": CFG.get("server_port", 8095),
                    "wait_threshold_sec": CFG["cctv"].get("wait_threshold_sec", 15),
                    "senseface_rtsp_url": CFG["cctv"]["sources"].get("senseface", {}).get("rtsp_url", ""),
                    "repeat_interval_sec": CFG["alerts"].get("repeat_interval_sec", 20),
                    "voice_message": CFG["alerts"].get("voice_message", ""),
                    "sound_profile": CFG["alerts"].get("sound_profile", "hotel_bell"),
                    "telegram_bot_token": mask_secret(CFG["alerts"].get("telegram_bot_token", "")),
                    "telegram_chat_id": CFG["alerts"].get("telegram_chat_id", ""),
                    "line_channel_access_token": mask_secret(CFG["alerts"].get("line_channel_access_token", "")),
                    "line_to_id": CFG["alerts"].get("line_to_id", ""),
                    "admin_token": ADMIN_TOKEN,
                })
        elif parsed.path == "/stream.mjpg":
            self.send_response(200)
            self.send_header("Cache-Control", "no-cache, private")
            self.send_header("Pragma", "no-cache")
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.end_headers()
            try:
                while True:
                    jpg = watcher.get_latest_jpeg()
                    if jpg:
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n")
                    time.sleep(0.45)
            except Exception:
                return
        elif parsed.path == "/snapshot.jpg":
            jpg = watcher.get_latest_jpeg()
            if jpg:
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(jpg)))
                self.end_headers()
                self.wfile.write(jpg)
            else:
                self.send_response(204)
                self.end_headers()
        elif parsed.path.startswith("/alerts/"):
            fname = os.path.basename(parsed.path)
            fpath = os.path.join(ALERTS_DIR, fname)
            if os.path.isfile(fpath):
                with open(fpath, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_response(404)
                self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()

    def _handle_unlock(self, data: dict):
        dur = int(data.get("duration_sec") or sf_cfg.get("default_unlock_sec", 3))
        ok, msg = senseface.unlock_door(duration_sec=dur)
        if ok:
            senseface.note_remote_unlock()
        client = self.client_address[0]
        entry = {
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "client": "local PC" if self._is_loopback() else client,
            "duration_sec": max(1, min(15, dur)),
            "ok": ok,
            "message": msg,
        }
        append_unlock_log(entry)
        print(f"[unlock] {entry['time']} from {entry['client']} {entry['duration_sec']}s -> {'OK' if ok else 'FAIL'}: {msg}")
        self._send_json(200 if ok else 502, {"ok": ok, "message": msg})

    def _handle_daypass(self, data: dict):
        guest_name = str(data.get("name") or "").strip()[:40]
        if not guest_name:
            self._send_json(400, {"ok": False, "error": "Guest name is required"})
            return
        ok, info = senseface.create_day_pass_pin(guest_name, clean_pin(data.get("pin")))
        now_dt = datetime.now()
        start_s = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        end_s = (now_dt + timedelta(hours=clamp_hours(data.get("valid_hours")))).strftime("%Y-%m-%d %H:%M:%S")
        user_id = str(info.get("user_id") or info.get("uid") or new_offline_user_id())
        pin_code = str(info.get("pin"))
        # pyzk cannot set a validity window, so also push USERINFO via ADMS with Start/EndDatetime.
        # If the device was offline for pyzk, this ADMS command also creates the user once it checks in.
        adms.queue_user_info(user_id, info.get("name") or guest_name, pin_code, start_s, end_s)
        record = {
            "name": info.get("name") or guest_name,
            "pin": pin_code,
            "uid": info.get("uid"),
            "user_id": user_id,
            "created_at": info.get("created_at") or start_s,
            "expires_at": end_s,
            "synced": ok,
            "has_face": False,
            "error": info.get("error", ""),
        }
        with PASSES_LOCK:
            items = load_passes()
            items.insert(0, record)
            save_passes(items)
        self._send_json(200, record)

    def do_POST(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            length = 0
        if length > 15 * 1024 * 1024:
            self._send_json(413, {"ok": False, "error": "Request too large"})
            return
        raw = self.rfile.read(length) if length > 0 else b""
        if not self._guard(parsed.path, "POST"):
            return

        if parsed.path == "/iclock/cdata":
            sn = (qs.get("SN") or [""])[0]
            adms.record_checkin(sn)
            table = ((qs.get("table") or [""])[0]).lower()
            if table in ("attlog", "rtlog"):
                for user_id, ts, method in parse_push_access_log(raw.decode("utf-8", errors="ignore")):
                    senseface.record_push_event(user_id, ts, method)
            self._send_text(200, "OK")
            return
        if parsed.path == "/iclock/devicecmd":
            sn = (qs.get("SN") or [""])[0]
            adms.record_checkin(sn)
            adms.handle_devicecmd(raw.decode("utf-8", errors="ignore"))
            self._send_text(200, "OK")
            return

        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}

        if parsed.path == "/api/login":
            if token_matches(str(data.get("token") or "")):
                cookie = f"{AUTH_COOKIE}={ADMIN_TOKEN}; HttpOnly; SameSite=Strict; Path=/; Max-Age=2592000"
                self._send_json(200, {"ok": True}, {"Set-Cookie": cookie})
            else:
                time.sleep(1.0)  # slow down token guessing
                self._send_json(401, {"ok": False, "error": "Invalid token"})
        elif parsed.path == "/api/enroll-link":
            tok = create_enroll_invite()
            port = int(CFG.get("server_port", 8095))
            self._send_json(200, {
                "ok": True,
                "url": f"http://{get_lan_ip()}:{port}/enroll?t={tok}",
                "expires_in_min": ENROLL_LINK_TTL_SEC // 60,
            })
        elif parsed.path == "/api/unlock":
            if not UNLOCK_BUSY.acquire(blocking=False):
                self._send_json(409, {"ok": False, "busy": True, "message": "Unlock already in progress, please wait"})
                return
            try:
                self._handle_unlock(data)
            finally:
                UNLOCK_BUSY.release()
        elif parsed.path == "/api/sync-time":
            ok, msg = senseface.sync_time()
            self._send_json(200 if ok else 502, {"ok": ok, "message": msg})
        elif parsed.path == "/api/daypass":
            if not DAYPASS_BUSY.acquire(blocking=False):
                self._send_json(409, {"ok": False, "busy": True, "error": "Another Day Pass is being created, please wait"})
                return
            try:
                self._handle_daypass(data)
            finally:
                DAYPASS_BUSY.release()
        elif parsed.path in ("/api/enroll", "/api/pms/webhook"):
            authed = self._auth_state()[0]
            guest_name = str(data.get("guest_name") or data.get("name") or "PMS Guest").strip()[:40] or "PMS Guest"
            valid_hours = clamp_hours(data.get("valid_hours"))
            # Only staff / PMS (authenticated) may choose a PIN; public guests always get a random one.
            requested_pin = clean_pin(data.get("pin")) if authed else None
            b64_in = str(data.get("selfie_base64") or "").strip()
            if "," in b64_in:
                b64_in = b64_in.split(",", 1)[1]
            if not b64_in:
                self._send_json(400, {"ok": False, "error": "selfie_base64 is required"})
                return
            try:
                raw_img = base64.b64decode(b64_in)
                photo_b64, photo_sz = prepare_biophoto_b64(raw_img)
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": f"Invalid selfie image: {exc}"})
                return
            if not authed and not consume_enroll_invite(str(data.get("invite") or "")):
                self._send_json(403, {"ok": False, "error": "Enrollment link is invalid, expired, or already used. Please ask Reception for a new link."})
                return

            ok, info = senseface.create_day_pass_pin(guest_name, requested_pin)
            user_id = str(info.get("user_id") or info.get("uid") or new_offline_user_id())
            pin_code = str(info.get("pin"))
            now_dt = datetime.now()
            exp_dt = now_dt + timedelta(hours=valid_hours)
            start_s = now_dt.strftime("%Y-%m-%d %H:%M:%S")
            end_s = exp_dt.strftime("%Y-%m-%d %H:%M:%S")

            adms.queue_user_and_face(
                pin_id=user_id,
                name=guest_name,
                passwd=pin_code,
                photo_b64=photo_b64,
                photo_size=photo_sz,
                start_dt=start_s,
                end_dt=end_s,
            )

            record = {
                "name": guest_name,
                "booking_id": data.get("booking_id", ""),
                "pin": pin_code,
                "uid": info.get("uid"),
                "user_id": user_id,
                "created_at": start_s,
                "expires_at": end_s,
                "synced": ok,
                "has_face": True,
                "error": info.get("error", ""),
            }
            with PASSES_LOCK:
                items = load_passes()
                items.insert(0, record)
                save_passes(items)
            self._send_json(200, {"ok": True, "pass": record})
        elif parsed.path == "/api/daypass/delete":
            # Only users that exist in our pass list can be deleted (never arbitrary device users).
            user_id = str(data.get("user_id") or data.get("uid") or "").strip()
            now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with PASSES_LOCK:
                items = load_passes()
                rec = next((p for p in items if not p.get("removed")
                            and str(p.get("user_id") or p.get("uid") or "") == user_id), None) if user_id else None
                if rec is not None:
                    # Expire it now, so the expiry worker keeps retrying if the device is unreachable.
                    rec["expires_at"] = min(str(rec.get("expires_at") or now_s), now_s)
                    rec["expired"] = True
                    save_passes(items)
                    snapshot = dict(rec)
            if rec is None:
                self._send_json(404, {"ok": False, "message": f"No active pass with ID {user_id}"})
                return
            done, msg = remove_pass_from_device(snapshot)
            with PASSES_LOCK:
                items = load_passes()
                apply_removal_result(items, pass_key(snapshot), done, msg, bool(snapshot.get("adms_delete_queued")))
                save_passes(items)
            self._send_json(200, {
                "ok": done,
                "message": f"Removed pass ID {user_id}" if done else f"Device unreachable; pass ID {user_id} expired and will be removed automatically when the device is back ({msg})",
            })
        elif parsed.path == "/api/camera/probe-onvif":
            res = probe_onvif_ports(sf_cfg["ip"])
            self._send_json(200, res)
        elif parsed.path == "/api/camera/switch":
            src = str(data.get("source") or "")
            with CFG_LOCK:
                source = CFG["cctv"]["sources"].get(src)
                if source is None:
                    self._send_json(400, {"ok": False, "message": f"Unknown camera source '{src}'"})
                    return
                CFG["cctv"]["active_source"] = src
                apply_active_camera()
                watcher.switch_source(src, CFG["cctv"]["rtsp_url"], CFG["cctv"]["name"],
                                      CFG["cctv"]["flip_180"], CFG["cctv"]["entrance_roi"])
                save_cfg()
            self._send_json(200, {"ok": True, "message": f"Switched to {source.get('name', src)}"})
        elif parsed.path == "/api/camera/flip":
            # Rotate the active camera 180 degrees. The ROI is rotated too, so it keeps
            # covering the same physical spot (the doorstep) in the rotated picture.
            with CFG_LOCK:
                key = CFG["cctv"].get("active_source")
                src = CFG["cctv"]["sources"].get(key)
                if src is None:
                    self._send_json(400, {"ok": False, "message": "No active camera"})
                    return
                src["flip_180"] = not bool(src.get("flip_180", False))
                x1, y1, x2, y2 = src.get("entrance_roi") or DEFAULT_ROI
                src["entrance_roi"] = [round(1 - x2, 4), round(1 - y2, 4), round(1 - x1, 4), round(1 - y1, 4)]
                apply_active_camera()
                watcher.switch_source(key, CFG["cctv"]["rtsp_url"], CFG["cctv"]["name"],
                                      CFG["cctv"]["flip_180"], CFG["cctv"]["entrance_roi"])
                save_cfg()
                flipped = src["flip_180"]
            self._send_json(200, {"ok": True, "flip_180": flipped,
                                  "message": f"{src.get('name', key)}: rotated 180° {'ON' if flipped else 'OFF'}"})
        elif parsed.path == "/api/settings":
            with CFG_LOCK:
                if "wait_threshold_sec" in data:
                    try:
                        CFG["cctv"]["wait_threshold_sec"] = max(5, min(600, int(data["wait_threshold_sec"])))
                    except (TypeError, ValueError):
                        pass
                new_sf_url = str(data.get("senseface_rtsp_url") or "").strip()
                if new_sf_url and "senseface" in CFG["cctv"]["sources"]:
                    CFG["cctv"]["senseface_rtsp_url"] = new_sf_url
                    CFG["cctv"]["sources"]["senseface"]["rtsp_url"] = new_sf_url
                    if CFG["cctv"].get("active_source") == "senseface":
                        apply_active_camera()
                        watcher.switch_source("senseface", CFG["cctv"]["rtsp_url"], CFG["cctv"]["name"],
                                              CFG["cctv"]["flip_180"], CFG["cctv"]["entrance_roi"])
                for k in ["sound_profile", "repeat_interval_sec", "voice_message", "telegram_bot_token", "telegram_chat_id", "line_channel_access_token", "line_to_id"]:
                    if k not in data:
                        continue
                    val = data[k]
                    if k in SECRET_KEYS and str(val).startswith(SECRET_MASK):
                        continue  # masked placeholder sent back unchanged: keep stored secret
                    if k == "repeat_interval_sec":
                        try:
                            val = int(val)
                        except (TypeError, ValueError):
                            continue
                    elif k == "voice_message":
                        val = str(val)[:200]
                    CFG["alerts"][k] = val
                with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                    json.dump(CFG, f, indent=2)
                dispatcher.update_config(CFG["alerts"])
            self._send_json(200, {"ok": True})
        elif parsed.path == "/api/test-alert":
            entry = dispatcher.trigger(
                title="Test Entrance Alert",
                message="Simulated walk-in guest waiting outside the entrance.",
                snapshot_bytes=watcher.get_latest_jpeg(),
                source="Manual Test",
            )
            self._send_json(200, {"ok": True, "alert": entry})
        elif parsed.path == "/api/ack-alerts":
            dispatcher.acknowledge_all()
            self._send_json(200, {"ok": True})
        elif parsed.path == "/api/shutdown":
            self._send_json(200, {"ok": True, "message": "Shutting down..."})
            def _stop():
                time.sleep(0.3)
                watcher.stop()
                sip_listener.stop()
                os._exit(0)
            threading.Thread(target=_stop, daemon=True).start()
        else:
            self._send_json(404, {"error": "Not found"})


class ExclusiveHTTPServer(ThreadingHTTPServer):
    """HTTP server that refuses to share its port. On Windows, SO_REUSEADDR (Python's default
    for HTTPServer) lets a second copy of the app bind the same port, which means double
    device polling and double alerts. SO_EXCLUSIVEADDRUSE makes the second copy fail instead."""
    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def can_open_browser() -> bool:
    """Open a browser only on a desktop session. On a headless Linux server (systemd) Python's
    webbrowser could start a text browser on the console, so skip it there. PMS_NO_BROWSER=1 forces off."""
    if os.environ.get("PMS_NO_BROWSER"):
        return False
    if os.name == "nt":
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


if __name__ == "__main__":
    port = int(CFG.get("server_port", 8095))
    # Bind first: if another copy is already running, stop here before it polls the
    # device, watches the camera or rings alerts a second time.
    try:
        server = ExclusiveHTTPServer(("0.0.0.0", port), Handler)
    except OSError as exc:
        print(f"PMS Walk-in Auto Pass is already running (port {port} in use: {exc}).")
        if can_open_browser():
            print(f"Opening the existing console: http://localhost:{port}")
            webbrowser.open(f"http://localhost:{port}")
            time.sleep(8)
        sys.exit(1)
    threading.Thread(target=senseface_poller, daemon=True).start()
    threading.Thread(target=expiry_worker, daemon=True).start()
    watcher.start()
    if sip_cfg.get("enabled", True):
        sip_listener.start()
    print(f"PMS Walk-in Auto Pass System (Phase 1 & 2) running on http://localhost:{port}")
    print(f"Admin Token (login from other devices / PMS webhook Bearer): {ADMIN_TOKEN}")
    print(f"ADMS /iclock/* allowed from: {', '.join(sorted(ADMS_ALLOWED_IPS))}")
    open_path = "/" if TRUST_LOCALHOST else "/login"
    if can_open_browser():
        threading.Timer(1.2, lambda: webbrowser.open(f"http://localhost:{port}{open_path}")).start()
    server.serve_forever()
