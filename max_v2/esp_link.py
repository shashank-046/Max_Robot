"""
esp_link.py - the Pi's only door to the ESP32 (protocol: docs/PROTOCOL.md).

    link = EspLink(on_event=print)
    link.call("selftest")                       # -> dict, never raises
    link.execute_move("move", dir="forward", m=1.0)   # blocks until the move ends
    link.stop()                                 # always tried, retried, never blocked

Transport rules
---------------
* HTTP first (timeout HTTP_TIMEOUT_S).
* Any single HTTP failure: the SAME call is retried over USB serial right away
  (if a serial port exists). This keeps the 500 ms move pings inside the
  ESP32's 1.5 s link timeout even while HTTP hiccups.
* After HTTP_FAILS_BEFORE_SERIAL failures in a row, serial becomes the
  primary transport; HTTP is probed again every HTTP_RETRY_INTERVAL_S and
  becomes primary again on the first success.
* move/turn are never sent twice blindly: if an HTTP request timed out after
  it may have reached the ESP32, the link asks for `status` instead and
  reports the move as running if it is.
* Nothing here raises into the caller. Failures come back as
  {"ok": False, "cmd": ..., "error": ..., "detail": ...}.

Pi-side error codes (in addition to the firmware's list in PROTOCOL.md):
    unreachable   neither transport answered
    busy          (also) a move is already running from this Pi
    link_error    unexpected bug inside this module (logged with traceback)
"""

from __future__ import annotations

import glob
import json
import logging
import threading
import time
from collections import deque
from typing import Callable, Optional

import requests
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError

try:
    import serial                    # pyserial
except ImportError:                  # the link still works over HTTP without it
    serial = None

import config

log = logging.getLogger("esp_link")

NON_IDEMPOTENT = {"move", "turn"}
MOVE_REASONS = {"done", "obstacle", "tilt", "link_lost", "wifi_lost", "stopped",
                "sensor_fault"}
EventCallback = Callable[[dict], None]


# ============================================================
# helpers
# ============================================================

def find_serial_port(configured: str = "") -> Optional[str]:
    """The ESP32's USB serial port: the configured one, else the first found."""
    if configured:
        return configured
    for pattern in ("/dev/serial/by-id/*", "/dev/ttyUSB*", "/dev/ttyACM*"):
        found = sorted(glob.glob(pattern))
        if found:
            return found[0]
    return None


def _fmt(value) -> str:
    """Format an argument value for the wire (no spaces, bools as 0/1)."""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, float):
        return f"{value:.3f}".rstrip("0").rstrip(".")
    return str(value).replace(" ", "_")


def _fail(cmd: str, error: str, detail: str = "", **extra) -> dict:
    reply = {"ok": False, "cmd": cmd, "error": error}
    if detail:
        reply["detail"] = detail
    reply.update(extra)
    return reply


def _request_never_sent(exc: Exception) -> bool:
    """True if `exc` proves the HTTP request never reached the ESP32."""
    if isinstance(exc, requests.ConnectTimeout):
        return True
    if isinstance(exc, requests.ConnectionError):
        reason = getattr(exc.args[0], "reason", None) if exc.args else None
        return isinstance(reason, (NewConnectionError, ConnectTimeoutError))
    return False


# ============================================================
# HTTP transport
# ============================================================

class HttpTransport:
    def __init__(self, base_url: str, timeout: float):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._local = threading.local()          # one Session per thread

    def _session(self) -> requests.Session:
        s = getattr(self._local, "session", None)
        if s is None:
            s = self._local.session = requests.Session()
        return s

    def request(self, cmd: str, args: dict) -> tuple[Optional[dict], bool]:
        """Return (reply or None, maybe_delivered)."""
        params = {"cmd": cmd, **{k: _fmt(v) for k, v in args.items()}}
        try:
            r = self._session().get(f"{self.base_url}/api", params=params,
                                    timeout=self.timeout)
            r.raise_for_status()
            reply = r.json()
            if not isinstance(reply, dict):
                raise ValueError("reply is not a JSON object")
            return reply, True
        except Exception as exc:                 # noqa: BLE001 - never raise
            sent = not _request_never_sent(exc)
            log.debug("HTTP %s failed (%s): %s", cmd, type(exc).__name__, exc)
            self._local.session = None           # drop a possibly broken socket
            return None, sent


# ============================================================
# Serial transport
# ============================================================

