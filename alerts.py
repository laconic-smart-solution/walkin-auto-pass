"""Multi-channel alert dispatcher with musical alert profiles & repeat-until-ack."""
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime
import requests

try:  # Windows only: local beep / WAV playback on the server PC.
    import winsound
except ImportError:  # Linux / macOS server: no local sound; staff browsers play the chime.
    winsound = None


MELODIES = {
    "hotel_bell": [(523, 150), (659, 150), (784, 150), (1047, 260), (784, 140), (1047, 360)],
    "doorbell_chime": [(659, 240), (523, 420), (659, 240), (523, 460)],
    "urgent_melody": [(784, 120), (880, 120), (988, 120), (1175, 220), (988, 120), (1175, 280)],
}


class AlertDispatcher:
    """Dispatches entrance alerts across local audio/song, UI history, and webhooks."""

    def __init__(self, alert_cfg: dict, alerts_dir: str):
        self.cfg = alert_cfg
        self.alerts_dir = alerts_dir
        os.makedirs(self.alerts_dir, exist_ok=True)
        self._lock = threading.Lock()
        self.history = []
        self._repeat_stop = threading.Event()
        self.cleanup_snapshots()

    def cleanup_snapshots(self):
        """Delete alert snapshots older than snapshot_retention_days, and keep at most
        snapshot_max_files of them (newest kept). Only touches alert_*.jpg files."""
        try:
            days = float(self.cfg.get("snapshot_retention_days", 30))
            max_files = int(self.cfg.get("snapshot_max_files", 500))
            files = []
            for name in os.listdir(self.alerts_dir):
                if name.startswith("alert_") and name.lower().endswith(".jpg"):
                    path = os.path.join(self.alerts_dir, name)
                    files.append((os.path.getmtime(path), path))
            files.sort(reverse=True)  # newest first
            cutoff = time.time() - days * 86400
            for idx, (mtime, path) in enumerate(files):
                if (days > 0 and mtime < cutoff) or (max_files > 0 and idx >= max_files):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
        except Exception:
            pass

    def update_config(self, new_cfg: dict):
        with self._lock:
            self.cfg.update(new_cfg)

    def trigger(self, title: str, message: str, snapshot_bytes: bytes | None = None, source: str = "CCTV") -> dict:
        """Record an alert, save snapshot if provided, and notify configured channels."""
        now_dt = datetime.now()
        ts = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        snap_name = ""
        snap_path = ""
        if snapshot_bytes:
            # Microseconds in the name: two alerts in the same second never overwrite each other.
            snap_name = f"alert_{now_dt.strftime('%Y%m%d_%H%M%S_%f')}.jpg"
            snap_path = os.path.join(self.alerts_dir, snap_name)
            with open(snap_path, "wb") as f:
                f.write(snapshot_bytes)
            self.cleanup_snapshots()

        entry = {
            "id": now_dt.strftime("%Y%m%d%H%M%S%f"),
            "timestamp": ts,
            "source": source,
            "title": title,
            "message": message,
            "snapshot": snap_name,
            "acknowledged": False,
        }
        with self._lock:
            self.history.insert(0, entry)
            self.history = self.history[:50]

        self._repeat_stop.set()
        self._repeat_stop = threading.Event()

        threading.Thread(
            target=self._dispatch_async,
            args=(entry["id"], title, message, snap_path, self._repeat_stop),
            daemon=True,
        ).start()
        return entry

    def acknowledge_all(self):
        with self._lock:
            for item in self.history:
                item["acknowledged"] = True
        self._repeat_stop.set()

    def has_unacked(self, alert_id: str) -> bool:
        with self._lock:
            return any(item["id"] == alert_id and not item["acknowledged"] for item in self.history)

    def get_history(self) -> list[dict]:
        with self._lock:
            return list(self.history)

    def play_test_sound(self, profile: str | None = None):
        threading.Thread(target=self._play_windows_alert, args=(profile, False), daemon=True).start()

    def _dispatch_async(self, alert_id: str, title: str, message: str, snap_path: str, stop_ev: threading.Event):
        if self.cfg.get("windows_sound_and_voice", True):
            self._play_windows_alert(speak=True)
        self._send_telegram(title, message, snap_path)
        self._send_line(title, message)
        self._send_webhook(title, message)

        if self.cfg.get("repeat_until_ack", True) and self.cfg.get("windows_sound_and_voice", True):
            interval = max(8, int(self.cfg.get("repeat_interval_sec", 20)))
            max_rep = max(1, int(self.cfg.get("max_repeats", 4)))
            for _ in range(max_rep):
                if stop_ev.wait(interval):
                    break
                if not self.has_unacked(alert_id):
                    break
                self._play_windows_alert(speak=True)

    def _play_windows_alert(self, profile_override: str | None = None, speak: bool = True):
        try:
            profile = (profile_override or self.cfg.get("sound_profile") or "hotel_bell").strip()
            custom_wav = (self.cfg.get("custom_sound_path") or "").strip()
            if profile == "mute":
                return

            if winsound is not None:
                if custom_wav and os.path.isfile(custom_wav) and custom_wav.lower().endswith(".wav"):
                    winsound.PlaySound(custom_wav, winsound.SND_FILENAME)
                else:
                    notes = MELODIES.get(profile, MELODIES["hotel_bell"])
                    for freq, dur in notes:
                        winsound.Beep(freq, dur)
            elif custom_wav and os.path.isfile(custom_wav) and shutil.which("aplay"):
                # Linux with a sound card: play the custom WAV if ALSA's aplay is installed.
                subprocess.Popen(["aplay", "-q", custom_wav], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            if speak:
                voice_msg = str(self.cfg.get("voice_message") or "Welcome alert! A guest is waiting at the entrance.")[:200]
                if os.name != "nt":
                    # Linux: speak with espeak-ng / espeak when installed (message passed as one argv item,
                    # never through a shell). On a headless server without either, this is skipped.
                    tts = shutil.which("espeak-ng") or shutil.which("espeak")
                    if tts:
                        subprocess.Popen([tts, "--", voice_msg], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    return
                # The message is passed via an environment variable, never spliced into the
                # command text, so quotes or other characters in it cannot run PowerShell code.
                ps_cmd = (
                    "Add-Type -AssemblyName System.Speech; "
                    "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                    "$s.Volume = 100; "
                    "$s.Speak($env:PMS_TTS_MSG)"
                )
                subprocess.Popen(
                    ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_cmd],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=dict(os.environ, PMS_TTS_MSG=voice_msg),
                )
        except Exception:
            pass

    def _send_telegram(self, title: str, message: str, snap_path: str):
        token = (self.cfg.get("telegram_bot_token") or "").strip()
        chat_id = (self.cfg.get("telegram_chat_id") or "").strip()
        if not token or not chat_id:
            return
        caption = f"🔔 {title}\n{message}"
        try:
            if snap_path and os.path.exists(snap_path):
                with open(snap_path, "rb") as img:
                    requests.post(
                        f"https://api.telegram.org/bot{token}/sendPhoto",
                        data={"chat_id": chat_id, "caption": caption},
                        files={"photo": img},
                        timeout=10,
                    )
            else:
                requests.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={"chat_id": chat_id, "text": caption},
                    timeout=10,
                )
        except Exception:
            pass

    def _send_line(self, title: str, message: str):
        token = (self.cfg.get("line_channel_access_token") or "").strip()
        to_id = (self.cfg.get("line_to_id") or "").strip()
        if not token or not to_id:
            return
        try:
            requests.post(
                "https://api.line.me/v2/bot/message/push",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json={"to": to_id, "messages": [{"type": "text", "text": f"🔔 {title}\n{message}"}]},
                timeout=10,
            )
        except Exception:
            pass

    def _send_webhook(self, title: str, message: str):
        url = (self.cfg.get("custom_webhook_url") or "").strip()
        if not url:
            return
        try:
            requests.post(
                url,
                json={"title": title, "message": message, "timestamp": datetime.now().isoformat()},
                timeout=8,
            )
        except Exception:
            pass
