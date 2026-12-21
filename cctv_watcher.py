"""Entrance CCTV RTSP watcher with waiting-guest detection."""
import socket
import threading
import time
from datetime import datetime
import cv2
import numpy as np


PROCESS_MAX_WIDTH = 1280


def probe_onvif_ports(ip: str) -> dict:
    """Check which RTSP / ONVIF ports are open on SenseFace 3A and test common RTSP paths."""
    open_ports = []
    for port in (554, 8554, 80, 8000, 8080):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.8)
        if s.connect_ex((ip, port)) == 0:
            open_ports.append(port)
        s.close()

    found_url = ""
    rtsp_ports = [p for p in open_ports if p in (554, 8554)]
    paths = ["/live/ch0", "/h264", "/ch0_0.264", "/stream1", "/Streaming/Channels/101"]
    creds = ["", "admin:123456@", "admin:admin@", "admin:admin123@"]
    for rp in rtsp_ports:
        for cr in creds:
            for path in paths:
                url = f"rtsp://{cr}{ip}:{rp}{path}"
                cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
                if cap.isOpened():
                    ok, _ = cap.read()
                    cap.release()
                    if ok:
                        found_url = url
                        break
                cap.release()
            if found_url:
                break
        if found_url:
            break
    return {"ip": ip, "open_ports": open_ports, "found_rtsp": found_url}