class SerialTransport:
    """Line protocol over USB serial with a background reader thread.

    Replies (#{...}) are matched to requests by `rid`. #EVENT lines go to
    `on_event`, #BOOT lines to `on_boot`. Everything else is log chatter.
    """

    def __init__(self, port: str, baud: int, timeout: float, boot_wait: float,
                 on_event: Callable[[dict], None], on_boot: Callable[[str], None]):
        self.port_cfg = port
        self.baud = baud
        self.timeout = timeout
        self.boot_wait = boot_wait
        self.on_event = on_event
        self.on_boot = on_boot

        self._ser = None
        self._open_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._cond = threading.Condition()
        self._waiting: set[int] = set()
        self._replies: dict[int, dict] = {}
        self._rid = 0
        self._quit = threading.Event()
        self._last_open_attempt = 0.0

    # ---- port management -------------------------------------------------
    def available(self) -> bool:
        return serial is not None and find_serial_port(self.port_cfg) is not None

    def is_open(self) -> bool:
        ser = self._ser
        return ser is not None and ser.is_open

    def _ensure_open(self) -> bool:
        with self._open_lock:
            if self.is_open():
                return True
            if serial is None or self._quit.is_set():
                return False
            # Don't hammer a missing/broken port on every call.
            now = time.monotonic()
            if now - self._last_open_attempt < 1.0:
                return False
            self._last_open_attempt = now
            port = find_serial_port(self.port_cfg)
            if port is None:
                return False
            try:
                ser = serial.Serial(port, self.baud, timeout=0.05, write_timeout=0.5)
            except (serial.SerialException, OSError) as exc:
                log.warning("Cannot open %s: %s (is your user in 'dialout'?)", port, exc)
                return False
            log.info("Serial: opened %s", port)
            if self.boot_wait > 0:
                time.sleep(self.boot_wait)       # DTR reset on open
            self._ser = ser
            threading.Thread(target=self._reader_loop, args=(ser,),
                             name="esp-serial-reader", daemon=True).start()
            return True

    def _close(self, ser=None) -> None:
        with self._open_lock:
            if ser is not None and ser is not self._ser:
                return                           # already replaced
            try:
                if self._ser is not None:
                    self._ser.close()
            except Exception:                    # noqa: BLE001
                pass
            self._ser = None

    def close(self) -> None:
        self._quit.set()
        self._close()

    # ---- reading -----------------------------------------------------------
    def _reader_loop(self, ser) -> None:
        buf = b""
        while not self._quit.is_set():
            try:
                chunk = ser.read(256)
            except Exception as exc:             # noqa: BLE001 - unplugged etc.
                if self._quit.is_set():
                    return                       # normal shutdown
                log.warning("Serial read failed: %s - will reopen", exc)
                self._close(ser)
                return
            if not chunk:
                if not ser.is_open:
                    return
                continue
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                self._handle_line(raw.decode("utf-8", "replace").strip())
            if len(buf) > 4096:                  # garbage without newlines
                buf = b""

    def _handle_line(self, text: str) -> None:
        if not text:
            return
        try:
            if text.startswith("#{"):
                obj = json.loads(text[1:])
                rid = obj.get("rid")
                with self._cond:
                    if rid in self._waiting:
                        self._replies[rid] = obj
                        self._cond.notify_all()
                    else:
                        log.debug("Serial: stale reply dropped: %s", text[:120])
            elif text.startswith("#EVENT "):
                self.on_event(json.loads(text[7:]))
            elif text.startswith("#BOOT"):
                self.on_boot(text)
            elif text.startswith("#"):
                log.info("ESP32: %s", text[1:])
            else:
                log.debug("ESP32 log: %s", text)
        except ValueError:
            log.warning("Serial: bad JSON line: %s", text[:120])
        except Exception:                        # noqa: BLE001 - callback bug
            log.exception("Serial: error handling line %r", text[:120])

    # ---- request -----------------------------------------------------------
    def request(self, cmd: str, args: dict) -> Optional[dict]:
        if not self._ensure_open():
            return None
        with self._cond:
            self._rid = self._rid % 65535 + 1
            rid = self._rid
            self._waiting.add(rid)
        line = cmd + "".join(f" {k}={_fmt(v)}" for k, v in args.items()) + f" rid={rid}\n"
        try:
            with self._write_lock:
                ser = self._ser
                if ser is None:
                    raise OSError("port closed")
                ser.write(line.encode("ascii", "replace"))
        except Exception as exc:                 # noqa: BLE001
            log.warning("Serial write failed: %s - will reopen", exc)
            with self._cond:
                self._waiting.discard(rid)
            self._close()
            return None

        deadline = time.monotonic() + self.timeout
        with self._cond:
            while rid not in self._replies:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._waiting.discard(rid)
                    log.debug("Serial %s: no reply", cmd)
                    return None
                self._cond.wait(remaining)
            self._waiting.discard(rid)
            return self._replies.pop(rid)


