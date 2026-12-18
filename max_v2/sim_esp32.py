"""
sim_esp32.py - a software ESP32 that speaks docs/PROTOCOL.md.

It serves the protocol over:
  * HTTP on 127.0.0.1:<random port>   (GET /api?cmd=...)
  * a pseudo-terminal (pty) that pyserial can open like /dev/ttyUSB0

and simulates timed moves, the link timeout, ultrasonic obstacles, tilt,
Wi-Fi loss and the boot self-test. Faults are injected from tests:

    esp = MockESP32(ms_per_meter=400).start()
    link = EspLink(esp.http_url, esp.serial_port, serial_boot_wait=0)
    esp.front_cm = 10            # obstacle ahead
    esp.set_tilt(50, 0)          # tipped over
    esp.set_wifi(False)          # Wi-Fi lost: HTTP down, moves refused
    esp.http_fault = "hang"      # HTTP requests time out (Wi-Fi OK)
    esp.stop_all()

Run it by hand for manual testing:
    python max_v2/sim_esp32.py            # prints the URL and pty path
"""

from __future__ import annotations

import json
import os
import random
import select
import threading
import time
import tty
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional
from urllib.parse import parse_qs, urlparse

FW_VERSION = "mock-2.0.0"
LED_STATES = ("listening", "processing", "speaking", "idle")
LED_NAMES = ("yellow", "blue", "green", "red", "white")


def _now_ms() -> int:
    return int(time.monotonic() * 1000)


