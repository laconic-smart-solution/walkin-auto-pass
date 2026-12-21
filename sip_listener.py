"""Lightweight SIP UDP (Port 5060) listener for SenseFace 3A Call Button."""
import secrets
import socket
import threading
import time


class SIPCallListener:
    """Listens on UDP 5060 for SIP INVITE packets from the SenseFace 3A doorbell.

    Call flow: INVITE -> 180 Ringing (device plays ringback) -> after ring_sec a final
    480 Temporarily Unavailable, so the device ends the call cleanly instead of retransmitting
    until it times out. The reception is alerted through the dashboard / alert channels.
    Retransmitted INVITEs for the same call get the same answer; CANCEL is answered with
    200 OK + 487; OPTIONS / REGISTER get 200 OK.
    """

    def __init__(self, alert_dispatcher, snapshot_fn, port: int = 5060, ring_sec: float = 5.0):
        self.alerts = alert_dispatcher
        self.snapshot_fn = snapshot_fn
        self.port = port
        self.ring_sec = max(0.0, float(ring_sec))
        self._stop = threading.Event()
        self._sock = None
        self._send_lock = threading.Lock()
        self._calls: dict[str, dict] = {}  # Call-ID -> {"tag", "final", "ts"}
        self._calls_lock = threading.Lock()
        self.running = False
        self.error = ""
        self._last_ring_ts = 0.0

    def start(self):
        threading.Thread(target=self._listen, daemon=True).start()

    def stop(self):
        self._stop.set()

    # ---- socket loop ----------------------------------------------------------
    def _send(self, text: str, addr):
        if not text or self._sock is None:
            return
        try:
            with self._send_lock:
                self._sock.sendto(text.encode("utf-8"), addr)
        except OSError:
            pass

    def _listen(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(2.0)
        try:
            sock.bind(("0.0.0.0", self.port))
            self._sock = sock
            self.running = True
            self.error = ""
        except Exception as exc:
            self.running = False
            self.error = str(exc)
            return

        while not self._stop.is_set():
            try:
                data, addr = sock.recvfrom(8192)
            except socket.timeout:
                self._expire_calls()
                continue
            except Exception:
                break
            try:
                self._handle(data.decode("utf-8", errors="ignore"), addr)
            except Exception:
                pass
        self.running = False
        sock.close()

    def _expire_calls(self):
        cutoff = time.time() - 120
        with self._calls_lock:
            for cid in [c for c, st in self._calls.items() if st["ts"] < cutoff]:
                del self._calls[cid]

    # ---- message handling -----------------------------------------------------
    def _handle(self, text: str, addr):
        first_line = text.splitlines()[0] if text else ""
        method = first_line.split(" ", 1)[0].upper() if first_line else ""
        if method == "INVITE":
            self._on_invite(text, addr)
        elif method == "CANCEL":
            self._on_cancel(text, addr)
        elif method in ("REGISTER", "OPTIONS", "BYE"):
            self._send(self._response(text, 200, "OK"), addr)
        # ACK needs no answer.

    def _on_invite(self, text: str, addr):
        h = self._extract_headers(text)
        call_id = h.get("call-id", "")
        if not call_id:
            return
        with self._calls_lock:
            call = self._calls.get(call_id)
            is_new = call is None
            if is_new:
                call = {"tag": secrets.token_hex(4), "final": None, "ts": time.time()}
                self._calls[call_id] = call
        if not is_new:
            # Retransmission: repeat our latest answer, no new alert.
            if call["final"]:
                self._send(call["final"], addr)
            else:
                self._send(self._response(text, 180, "Ringing", call["tag"]), addr)
            return

        self._send(self._response(text, 180, "Ringing", call["tag"]), addr)
        final = self._response(text, 480, "Temporarily Unavailable", call["tag"])

        def _finish():
            if self._stop.wait(self.ring_sec):
                return
            with self._calls_lock:
                current = self._calls.get(call_id)
                if current is None or current["final"]:
                    return  # cancelled meanwhile
                current["final"] = final
            self._send(final, addr)

        threading.Thread(target=_finish, daemon=True).start()

        now = time.time()
        if now - self._last_ring_ts >= 10:
            self._last_ring_ts = now
            self.alerts.trigger(
                title="Doorbell Call from SenseFace 3A",
                message=f"Guest pressed the Call Button on SenseFace 3A ({addr[0]}).",
                snapshot_bytes=self.snapshot_fn(),
                source="SIP Doorbell",
            )

    def _on_cancel(self, text: str, addr):
        self._send(self._response(text, 200, "OK"), addr)
        h = self._extract_headers(text)
        call_id = h.get("call-id", "")
        with self._calls_lock:
            call = self._calls.get(call_id)
            if call is None or call["final"]:
                return
            # 487 answers the original INVITE: same CSeq number, method INVITE.
            cseq_num = h.get("cseq", "1").split(" ", 1)[0]
            call["final"] = self._response(text, 487, "Request Terminated", call["tag"],
                                           cseq_override=f"{cseq_num} INVITE")
            final = call["final"]
        self._send(final, addr)

    # ---- helpers --------------------------------------------------------------
    def _extract_headers(self, sip_msg: str) -> dict:
        hdrs = {}
        compact = {"v": "via", "f": "from", "t": "to", "i": "call-id"}
        for line in sip_msg.split("\r\n\r\n", 1)[0].splitlines()[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                key = k.strip().lower()
                key = compact.get(key, key)
                if key == "via" and key in hdrs:
                    hdrs[key] += "\r\nVia: " + v.strip()  # keep every Via, in order
                else:
                    hdrs.setdefault(key, v.strip())
        return hdrs

    def _response(self, sip_msg: str, code: int, reason: str, to_tag: str = "", cseq_override: str = "") -> str:
        h = self._extract_headers(sip_msg)
        if not all(k in h for k in ("via", "from", "to", "call-id", "cseq")):
            return ""
        to_hdr = h["to"]
        if to_tag and ";tag=" not in to_hdr.lower():
            to_hdr = f"{to_hdr};tag={to_tag}"
        return (
            f"SIP/2.0 {code} {reason}\r\n"
            f"Via: {h['via']}\r\n"
            f"From: {h['from']}\r\n"
            f"To: {to_hdr}\r\n"
            f"Call-ID: {h['call-id']}\r\n"
            f"CSeq: {cseq_override or h['cseq']}\r\n"
            "Server: PMS-Walkin-AutoPass\r\n"
            "Content-Length: 0\r\n\r\n"
        )