# ============================================================
# EspLink
# ============================================================

class EspLink:
    def __init__(self,
                 http_url: Optional[str] = config.ESP32_HTTP_URL,
                 serial_port: Optional[str] = config.ESP32_SERIAL_PORT,
                 on_event: Optional[EventCallback] = None,
                 on_boot: Optional[Callable[[str], None]] = None,
                 *,
                 http_timeout: float = config.HTTP_TIMEOUT_S,
                 serial_baud: int = config.SERIAL_BAUD,
                 serial_timeout: float = config.SERIAL_TIMEOUT_S,
                 serial_boot_wait: float = config.SERIAL_BOOT_WAIT_S,
                 fails_before_serial: int = config.HTTP_FAILS_BEFORE_SERIAL,
                 http_retry_interval: float = config.HTTP_RETRY_INTERVAL_S,
                 ping_interval: float = config.MOVE_PING_INTERVAL_S,
                 link_timeout: float = config.ESP32_LINK_TIMEOUT_S,
                 stop_retries: int = config.STOP_RETRIES):
        """http_url=None disables HTTP; serial_port=None disables serial
        ("" means auto-detect)."""
        self.on_event = on_event
        self.on_boot = on_boot
        self.http = HttpTransport(http_url, http_timeout) if http_url else None
        self.serial = (SerialTransport(serial_port, serial_baud, serial_timeout,
                                       serial_boot_wait, self._serial_event,
                                       self._serial_boot)
                       if serial_port is not None else None)
        self.fails_before_serial = fails_before_serial
        self.http_retry_interval = http_retry_interval
        self.ping_interval = ping_interval
        self.link_timeout = link_timeout
        self.stop_retries = stop_retries

        self._state_lock = threading.Lock()
        self._mode = "http" if self.http else "serial"
        self._http_fails = 0
        self._next_http_probe = 0.0
        self.last_transport: Optional[str] = None

        # events
        self._ev_lock = threading.Lock()
        self._boot_id: Optional[str] = None
        self._since = 0
        self._seen: deque[int] = deque(maxlen=128)

        # one move at a time from this Pi
        self._move_lock = threading.Lock()

    # ---- public: generic command -------------------------------------------
    @property
    def mode(self) -> str:
        """Current primary transport: 'http' or 'serial'."""
        return self._mode

    def call(self, cmd: str, **args) -> dict:
        """Send one command, return the JSON reply as a dict. Never raises."""
        try:
            return self._call(cmd, {k: v for k, v in args.items() if v is not None})
        except Exception as exc:                 # noqa: BLE001
            log.exception("EspLink.call(%s) crashed", cmd)
            return _fail(cmd, "link_error", str(exc))

    def start(self) -> bool:
        """Open the USB serial port now and keep it open. Call once at startup.

        Two reasons not to open it lazily on the first HTTP failure:
        * opening the port toggles DTR, which RESETS most ESP32 DevKits -
          doing that mid-move would reboot the robot;
        * #EVENT lines (e.g. wifi_lost, which can't come over HTTP) are only
          heard while the port is open.
        Returns True if serial is open (False is fine: HTTP-only).
        """
        if self.serial is None:
            return False
        return self.serial._ensure_open()

    def close(self) -> None:
        if self.serial:
            self.serial.close()

    # ---- transport selection -------------------------------------------------
    def _order(self) -> list[str]:
        with self._state_lock:
            if self.http is None:
                return ["serial"]
            if self.serial is None:
                return ["http"]
            if self._mode == "http":
                return ["http", "serial"]
            if time.monotonic() >= self._next_http_probe:
                return ["http", "serial"]        # periodic HTTP probe
            return ["serial", "http"]

    def _http_ok(self) -> None:
        with self._state_lock:
            self._http_fails = 0
            if self._mode != "http":
                log.warning("ESP32 link: HTTP works again - back to HTTP")
                self._mode = "http"

    def _http_failed(self) -> None:
        with self._state_lock:
            self._http_fails += 1
            now = time.monotonic()
            if self._mode == "http":
                if self._http_fails >= self.fails_before_serial and self.serial:
                    log.warning("ESP32 link: %d HTTP failures - switching to USB serial",
                                self._http_fails)
                    self._mode = "serial"
                    self._next_http_probe = now + self.http_retry_interval
            else:
                self._next_http_probe = now + self.http_retry_interval

    def _call(self, cmd: str, args: dict) -> dict:
        order = self._order()
        for i, name in enumerate(order):
            if name == "http":
                # On serial with no probe due, try HTTP only as a last resort.
                reply, maybe_sent = self.http.request(cmd, args)
                if reply is not None:
                    self._http_ok()
                    self.last_transport = "http"
                    return reply
                self._http_failed()
                if maybe_sent and cmd in NON_IDEMPOTENT:
                    return self._recover_move(cmd)
            else:
                reply = self.serial.request(cmd, args)
                if reply is not None:
                    self.last_transport = "serial"
                    return reply
        return _fail(cmd, "unreachable", f"no reply over {' or '.join(order)}")

    def _recover_move(self, cmd: str) -> dict:
        """An HTTP move/turn may have reached the ESP32. Ask instead of resending."""
        st = None
        if self.serial is not None:
            st = self.serial.request("status", {})
        if st is None and self.http is not None:
            st, _ = self.http.request("status", {})
        if st and st.get("ok") and st.get("moving"):
            log.info("ESP32 link: %s reply lost, but the move is running (id %s)",
                     cmd, st.get("move_id"))
            return {"ok": True, "cmd": cmd, "move_id": st.get("move_id"),
                    "action": st.get("action"), "planned_ms": None,
                    "remaining_ms": st.get("remaining_ms"), "recovered": True}
        return _fail(cmd, "unreachable",
                     "reply lost and the robot is not moving - not resent for safety")

    # ---- public: stop ------------------------------------------------------
    def stop(self) -> dict:
        """Stop the motors. Never waits for a running move; retried."""
        reply = _fail("stop", "unreachable")
        for attempt in range(max(1, self.stop_retries)):
            reply = self.call("stop")
            if reply.get("ok"):
                return reply
            time.sleep(0.05 * (attempt + 1))
        log.error("ESP32 link: stop not confirmed (the ESP32 link timeout "
                  "will still stop a timed move)")
        return reply

    # ---- public: moves -----------------------------------------------------
    def is_moving(self) -> bool:
        """True while execute_move() is running on this Pi."""
        return self._move_lock.locked()

    def execute_move(self, cmd: str, on_start: Optional[Callable[[dict], None]] = None,
                     **args) -> dict:
        """Run `move` or `turn`, keep the link alive and wait for the end.

        `on_start(reply)` is called as soon as the ESP32 accepted the move
        (reply has move_id, action, planned_ms) - used to animate the
        virtual robot.

        Returns e.g.
          {"ok": True,  "result": "done", "action": "forward", "travelled_m_estimate": 1.0, ...}
          {"ok": False, "result": "obstacle", "travelled_m_estimate": 0.4, ...}
          {"ok": False, "result": "refused", "error": "tipped", ...}
        """
        if cmd not in NON_IDEMPOTENT:
            return _fail(cmd, "bad_args", "execute_move only runs move/turn")
        if not self._move_lock.acquire(blocking=False):
            return _fail(cmd, "busy", "another move is already running", result="refused")
        try:
            return self._execute_move(cmd, args, on_start)
        except Exception as exc:                 # noqa: BLE001
            log.exception("execute_move crashed - sending stop")
            self.stop()
            return _fail(cmd, "link_error", str(exc), result="unknown")
        finally:
            self._move_lock.release()

    def _execute_move(self, cmd: str, args: dict, on_start=None) -> dict:
        start = self.call(cmd, **args)
        if not start.get("ok"):
            out = dict(start)
            out["result"] = "refused"
            return out
        if on_start:
            try:
                on_start(start)
            except Exception:                    # noqa: BLE001
                log.exception("on_start callback failed")

        move_id = start.get("move_id")
        planned_ms = start.get("planned_ms")
        action = start.get("action")
        t0 = time.monotonic()
        if not planned_ms and not start.get("remaining_ms"):
            # Firmware didn't say how long the move takes (PROTOCOL 3.2 wants
            # planned_ms): estimate from the Pi's calibration, with a margin.
            planned_ms = None
            est_ms = self._estimate_ms(cmd, args)
            log.warning("ESP32 %s reply has no planned_ms - estimating %d ms", cmd, est_ms)
            budget_ms = est_ms * 1.5
        else:
            budget_ms = planned_ms if planned_ms else start.get("remaining_ms")
        budget_s = budget_ms / 1000.0
        deadline = t0 + budget_s + self.link_timeout + 2.0
        remaining_s = budget_s

        while True:
            time.sleep(max(0.02, min(self.ping_interval, remaining_s)))
            p = self._move_poll()
            now = time.monotonic()
            if p.get("ok"):
                if not p.get("moving") or p.get("move_id") != move_id:
                    break
                remaining_s = (p.get("remaining_ms") or 0) / 1000.0 + 0.02
                if now > deadline:               # firmware should have ended it
                    log.error("Move %s overran its deadline - sending stop", move_id)
                    self.stop()
                    break
            elif now > deadline:
                # The ESP32 has stopped itself via LINK_TIMEOUT by now.
                return {"ok": False, "cmd": cmd, "result": "link_lost",
                        "action": action, "move_id": move_id,
                        "detail": "lost contact with the ESP32 during the move"}

        result = self._final_result(move_id)
        reason = result.get("reason", "unknown") if result else "unknown"
        elapsed = result.get("elapsed_ms") if result else None
        planned = ((result.get("planned_ms") if result else None) or planned_ms
                   or (self._estimate_ms(cmd, args) if reason == "done" else None))
        if elapsed is None and reason == "done":
            elapsed = planned
        out = {"ok": reason == "done", "cmd": cmd, "result": reason,
               "action": action, "move_id": move_id,
               "planned_ms": planned, "elapsed_ms": elapsed,
               "transport": self.last_transport}
        frac = (min(1.0, elapsed / planned) if (elapsed is not None and planned)
                else None)
        if cmd == "move":
            m = float(args.get("m", 1.0))
            out["requested_m"] = m
            out["travelled_m_estimate"] = round(m * frac, 2) if frac is not None else None
        else:
            deg = int(args.get("deg", 90))
            out["requested_deg"] = deg
            out["turned_deg_estimate"] = round(deg * frac) if frac is not None else None
        return out

    @staticmethod
    def _estimate_ms(cmd: str, args: dict) -> float:
        if cmd == "move":
            return float(args.get("m", 1.0)) * config.MS_PER_METER
        return int(args.get("deg", 90)) / 90 * config.MS_PER_90_DEG

    def _move_poll(self) -> dict:
        """Keep-alive during a move. Uses `ping`; if the firmware's ping reply
        has no `moving` field, asks `status` instead (it has moving/remaining_ms)."""
        p = self.call("ping")
        if p.get("ok") and "moving" not in p:
            st = self.call("status")
            if st.get("ok"):
                return st
        return p

    def _final_result(self, move_id) -> Optional[dict]:
        for _ in range(3):
            st = self.call("status")
            if st.get("ok"):
                lr = st.get("last_result") or {}
                if isinstance(lr, str):
                    # Older firmware: last_result is just the reason text.
                    return {"reason": lr} if lr in MOVE_REASONS else None
                if lr.get("move_id") == move_id:
                    return lr
                if not st.get("moving"):
                    return None                  # ESP32 rebooted or result overwritten
            time.sleep(0.05)
        return None

    # ---- public: events ----------------------------------------------------
    def poll_events(self) -> list[dict]:
        """Fetch new events (`events since=`), deliver them, and return them."""
        with self._ev_lock:
            since = self._since
        reply = self.call("events", since=since)
        if not reply.get("ok"):
            return []
        boot_id = reply.get("boot_id")
        self._note_boot_id(boot_id)
        with self._ev_lock:
            if boot_id != self._boot_id:         # rebooted between calls
                return []
        if reply.get("dropped"):
            log.warning("ESP32 events: some events were lost (ring buffer overflow)")
        delivered = []
        for ev in reply.get("events", []):
            if self._accept_event(ev):
                delivered.append(ev)
        return delivered

    def _note_boot_id(self, boot_id: Optional[str]) -> None:
        if not boot_id:
            return
        with self._ev_lock:
            if boot_id == self._boot_id:
                return
            if self._boot_id is not None:
                log.warning("ESP32 rebooted (boot_id %s -> %s)", self._boot_id, boot_id)
            self._boot_id = boot_id
            self._since = 0
            self._seen.clear()

    def _accept_event(self, ev: dict) -> bool:
        """Deliver `ev` once (it can arrive both via serial push and polling)."""
        ev_id = ev.get("id")
        if not isinstance(ev_id, int):
            return False
        with self._ev_lock:
            if ev_id in self._seen:
                return False
            self._seen.append(ev_id)
            self._since = max(self._since, ev_id)
        if self.on_event:
            try:
                self.on_event(ev)
            except Exception:                    # noqa: BLE001
                log.exception("on_event callback failed")
        return True

    def _serial_event(self, ev: dict) -> None:
        self._accept_event(ev)

    def _serial_boot(self, line: str) -> None:
        # "#BOOT fw=2.0.0 boot_id=8f3a1c"
        fields = dict(p.split("=", 1) for p in line.split()[1:] if "=" in p)
        self._note_boot_id(fields.get("boot_id"))
        if self.on_boot:
            try:
                self.on_boot(line)
            except Exception:                    # noqa: BLE001
                log.exception("on_boot callback failed")