class MockESP32:
    def __init__(self, *,
                 ms_per_meter: int = 400,
                 ms_per_90_deg: int = 200,
                 link_timeout_ms: int = 1500,
                 obstacle_stop_cm: float = 20,
                 tilt_limit_deg: float = 35,
                 tilt_confirm_ms: int = 100,
                 level_clear_ms: int = 300,
                 allow_usb_moves_without_wifi: bool = False,
                 turn_obstacle_check: bool = False,
                 selftest: Optional[dict] = None,
                 enable_http: bool = True,
                 enable_serial: bool = True):
        self.ms_per_meter = ms_per_meter
        self.ms_per_90_deg = ms_per_90_deg
        self.link_timeout_ms = link_timeout_ms
        self.obstacle_stop_cm = obstacle_stop_cm
        self.tilt_limit_deg = tilt_limit_deg
        self.tilt_confirm_ms = tilt_confirm_ms
        self.level_clear_ms = level_clear_ms
        self.allow_usb_moves_without_wifi = allow_usb_moves_without_wifi
        self.turn_obstacle_check = turn_obstacle_check
        self.enable_http = enable_http
        self.enable_serial = enable_serial

        st = {"wifi": True, "usb": True, "bt": True,
              "us_front": True, "us_rear": True, "tilt": True}
        st.update(selftest or {})
        self.st = st

        # ---- simulated world (tests write these) ----
        self.front_cm: Optional[float] = 150.0   # None = no echo
        self.rear_cm: Optional[float] = 150.0
        self.pitch = 0.0
        self.roll = 0.0
        self.wifi = st["wifi"]
        self.rssi = -55
        # None | "hang" (requests time out) | "drop_reply" (run cmd, then close
        # the socket without answering) | "refuse" (HTTP server is down)
        self.http_fault: Optional[str] = None

        # ---- internal state ----
        self.lock = threading.RLock()
        self.boot_id = f"{random.getrandbits(24):06x}"
        self.boot_ms = _now_ms()
        self.move: Optional[dict] = None        # running move
        self.last_result: Optional[dict] = None
        self.next_move_id = 1
        self.last_msg_ms = _now_ms()
        self.tipped = False
        self._over_since: Optional[int] = None
        self._level_since: Optional[int] = None
        self._bad_reads = 0
        self.led_state = "idle"
        self.led_override: dict[str, bool] = {}
        self.events: deque[dict] = deque(maxlen=32)
        self.next_event_id = 1
        self.commands: list[tuple[str, str, dict]] = []   # (transport, cmd, args) log
        self.motor_starts = 0                    # how many moves really started

        self._quit = threading.Event()
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._http_port = 0
        self._master_fd: Optional[int] = None
        self._slave_fd: Optional[int] = None
        self.serial_port: Optional[str] = None

    # ==========================================================
    # lifecycle
    # ==========================================================
    def start(self) -> "MockESP32":
        if self.enable_http:
            self._start_http()
        if self.enable_serial:
            self._master_fd, self._slave_fd = os.openpty()
            tty.setraw(self._slave_fd)
            os.set_blocking(self._master_fd, False)
            self.serial_port = os.ttyname(self._slave_fd)
            threading.Thread(target=self._serial_loop, daemon=True).start()
        threading.Thread(target=self._tick_loop, daemon=True).start()
        self._event("boot", fw=FW_VERSION)
        self._event("selftest", passed=self.passed(), wifi=self.st["wifi"],
                    usb=self.st["usb"], bt=self.st["bt"], us_front=self.st["us_front"],
                    us_rear=self.st["us_rear"], tilt=self.st["tilt"])
        self._serial_write(f"#BOOT fw={FW_VERSION} boot_id={self.boot_id}")
        return self

    def stop_all(self) -> None:
        self._quit.set()
        self._stop_http()
        for fd in (self._master_fd, self._slave_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    @property
    def http_url(self) -> str:
        return f"http://127.0.0.1:{self._http_port}"

    def _start_http(self) -> None:
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):           # keep test output clean
                pass

            def do_GET(self):
                url = urlparse(self.path)
                if url.path != "/api":
                    self.send_error(404)
                    return
                if mock.http_fault == "hang":
                    time.sleep(3)
                    return
                args = {k: v[0] for k, v in parse_qs(url.query).items()}
                cmd = args.pop("cmd", "")
                reply = mock.handle(cmd, args, "http")
                if mock.http_fault == "drop_reply":
                    self.close_connection = True
                    self.connection.shutdown(2)
                    return
                body = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        class Server(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._httpd = Server(("127.0.0.1", self._http_port), Handler)
        self._http_port = self._httpd.server_address[1]
        threading.Thread(target=self._httpd.serve_forever,
                         kwargs={"poll_interval": 0.05}, daemon=True).start()

    def _stop_http(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None

    def set_http_up(self, up: bool) -> None:
        """Bring the HTTP server down (connection refused) or back up."""
        if up and self._httpd is None and self.enable_http:
            self._start_http()
        elif not up:
            self._stop_http()

    # ==========================================================
    # fault injection
    # ==========================================================
    def set_tilt(self, pitch: float, roll: float = 0.0) -> None:
        with self.lock:
            self.pitch, self.roll = pitch, roll

    def set_wifi(self, up: bool) -> None:
        with self.lock:
            if up == self.wifi:
                return
            self.wifi = up
            if not up:
                self._end_move("wifi_lost")
                self._event("wifi_lost")
            else:
                self.st["wifi"] = True
                self._event("wifi_ok", ip="127.0.0.1", rssi=self.rssi)
        self.set_http_up(up)

    # ==========================================================
    # protocol core (shared by HTTP and serial)
    # ==========================================================
    def passed(self) -> bool:
        return bool(self.st["wifi"] and self.st["usb"] and self.st["bt"])

    def red(self) -> tuple[str, Optional[str]]:
        if not self.wifi:
            return "solid", "wifi_lost"
        if self.tipped:
            return "solid", "tipped"
        if not self.passed():
            return "blink", "selftest_failed"
        return "off", None

    def handle(self, cmd: str, args: dict, transport: str) -> dict:
        with self.lock:
            rid = args.pop("rid", None)
            self.commands.append((transport, cmd, dict(args)))
            self.last_msg_ms = _now_ms()
            fn = getattr(self, f"_cmd_{cmd}", None)
            if fn is None:
                reply = {"ok": False, "error": "unknown_cmd", "detail": cmd}
            else:
                try:
                    reply = fn(args, transport)
                except (ValueError, KeyError) as exc:
                    reply = {"ok": False, "error": "bad_args", "detail": str(exc)}
            out = {"ok": reply.pop("ok"), "cmd": cmd}
            if rid is not None:
                out["rid"] = int(rid)
            out.update(reply)
            return out

    # ---- moves -------------------------------------------------------------
    def _refuse(self, transport: str, sensor: Optional[str]) -> Optional[dict]:
        if not self.passed():
            return {"ok": False, "error": "selftest_failed"}
        if not self.wifi and not (transport == "serial" and self.allow_usb_moves_without_wifi):
            return {"ok": False, "error": "wifi_lost"}
        if self.tipped:
            return {"ok": False, "error": "tipped"}
        if not self.st["tilt"]:
            return {"ok": False, "error": "sensor_fault", "detail": "tilt sensor"}
        if sensor and not self.st[f"us_{sensor}"]:
            return {"ok": False, "error": "sensor_fault", "detail": f"{sensor} ultrasonic"}
        if self.move is not None:
            return {"ok": False, "error": "busy", "action": self.move["action"]}
        if sensor:
            cm = self.front_cm if sensor == "front" else self.rear_cm
            if cm is None:
                return {"ok": False, "error": "sensor_fault", "detail": f"{sensor}: no echo"}
            if cm < self.obstacle_stop_cm:
                return {"ok": False, "error": "obstacle", f"{sensor}_cm": cm}
        return None

    def _start(self, action: str, planned_ms: int, sensor: Optional[str]) -> dict:
        move_id = self.next_move_id
        self.next_move_id += 1
        self.move = {"move_id": move_id, "action": action, "planned_ms": planned_ms,
                     "start_ms": _now_ms(), "sensor": sensor}
        self._bad_reads = 0
        self.motor_starts += 1
        return {"ok": True, "move_id": move_id, "action": action, "planned_ms": planned_ms}

    def _cmd_move(self, a, transport):
        d = a.get("dir")
        if d not in ("forward", "backward"):
            raise ValueError("dir must be forward|backward")
        m = float(a.get("m", 1.0))
        if not 0.05 <= m <= 10.0:
            raise ValueError("m must be 0.05..10.0")
        sensor = "front" if d == "forward" else "rear"
        refusal = self._refuse(transport, sensor)
        if refusal:
            return refusal
        return self._start(d, int(m * self.ms_per_meter), sensor)

    def _cmd_turn(self, a, transport):
        d = a.get("dir")
        if d not in ("left", "right"):
            raise ValueError("dir must be left|right")
        deg = int(a.get("deg", 90))
        if not 1 <= deg <= 360:
            raise ValueError("deg must be 1..360")
        sensor = "front" if self.turn_obstacle_check else None
        refusal = self._refuse(transport, sensor)
        if refusal:
            return refusal
        return self._start(f"turn_{d}", int(deg / 90 * self.ms_per_90_deg), sensor)

    def _cmd_stop(self, a, transport):
        was = self.move is not None
        self._end_move("stopped")
        return {"ok": True, "was_moving": was}

    def _end_move(self, reason: str) -> None:
        """Caller holds the lock."""
        mv = self.move
        if mv is None:
            return
        elapsed = min(_now_ms() - mv["start_ms"], mv["planned_ms"]) \
            if reason == "done" else _now_ms() - mv["start_ms"]
        self.last_result = {"move_id": mv["move_id"], "action": mv["action"],
                            "reason": reason, "planned_ms": mv["planned_ms"],
                            "elapsed_ms": elapsed}
        self.move = None
        self._event("move_end", **self.last_result)

    # ---- info ----------------------------------------------------------------
    def _cmd_selftest(self, a, transport):
        moves_allowed = self.passed() and self.st["us_front"] and self.st["us_rear"] \
            and self.st["tilt"]
        return {"ok": True, "passed": self.passed(), "wifi": self.st["wifi"],
                "usb": self.st["usb"], "bt": self.st["bt"],
                "ultrasonic": {"front": self.st["us_front"], "rear": self.st["us_rear"]},
                "tilt": self.st["tilt"], "tilt_mode": "mpu6050",
                "moves_allowed": moves_allowed, "fw": FW_VERSION,
                "boot_id": self.boot_id, "uptime_ms": _now_ms() - self.boot_ms}

    def _remaining(self) -> int:
        mv = self.move
        if mv is None:
            return 0
        return max(0, mv["planned_ms"] - (_now_ms() - mv["start_ms"]))

    def _cmd_status(self, a, transport):
        red, reason = self.red()
        return {"ok": True, "moving": self.move is not None,
                "action": self.move["action"] if self.move else None,
                "move_id": self.move["move_id"] if self.move else None,
                "remaining_ms": self._remaining(), "last_result": self.last_result,
                "wifi": self.wifi, "rssi": self.rssi if self.wifi else None,
                "ip": "127.0.0.1" if self.wifi else None,
                "tipped": self.tipped, "led_state": self.led_state,
                "red": red, "red_reason": reason,
                "boot_id": self.boot_id, "uptime_ms": _now_ms() - self.boot_ms}

    def _cmd_sensors(self, a, transport):
        return {"ok": True, "front_cm": self.front_cm, "rear_cm": self.rear_cm,
                "front_ok": self.front_cm is not None, "rear_ok": self.rear_cm is not None,
                "pitch": self.pitch, "roll": self.roll, "tilt_ok": self.st["tilt"],
                "tipped": self.tipped, "battery_v": None}

    def _cmd_ping(self, a, transport):
        return {"ok": True, "moving": self.move is not None,
                "move_id": self.move["move_id"] if self.move else None,
                "remaining_ms": self._remaining()}

    # ---- LEDs ----------------------------------------------------------------
    def _cmd_led_state(self, a, transport):
        s = a.get("state")
        if s not in LED_STATES:
            raise ValueError("state must be " + "|".join(LED_STATES))
        self.led_state = s
        self.led_override.clear()
        red, reason = self.red()
        return {"ok": True, "state": s, "applied": red == "off", "red_reason": reason}

    def _cmd_led(self, a, transport):
        name = a.get("name")
        if name not in LED_NAMES:
            raise ValueError("name must be " + "|".join(LED_NAMES))
        on = a.get("on")
        if on not in ("0", "1"):
            raise ValueError("on must be 0|1")
        self.led_override[name] = on == "1"
        return {"ok": True, "name": name, "on": on == "1"}

    # ---- events --------------------------------------------------------------
    def _event(self, etype: str, **fields) -> None:
        with self.lock:
            ev = {"id": self.next_event_id, "t_ms": _now_ms() - self.boot_ms,
                  "type": etype, **fields}
            self.next_event_id += 1
            self.events.append(ev)
        self._serial_write("#EVENT " + json.dumps(ev))

    def _cmd_events(self, a, transport):
        since = int(a.get("since", 0))
        newer = [e for e in self.events if e["id"] > since]
        oldest = self.events[0]["id"] if self.events else 1
        return {"ok": True, "boot_id": self.boot_id,
                "latest": self.next_event_id - 1,
                "dropped": since < oldest - 1,
                "events": newer[:16]}

    # ==========================================================
    # safety loop (the firmware's loop() at ~10 ms)
    # ==========================================================
    def _tick_loop(self) -> None:
        while not self._quit.wait(0.01):
            with self.lock:
                self._tick()

    def _tick(self) -> None:
        now = _now_ms()

        # tilt with confirm time + level-for-N-ms latch release
        over = abs(self.pitch) > self.tilt_limit_deg or abs(self.roll) > self.tilt_limit_deg
        if over:
            self._level_since = None
            if self._over_since is None:
                self._over_since = now
            if not self.tipped and now - self._over_since >= self.tilt_confirm_ms:
                self.tipped = True
                self._end_move("tilt")
                self._event("tipped", pitch=self.pitch, roll=self.roll)
        else:
            self._over_since = None
            if self.tipped:
                if self._level_since is None:
                    self._level_since = now
                elif now - self._level_since >= self.level_clear_ms:
                    self.tipped = False
                    self._level_since = None
                    self._event("level")

        mv = self.move
        if mv is None:
            return
        if now - mv["start_ms"] >= mv["planned_ms"]:
            self._end_move("done")
            return
        if now - self.last_msg_ms > self.link_timeout_ms:
            move_id = mv["move_id"]
            self._end_move("link_lost")
            self._event("link_lost", move_id=move_id)
            return
        if mv["sensor"]:
            cm = self.front_cm if mv["sensor"] == "front" else self.rear_cm
            if cm is None:
                self._bad_reads += 1
                if self._bad_reads >= 3:
                    self._end_move("sensor_fault")
                    self._event("sensor_fault", sensor=f"us_{mv['sensor']}")
            else:
                self._bad_reads = 0
                if cm < self.obstacle_stop_cm:
                    move_id = mv["move_id"]
                    self._end_move("obstacle")
                    self._event("obstacle", move_id=move_id, dir=mv["sensor"], cm=cm)

    # ==========================================================
    # serial (pty)
    # ==========================================================
    def _serial_write(self, line: str) -> None:
        fd = self._master_fd
        if fd is None:
            return
        try:
            os.write(fd, (line + "\n").encode())
        except (BlockingIOError, OSError):
            pass                                 # nobody reading: drop, like a real UART

    def _serial_loop(self) -> None:
        buf = b""
        while not self._quit.is_set():
            try:
                r, _, _ = select.select([self._master_fd], [], [], 0.05)
                if not r:
                    continue
                chunk = os.read(self._master_fd, 1024)
            except (BlockingIOError, InterruptedError):
                continue
            except OSError:
                return
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                line = raw.decode("ascii", "replace").strip()
                if not line:
                    continue
                name, *parts = line.split()
                args = dict(p.split("=", 1) for p in parts if "=" in p)
                reply = self.handle(name, args, "serial")
                self._serial_write("#" + json.dumps(reply))


if __name__ == "__main__":
    esp = MockESP32(ms_per_meter=4000, ms_per_90_deg=650).start()
    print(f"HTTP : {esp.http_url}/api?cmd=status")
    print(f"Serial: {esp.serial_port}  (115200)")
    print("Ctrl+C to quit")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        esp.stop_all()
