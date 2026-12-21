"""ZKTeco ADMS / AC Push Protocol Manager for SenseFace 3A Face Photo Enrollment."""
import base64
import json
import os
import threading
import time
from datetime import datetime
from urllib.parse import parse_qs

import cv2
import numpy as np


def prepare_biophoto_b64(raw_bytes: bytes) -> tuple[str, int]:
    """Decode uploaded phone selfie, resize for ZKTeco Visible Light, and encode as JPEG base64."""
    arr = np.frombuffer(raw_bytes, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("Invalid image file")

    h, w = img.shape[:2]
    max_dim = 600
    if max(h, w) > max_dim:
        scale = max_dim / float(max(h, w))
        img = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)

    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
    if not ok:
        raise ValueError("Failed to encode JPEG")
    jpg_bytes = buf.tobytes()
    b64 = base64.b64encode(jpg_bytes).decode("ascii")
    return b64, len(jpg_bytes)


def _clean_field(value: str, limit: int) -> str:
    """Strip characters that would break the tab/line separated ADMS command format."""
    return str(value or "").replace("\t", " ").replace("\n", " ").replace("\r", " ")[:limit]


class ADMSManager:
    """Manages the ZKTeco ADMS command queue and device check-ins.

    Commands are persisted to disk (survive a restart). A command handed to the device moves
    to "inflight"; it is removed only when the device ACKs it with Return=0. A command with no
    ACK after ack_timeout_sec, or with an error Return code, is re-sent up to max_attempts times.
    """

    def __init__(self, state_path: str | None = None, ack_timeout_sec: int = 120, max_attempts: int = 5):
        self._lock = threading.Lock()
        self.state_path = state_path
        self.ack_timeout_sec = ack_timeout_sec
        self.max_attempts = max_attempts
        self._cmd_seq = int(time.time()) % 100000
        self.queue: list[dict] = []
        self.inflight: dict[str, dict] = {}
        self.failed: list[dict] = []
        self.last_device_sn = ""
        self.last_seen_at = ""
        self._load()

    # ---- persistence ---------------------------------------------------------
    def _load(self):
        if not self.state_path or not os.path.exists(self.state_path):
            return
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                st = json.load(f)
        except Exception:
            try:
                os.replace(self.state_path, f"{self.state_path}.corrupt-{datetime.now().strftime('%Y%m%d%H%M%S')}")
            except OSError:
                pass
            return
        # Anything that was in flight when we stopped was never confirmed: send it again first.
        inflight = sorted((st.get("inflight") or {}).values(), key=lambda c: c.get("id", 0))
        self.queue = inflight + list(st.get("queue") or [])
        self.failed = list(st.get("failed") or [])[-50:]
        self._cmd_seq = max([self._cmd_seq, int(st.get("seq") or 0)] + [int(c.get("id", 0)) for c in self.queue])

    def _save(self):
        """Persist state. Caller holds _lock."""
        if not self.state_path:
            return
        tmp = self.state_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"seq": self._cmd_seq, "queue": self.queue, "inflight": self.inflight,
                           "failed": self.failed[-50:]}, f)
            os.replace(tmp, self.state_path)
        except OSError:
            pass

    # ---- device check-in / status -------------------------------------------
    def record_checkin(self, sn: str):
        with self._lock:
            if sn:
                self.last_device_sn = sn
            self.last_seen_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def get_status(self) -> dict:
        with self._lock:
            return {
                "connected": bool(self.last_seen_at),
                "sn": self.last_device_sn,
                "last_seen": self.last_seen_at,
                "pending_cmds": len(self.queue) + len(self.inflight),
                "inflight_cmds": len(self.inflight),
                "failed_cmds": len(self.failed),
                "last_failed": self.failed[-1] if self.failed else None,
            }

    # ---- queueing -----------------------------------------------------------
    def _next_id(self) -> int:
        self._cmd_seq += 1
        return self._cmd_seq

    def _enqueue(self, pin_id: str, build) -> int:
        with self._lock:
            cmd_id = self._next_id()
            self.queue.append({"id": cmd_id, "pin_id": str(pin_id), "raw": build(cmd_id), "attempts": 0})
            self._save()
            return cmd_id

    def queue_user_and_face(
        self,
        pin_id: str,
        name: str,
        passwd: str,
        photo_b64: str,
        photo_size: int,
        start_dt: str,
        end_dt: str,
    ) -> list[int]:
        """Queue USERINFO (with Day Pass validity window) + BIOPHOTO commands."""
        cmd1_id = self.queue_user_info(pin_id, name, passwd, start_dt, end_dt)
        cmd2_id = self._enqueue(pin_id, lambda cid: (
            f"C:{cid}:DATA UPDATE BIOPHOTO PIN={_clean_field(pin_id, 24)}\tType=9\t"
            f"Size={int(photo_size)}\tFormat=0\tContent={photo_b64}"
        ))
        return [cmd1_id, cmd2_id]

    def queue_user_info(self, pin_id: str, name: str, passwd: str, start_dt: str, end_dt: str) -> int:
        """Queue USERINFO only (PIN-only Day Pass) with the Day Pass validity window."""
        return self._enqueue(pin_id, lambda cid: (
            f"C:{cid}:DATA UPDATE USERINFO PIN={_clean_field(pin_id, 24)}\tName={_clean_field(name or 'WalkIn Guest', 24)}\t"
            f"Pri=0\tPasswd={_clean_field(passwd, 8)}\tGrp=1\tStartDatetime={start_dt}\tEndDatetime={end_dt}"
        ))

    def queue_delete_user(self, pin_id: str) -> int:
        # Commands for this user that were not sent yet are pointless now: drop them, so a late
        # USERINFO can never re-create the user after the delete.
        with self._lock:
            self.queue = [c for c in self.queue if c.get("pin_id") != str(pin_id)]
        return self._enqueue(pin_id, lambda cid: f"C:{cid}:DATA DELETE USERINFO PIN={_clean_field(pin_id, 24)}")

    def _delete_pending_for(self, pin_id: str) -> bool:
        """Caller holds _lock."""
        return any(c.get("pin_id") == pin_id and " DELETE " in c["raw"] for c in self.queue)

    # ---- delivery & ACK -----------------------------------------------------
    def _requeue_timed_out(self):
        """Move un-ACKed inflight commands back to the front of the queue. Caller holds _lock."""
        now = time.time()
        stale = [c for c in self.inflight.values() if now - c.get("sent_at", 0) >= self.ack_timeout_sec]
        for c in sorted(stale, key=lambda c: c["id"], reverse=True):
            del self.inflight[str(c["id"])]
            if " DELETE " not in c["raw"] and self._delete_pending_for(c.get("pin_id")):
                continue
            if c.get("attempts", 0) >= self.max_attempts:
                self._fail(c, "No ACK from device")
            else:
                self.queue.insert(0, c)

    def _fail(self, cmd: dict, reason: str):
        """Caller holds _lock."""
        self.failed.append({"id": cmd["id"], "pin_id": cmd.get("pin_id"), "cmd": cmd["raw"][:80],
                            "reason": reason, "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
        self.failed = self.failed[-50:]

    def pop_pending_commands(self, max_cmds: int = 4) -> str:
        with self._lock:
            self._requeue_timed_out()
            if not self.queue:
                self._save()
                return "OK"
            batch = self.queue[:max_cmds]
            self.queue = self.queue[max_cmds:]
            now = time.time()
            for c in batch:
                c["attempts"] = int(c.get("attempts", 0)) + 1
                c["sent_at"] = now
                self.inflight[str(c["id"])] = c
            self._save()
            return "\n".join(c["raw"] for c in batch) + "\n"

    def handle_devicecmd(self, body_text: str):
        """Process ACK lines like 'ID=123&Return=0&CMD=DATA'."""
        with self._lock:
            for line in body_text.splitlines():
                line = line.strip()
                if "ID=" not in line:
                    continue
                fields = {k: v[0] for k, v in parse_qs(line).items() if v}
                cmd = self.inflight.pop(str(fields.get("ID", "")).strip(), None)
                if cmd is None:
                    continue
                ret = str(fields.get("Return", "0")).strip()
                if ret in ("0", ""):
                    continue  # success: command done
                if " DELETE " not in cmd["raw"] and self._delete_pending_for(cmd.get("pin_id")):
                    continue  # user is being deleted anyway: do not retry the create/update
                if cmd.get("attempts", 0) >= self.max_attempts:
                    self._fail(cmd, f"Device returned {ret}")
                else:
                    cmd["sent_at"] = 0
                    self.queue.append(cmd)  # retry later
            self._save()