class CCTVWatcher:
    """Monitors Entrance CCTV RTSP stream for guests waiting outside."""

    def __init__(self, cctv_cfg: dict, senseface_client, alert_dispatcher):
        self.cfg = cctv_cfg
        self.senseface = senseface_client
        self.alerts = alert_dispatcher

        self._stop = threading.Event()
        self._reconnect = threading.Event()
        self._lock = threading.Lock()
        self._hog = None
        self._bg = cv2.createBackgroundSubtractorMOG2(history=120, varThreshold=45, detectShadows=False)
        self._reset_model = False

        self.latest_jpeg: bytes | None = None
        self.status = {
            "connected": False,
            "camera_name": self.cfg.get("name", "Entrance CCTV"),
            "active_source": self.cfg.get("active_source", "cctv4"),
            "rtsp_url": self.cfg.get("rtsp_url", ""),
            "error": "Starting...",
            "person_present": False,
            "dwell_seconds": 0.0,
            "last_frame_at": "",
            "last_alert_at": "",
        }
        self._present_since: float | None = None
        self._last_seen_ts: float = 0.0
        self._last_alert_ts: float = 0.0

    def start(self):
        t = threading.Thread(target=self._run_loop, daemon=True)
        t.start()

    def stop(self):
        self._stop.set()

    def switch_source(self, source_key: str, rtsp_url: str, name: str, flip_180: bool, roi: list[float]):
        """Switch active RTSP camera source at runtime."""
        with self._lock:
            self.cfg["active_source"] = source_key
            self.cfg["rtsp_url"] = rtsp_url
            self.cfg["name"] = name
            self.cfg["flip_180"] = flip_180
            self.cfg["entrance_roi"] = roi
            self.status["active_source"] = source_key
            self.status["camera_name"] = name
            self.status["rtsp_url"] = rtsp_url
            self.status["connected"] = False
            self.status["error"] = f"Switching to {name}..."
            self.latest_jpeg = None
            # The frame loop owns the background model and dwell state; ask it to reset them
            # on its next (re)connect instead of swapping them under its feet (race condition).
            self._reset_model = True
        self._reconnect.set()

    def get_status(self) -> dict:
        with self._lock:
            return dict(self.status)

    def get_latest_jpeg(self) -> bytes | None:
        with self._lock:
            return self.latest_jpeg

    def _update_status(self, **kwargs):
        with self._lock:
            self.status.update(kwargs)

    def _detect_person_in_roi(self, roi_bgr: np.ndarray, bg) -> bool:
        """Detect a close-up person at the doorstep while ignoring far corridor passersby."""
        fg = bg.apply(roi_bgr, learningRate=0.01)
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        fg = cv2.morphologyEx(fg, cv2.MORPH_OPEN, kernel)
        fg = cv2.dilate(fg, kernel, iterations=2)

        contours, _ = cv2.findContours(fg, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        rh, rw = roi_bgr.shape[:2]
        roi_area = max(1, rh * rw)
        min_box_area = roi_area * float(self.cfg.get("min_person_area_ratio", 0.08))
        min_box_h = rh * float(self.cfg.get("min_person_height_ratio", 0.28))

        for cnt in contours:
            x, y, w, h = cv2.boundingRect(cnt)
            if (w * h) >= min_box_area and h >= min_box_h:
                return True
        return False

    def _run_loop(self):
        bg = self._bg
        while not self._stop.is_set():
            self._reconnect.clear()
            with self._lock:  # consistent snapshot of the source settings for this connection
                rtsp_url = self.cfg.get("rtsp_url", "")
                wait_threshold = float(self.cfg.get("wait_threshold_sec", 15))
                cooldown = float(self.cfg.get("alert_cooldown_sec", 60))
                flip_180 = bool(self.cfg.get("flip_180", False))
                roi_cfg = list(self.cfg.get("entrance_roi", [0.02, 0.05, 0.28, 0.48]))
                reset = self._reset_model
                self._reset_model = False
            if reset:
                bg = cv2.createBackgroundSubtractorMOG2(history=120, varThreshold=45, detectShadows=False)
                self._present_since = None

            cap = cv2.VideoCapture(rtsp_url, cv2.CAP_FFMPEG)
            if not cap.isOpened():
                self._update_status(
                    connected=False,
                    error=f"Cannot open RTSP stream ({rtsp_url.split('@')[-1]})",
                    person_present=False,
                    dwell_seconds=0.0,
                )
                self._reconnect.wait(5)
                continue

            self._update_status(connected=True, error="")
            last_process = 0.0

            while not self._stop.is_set() and not self._reconnect.is_set():
                # grab() keeps the stream drained without converting every frame to BGR;
                # only the frames we analyse (2 per second) are retrieved. On the 4K HEVC
                # entrance camera this cut CPU from ~137% to ~55% of one core in UAT.
                if not cap.grab():
                    self._update_status(connected=False, error="Stream frame read failed; reconnecting...")
                    break

                now = time.time()
                if now - last_process < 0.5:
                    continue
                last_process = now
                ok, frame = cap.retrieve()
                if not ok or frame is None:
                    continue

                # Analyse at most 1280 px wide: ROI / size thresholds are ratios, so the result
                # is the same, but background subtraction on a 4K frame is wasted work and memory.
                if frame.shape[1] > PROCESS_MAX_WIDTH:
                    s = PROCESS_MAX_WIDTH / float(frame.shape[1])
                    frame = cv2.resize(frame, (PROCESS_MAX_WIDTH, int(frame.shape[0] * s)), interpolation=cv2.INTER_AREA)

                if flip_180:
                    frame = cv2.rotate(frame, cv2.ROTATE_180)

                fh, fw = frame.shape[:2]
                rx1, ry1, rx2, ry2 = roi_cfg
                x1, y1 = max(0, int(rx1 * fw)), max(0, int(ry1 * fh))
                x2, y2 = min(fw, int(rx2 * fw)), min(fh, int(ry2 * fh))
                roi = frame[y1:y2, x1:x2]

                present = self._detect_person_in_roi(roi, bg) if roi.size > 0 else False
                if present:
                    self._last_seen_ts = now
                    if self._present_since is None:
                        self._present_since = now
                    dwell = now - self._present_since
                elif self._present_since is not None and (now - self._last_seen_ts) < 2.5:
                    dwell = now - self._present_since
                else:
                    self._present_since = None
                    dwell = 0.0

                # Draw ROI & dwell status overlay for live dashboard
                vis = frame.copy()
                color = (0, 0, 255) if dwell >= wait_threshold else ((0, 180, 255) if present else (0, 210, 90))
                cv2.rectangle(vis, (x1, y1), (x2, y2), color, 3)
                label = f"ENTRANCE ZONE | Wait: {dwell:.0f}s / {wait_threshold:.0f}s" if present else "ENTRANCE ZONE | Clear"
                cv2.putText(vis, label, (x1, max(28, y1 - 10)), cv2.FONT_HERSHEY_SIMPLEX, 0.7, color, 2)
                live_ts = datetime.now().strftime("LIVE %Y-%m-%d %H:%M:%S")
                cv2.putText(vis, live_ts, (max(10, fw - 380), 32), cv2.FONT_HERSHEY_SIMPLEX, 0.75, (255, 255, 255), 2)

                # Resize for fast dashboard streaming
                scale = 960.0 / max(1, fw)
                vis_small = cv2.resize(vis, (int(fw * scale), int(fh * scale)))
                ok_jpg, buf = cv2.imencode(".jpg", vis_small, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
                if ok_jpg:
                    with self._lock:
                        self.latest_jpeg = buf.tobytes()

                self._update_status(
                    connected=True,
                    error="",
                    person_present=present,
                    dwell_seconds=round(dwell, 1),
                    last_frame_at=datetime.now().strftime("%H:%M:%S"),
                )

                # Trigger alert if dwelling exceeds threshold and door didn't just open
                if present and dwell >= wait_threshold and (now - self._last_alert_ts) >= cooldown:
                    since_access = self.senseface.seconds_since_last_access()
                    if since_access is not None and since_access < 30:
                        continue
                    self._last_alert_ts = now
                    snap_bytes = buf.tobytes() if ok_jpg else None
                    self._update_status(last_alert_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
                    self.alerts.trigger(
                        title="Guest Waiting at Entrance",
                        message=f"Someone has been waiting outside the entrance for {dwell:.0f}s without door unlock.",
                        snapshot_bytes=snap_bytes,
                        source="Entrance CCTV AI",
                    )

            cap.release()
            time.sleep(3)
