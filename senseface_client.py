"""ZKTeco SenseFace 3A client wrapper using pyzk (Port 4370)."""
import secrets
import threading
import time
from datetime import datetime
from zk import ZK, const


class SenseFaceClient:
    """Thread-safe wrapper for ZKTeco SenseFace 3A access control."""

    STATUS_MAP = {0: "PIN", 1: "Finger", 2: "Card", 3: "PIN", 4: "Card", 15: "Face", 16: "Palm"}

    def __init__(self, ip: str, port: int = 4370, comm_key: int = 0, timeout: int = 5):
        self.ip = ip
        self.port = port
        self.comm_key = comm_key
        self.timeout = timeout
        # The SenseFace accepts parallel connections (verified in UAT), so the jobs use separate locks:
        #   _poll_lock   - status poll (may spend ~50 s downloading the attendance log)
        #   _lock        - user create / delete, clock sync
        #   _unlock_lock - door unlock
        # A long attendance download therefore never delays a Day Pass or a door unlock.
        self._poll_lock = threading.Lock()
        self._lock = threading.Lock()
        self._unlock_lock = threading.Lock()
        self._state_lock = threading.Lock()
        # Incremental poll caches: only re-read users / attendance when the device counters change.
        self._cached_users_count = -1
        self._cached_records_count = -1
        self._users_cache: list[dict] = []   # [{"uid", "user_id", "name"}]
        self._user_map: dict[str, str] = {}
        # Attendance download is slow (10k+ records ~40-50 s): at most once per this many seconds.
        # Realtime events come from ADMS ATTLOG push when the device is configured for it.
        self.attendance_min_interval_sec = 60
        self._last_attendance_fetch = 0.0
        self._recent: list[dict] = []
        # Clock handling: device_time - pc_time (seconds), and PC time of the latest new access event.
        self.clock_offset_sec: float | None = None
        self._last_access_pc_ts: float | None = None
        self._latest_event_key: str | None = None
        self.last_status = {
            "online": False,
            "error": "",
            "ip": ip,
            "device_name": "",
            "serial": "",
            "device_time": "",
            "users_count": 0,
            "latest_event": None,
            "recent_events": [],
            "checked_at": "",
        }

    def _connect(self, timeout: int | None = None):
        timeout = timeout or self.timeout
        try:
            zk = ZK(
                self.ip,
                port=self.port,
                timeout=timeout,
                password=self.comm_key,
                force_udp=False,
                ommit_ping=True,
            )
            return zk.connect()
        except Exception:
            zk = ZK(
                self.ip,
                port=self.port,
                timeout=timeout,
                password=self.comm_key,
                force_udp=True,
                ommit_ping=True,
            )
            return zk.connect()

    def refresh_status(self, max_events: int = 50) -> dict:
        """Poll SenseFace 3A for device info and recent access events.

        Incremental: the full user list / attendance log is only downloaded when the device's
        user or record counter changed since the last poll, so a quiet poll is a few small packets.
        """
        with self._poll_lock:
            conn = None
            try:
                conn = self._connect()
                pc_before = time.time()
                dev_dt = conn.get_time()
                pc_after = time.time()
                offset = None
                if isinstance(dev_dt, datetime):
                    offset = dev_dt.timestamp() - (pc_before + pc_after) / 2.0
                dev_name = self.last_status.get("device_name") or str(conn.get_device_name() or "SenseFace 3A")
                serial = self.last_status.get("serial") or str(conn.get_serialnumber() or "")

                try:
                    users_count = len(self._users_snapshot(conn))
                except Exception:
                    users_count = max(0, self._cached_users_count)
                records_count = int(getattr(conn, "records", 0) or 0)

                if (records_count != self._cached_records_count
                        and time.time() - self._last_attendance_fetch >= self.attendance_min_interval_sec):
                    self._last_attendance_fetch = time.time()
                    try:
                        atts = conn.get_attendance() or []
                        atts.sort(key=lambda a: a.timestamp, reverse=True)
                        self._recent = [{
                            "timestamp": a.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
                            "user_id": str(a.user_id),
                            "method": self.STATUS_MAP.get(a.status, f"Type({a.status})"),
                        } for a in atts[:max_events]]
                        self._cached_records_count = records_count
                    except Exception:
                        pass

                recent = [dict(e, name=self._user_map.get(e["user_id"], f"User {e['user_id']}")) for e in self._recent]
                with self._state_lock:
                    self.clock_offset_sec = offset
                    if recent:
                        self._note_event(recent[0], offset)
                    self.last_status = {
                        "online": True,
                        "error": "",
                        "ip": self.ip,
                        "device_name": dev_name,
                        "serial": serial,
                        "device_time": dev_dt.strftime("%Y-%m-%d %H:%M:%S") if isinstance(dev_dt, datetime) else str(dev_dt or ""),
                        "clock_offset_sec": round(offset, 1) if offset is not None else None,
                        "users_count": users_count,
                        "latest_event": recent[0] if recent else None,
                        "recent_events": recent,
                        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    }
            except Exception as exc:
                with self._state_lock:
                    self.last_status["online"] = False
                    self.last_status["ip"] = self.ip
                    self.last_status["error"] = str(exc)
                    self.last_status["checked_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            finally:
                if conn:
                    try:
                        conn.disconnect()
                    except Exception:
                        pass
            with self._state_lock:
                return dict(self.last_status)

    def _users_snapshot(self, conn) -> list[dict]:
        """Device user list. Uses the cache when the device's user counter still matches it
        (read_sizes ~2 s) instead of downloading every user again (get_users ~7 s)."""
        conn.read_sizes()
        count = int(getattr(conn, "users", 0) or 0)
        with self._state_lock:
            if count == self._cached_users_count and (self._users_cache or count == 0):
                return list(self._users_cache)
        users = conn.get_users() or []
        cache = [{"uid": u.uid, "user_id": str(u.user_id), "name": (u.name or "").strip()} for u in users]
        with self._state_lock:
            self._users_cache = cache
            self._user_map = {u["user_id"]: u["name"] for u in cache}
            self._cached_users_count = len(cache)
        return list(cache)

    def _cache_add_user(self, uid: int, user_id: str, name: str):
        with self._state_lock:
            self._users_cache.append({"uid": uid, "user_id": str(user_id), "name": name})
            self._user_map[str(user_id)] = name
            self._cached_users_count = len(self._users_cache)

    def _cache_remove_user(self, user_id: str):
        with self._state_lock:
            self._users_cache = [u for u in self._users_cache if u["user_id"] != str(user_id)]
            self._user_map.pop(str(user_id), None)
            self._cached_users_count = len(self._users_cache)

    def _note_event(self, event: dict, offset: float | None):
        """Remember when (in PC time) the latest access event happened. Caller holds _state_lock."""
        key = f"{event.get('timestamp')}|{event.get('user_id')}"
        if key == self._latest_event_key:
            return
        self._latest_event_key = key
        try:
            dev_ts = datetime.strptime(event["timestamp"], "%Y-%m-%d %H:%M:%S").timestamp()
        except Exception:
            return
        # Convert device clock to PC clock, so a wrong device clock cannot fake "door just opened".
        pc_ts = dev_ts - (offset or 0.0)
        self._last_access_pc_ts = min(pc_ts, time.time())

    def record_push_event(self, user_id: str, timestamp: str, method: str = ""):
        """Record a realtime access event pushed by the device over ADMS (ATTLOG)."""
        event = {
            "timestamp": timestamp,
            "user_id": str(user_id),
            "name": self._user_map.get(str(user_id), f"User {user_id}"),
            "method": method,
        }
        with self._state_lock:
            self._note_event(event, self.clock_offset_sec)
            events = [event] + [e for e in self.last_status.get("recent_events", [])
                                if not (e.get("timestamp") == timestamp and e.get("user_id") == str(user_id))]
            self.last_status["recent_events"] = events[:50]
            self.last_status["latest_event"] = events[0]

    def note_remote_unlock(self):
        """A successful remote unlock counts as door access, so the CCTV watcher does not
        alert 'waiting without door unlock' right after staff opened the door."""
        with self._state_lock:
            self._last_access_pc_ts = time.time()

    def get_status(self) -> dict:
        with self._state_lock:
            return dict(self.last_status)

    def seconds_since_last_access(self) -> float | None:
        """Seconds (PC clock) since the latest access event, or None if none seen yet."""
        with self._state_lock:
            ts = self._last_access_pc_ts
        return None if ts is None else max(0.0, time.time() - ts)

    def sync_time(self) -> tuple[bool, str]:
        """Sync SenseFace 3A device clock to current local PC time."""
        with self._lock:
            conn = None
            try:
                conn = self._connect()
                now = datetime.now()
                conn.set_time(now)
                with self._state_lock:
                    self.last_status["device_time"] = now.strftime("%Y-%m-%d %H:%M:%S")
                    self.last_status["clock_offset_sec"] = 0.0
                    self.clock_offset_sec = 0.0
                return True, f"Clock synced to {now.strftime('%Y-%m-%d %H:%M:%S')}"
            except Exception as exc:
                return False, f"Clock sync failed: {exc}"
            finally:
                if conn:
                    try:
                        conn.disconnect()
                    except Exception:
                        pass

    def unlock_door(self, duration_sec: int = 3) -> tuple[bool, str]:
        """Trigger remote door relay unlock on SenseFace 3A.

        Uses its own lock (not the poll lock), so it is never delayed by a running status poll."""
        duration_sec = max(1, min(15, int(duration_sec)))
        # Normal timeout: on this device every command takes ~2 s, so a short timeout would fail.
        ok, msg = self._unlock_once(duration_sec)
        if ok:
            return ok, msg
        # Some ZKTeco firmware accepts only one connection at a time. If the fast path failed
        # because a status poll holds the device, wait for that poll to finish and try again.
        with self._poll_lock:
            return self._unlock_once(duration_sec)

    def _unlock_once(self, duration_sec: int, timeout: int | None = None) -> tuple[bool, str]:
        with self._unlock_lock:
            conn = None
            try:
                conn = self._connect(timeout)
                conn.unlock(time=duration_sec)
                return True, f"Door unlocked for {duration_sec}s"
            except Exception as exc:
                return False, f"Unlock failed: {exc}"
            finally:
                if conn:
                    try:
                        conn.disconnect()
                    except Exception:
                        pass

    @staticmethod
    def _next_free_uid(existing: list[dict]) -> int:
        """Lowest unused internal uid (1-based), like the device's own user enrollment."""
        used = {int(u["uid"]) for u in existing if str(u.get("uid", "")).isdigit() or isinstance(u.get("uid"), int)}
        uid = 1
        while uid in used:
            uid += 1
        if uid > 65000:
            raise RuntimeError("No free user slot on device")
        return uid

    def create_day_pass_pin(self, guest_name: str, pin: str | None = None) -> tuple[bool, dict]:
        """Create a temporary Day Pass user with a 6-digit PIN on SenseFace 3A."""
        pin_code = pin or f"{100000 + secrets.randbelow(900000)}"
        clean_name = (guest_name or "WalkIn Guest").strip()[:20]

        with self._lock:
            conn = None
            try:
                conn = self._connect()
                existing = self._users_snapshot(conn)
                uid_num = self._next_free_uid(existing)
                # Keypad ID the guest types: random 9000-19999, unique among device user IDs.
                used_ids = {u["user_id"] for u in existing}
                user_id_str = str(9000 + secrets.randbelow(11000))
                while user_id_str in used_ids:
                    user_id_str = str(9000 + secrets.randbelow(11000))

                # Same record shape as users made on the device itself (verified on SenseFace 3A):
                # a small internal uid and the default (empty) group. A large uid (9000+) or
                # group "1" made the PIN fail at the keypad.
                conn.set_user(
                    uid=uid_num,
                    name=clean_name,
                    privilege=const.USER_DEFAULT,
                    password=pin_code,
                    group_id="",
                    user_id=user_id_str,
                )
                self._cache_add_user(uid_num, user_id_str, clean_name)
                return True, {
                    "uid": uid_num,
                    "user_id": user_id_str,
                    "name": clean_name,
                    "pin": pin_code,
                    "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                }
            except Exception as exc:
                return False, {
                    "error": str(exc),
                    "name": clean_name,
                    "pin": pin_code,
                }
            finally:
                if conn:
                    try:
                        conn.disconnect()
                    except Exception:
                        pass

    def delete_user_by_user_id(self, user_id: str, expected_name: str = "") -> tuple[str, str]:
        """Remove a Day Pass user by its keypad ID (user_id).

        Returns (status, message) with status one of:
          "deleted"  - user found and deleted
          "absent"   - no user with this ID on the device (nothing to do)
          "mismatch" - the ID now belongs to a differently named user; NOT deleted
          "error"    - device unreachable or delete failed; caller should retry later
        """
        with self._lock:
            conn = None
            try:
                conn = self._connect()
                users = self._users_snapshot(conn)
                match = next((u for u in users if u["user_id"] == str(user_id)), None)
                if match is None:
                    return "absent", f"ID {user_id} is not on the device"
                dev_name = match["name"][:20]
                if expected_name and dev_name and dev_name != expected_name.strip()[:20]:
                    return "mismatch", f"ID {user_id} now belongs to '{dev_name}'; not deleted"
                conn.delete_user(uid=match["uid"])
                self._cache_remove_user(str(user_id))
                return "deleted", f"Deleted ID {user_id}"
            except Exception as exc:
                return "error", f"Delete failed: {exc}"
            finally:
                if conn:
                    try:
                        conn.disconnect()
                    except Exception:
                        pass

    def delete_user(self, uid: int) -> tuple[bool, str]:
        """Remove a temporary Day Pass user from SenseFace 3A."""
        with self._lock:
            conn = None
            try:
                conn = self._connect()
                conn.delete_user(uid=uid)
                return True, f"Deleted UID {uid}"
            except Exception as exc:
                return False, f"Delete failed: {exc}"
            finally:
                if conn:
                    try:
                        conn.disconnect()
                    except Exception:
                        pass
