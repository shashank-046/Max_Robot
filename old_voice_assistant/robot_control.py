"""
robot_control.py - drive the MAX ROBO ESP32 motor controller from the Pi
over the USB cable (serial), so the Pi keeps its Wi-Fi for the internet.
 
Lives next to max_robo.py in ~/maxrobo. Needs:  pip install pyserial
The ESP32 sketch must include the USB serial patch (esp32_usb_serial_patch).
 
Protocol (one line each way, 115200 baud):
    M,<t -100..100>,<r -100..100>,<s 0..100>   drive: throttle, steering, speed %
    A,<SL|SR|PL|PR|UT>                          spin / pivot / U-turn
    S                                           stop motors
    H                                           refresh the 900 ms watchdog
    ?                                           status JSON
ESP32 replies with a line starting with '#' ("#OK", "#{...json...}").
Other lines from the ESP32 (boot text, "Connected devices: ...") are ignored.
 
Design rules
------------
* Never crash the voice assistant. Every public function catches its own
  errors, logs them, and returns True/False.
* Every move is timed (default 2 s, capped by ROBOT_MAX_MOVE_SECONDS),
  because a spoken "stop" takes a few seconds to get through.
* While a move is active, a background thread sends H every 300 ms so the
  ESP32 watchdog (900 ms) does not cut the motors mid-move. If the Pi
  program dies, heartbeats stop and the ESP32 stops the motors by itself.
 
Settings (optional, from the environment / your .env):
    ROBOT_SERIAL_PORT          default: auto (/dev/serial/by-id/*, ttyUSB*, ttyACM*)
    ROBOT_BAUD                 default 115200
    ROBOT_DEFAULT_SPEED        default 60   (% used by voice moves)
    ROBOT_DEFAULT_MOVE_SECONDS default 2.0
    ROBOT_MAX_MOVE_SECONDS     default 10.0
    ROBOT_SWAP_LEFT_RIGHT      default 0    (1 = flip every left/right)
"""
 
from __future__ import annotations
 
import atexit
import glob
import json
import logging
import os
import threading
import time
from typing import Optional
 
try:
    import serial                      # pyserial
except ImportError:                    # keep max_robo.py running without it
    serial = None
 
log = logging.getLogger("robot_control")
if not log.handlers:
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("[robot] %(levelname)s %(message)s"))
    log.addHandler(_h)
    log.setLevel(logging.INFO)
 
 
def _env_bool(name: str, default: bool) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")
 
 
def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default
 
 
# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
SERIAL_PORT = os.getenv("ROBOT_SERIAL_PORT", "").strip()   # "" = auto-detect
BAUD = int(_env_float("ROBOT_BAUD", 115200))
DEFAULT_SPEED = int(_env_float("ROBOT_DEFAULT_SPEED", 60))
DEFAULT_MOVE_SECONDS = _env_float("ROBOT_DEFAULT_MOVE_SECONDS", 2.0)
MAX_MOVE_SECONDS = _env_float("ROBOT_MAX_MOVE_SECONDS", 10.0)
SWAP_LEFT_RIGHT = _env_bool("ROBOT_SWAP_LEFT_RIGHT", False)
 
REPLY_TIMEOUT = 0.5            # seconds to wait for "#..." from the ESP32
BOOT_WAIT = float(os.getenv("ROBOT_BOOT_WAIT", "2.0"))  # opening the port resets most ESP32s
HEARTBEAT_INTERVAL = 0.3       # seconds; ESP32 watchdog is 0.9 s
UTURN_SECONDS = 1.0            # ESP32 ends the U-turn itself after 0.7 s
 
# Direction conventions copied from the working web controller, NOT from the
# comments in the firmware (the firmware's names are mirrored - see SETUP.md).
LEFT_STEERING = -100
RIGHT_STEERING = 100
ACTION_CODES = {
    "spin_left": "SL",
    "spin_right": "SR",
    "pivot_left": "PL",
    "pivot_right": "PR",
    "u_turn": "UT",
}
if SWAP_LEFT_RIGHT:
    LEFT_STEERING, RIGHT_STEERING = RIGHT_STEERING, LEFT_STEERING
    ACTION_CODES.update(spin_left="SR", spin_right="SL",
                        pivot_left="PR", pivot_right="PL")
 
 
def find_port() -> Optional[str]:
    """The ESP32's USB serial port: ROBOT_SERIAL_PORT, else the first found."""
    if SERIAL_PORT:
        return SERIAL_PORT
    for pattern in ("/dev/serial/by-id/*", "/dev/ttyUSB*", "/dev/ttyACM*"):
        found = sorted(glob.glob(pattern))
        if found:
            return found[0]
    return None
 
 
# --------------------------------------------------------------------------
# Robot client
# --------------------------------------------------------------------------
class Robot:
    def __init__(self):
        self.speed = max(0, min(100, DEFAULT_SPEED))
        self._ser = None
        self._io_lock = threading.Lock()       # one command on the wire at a time
        self._state_lock = threading.Lock()
        self._moving = False
        self._stop_at = 0.0                    # monotonic time to auto-stop
        self._gen = 0                          # bumps on every new command
        self._quit = threading.Event()
        self._fail_count = 0
        self._thread = threading.Thread(target=self._heartbeat_loop,
                                        name="robot-heartbeat", daemon=True)
        self._thread.start()
 
    # ---- serial port -------------------------------------------------------
    def _open(self) -> bool:
        """Open the port if needed. Caller holds _io_lock."""
        if self._ser is not None and self._ser.is_open:
            return True
        if serial is None:
            log.error("pyserial is not installed. Run: pip install pyserial")
            return False
        port = find_port()
        if port is None:
            log.error("No ESP32 USB port found (looked for /dev/ttyUSB*, "
                      "/dev/ttyACM*). Is the USB cable plugged in?")
            return False
        try:
            self._ser = serial.Serial(port, BAUD, timeout=0.05, write_timeout=0.5)
        except (serial.SerialException, OSError) as exc:
            log.error("Cannot open %s: %s (is your user in the 'dialout' group?)",
                      port, exc)
            self._ser = None
            return False
        log.info("Opened %s, waiting for the ESP32 to boot...", port)
        time.sleep(BOOT_WAIT)
        self._ser.reset_input_buffer()
        return True
 
    def _close_port(self) -> None:
        try:
            if self._ser is not None:
                self._ser.close()
        except Exception:
            pass
        self._ser = None
 
    def _cmd(self, line: str) -> Optional[str]:
        """Send one command line, return the ESP32's reply (without '#') or None."""
        with self._io_lock:
            if not self._open():
                return None
            try:
                self._ser.reset_input_buffer()          # drop old log chatter
                self._ser.write((line + "\n").encode("ascii"))
                deadline = time.monotonic() + REPLY_TIMEOUT
                while time.monotonic() < deadline:
                    raw = self._ser.readline()
                    if not raw:
                        continue
                    text = raw.decode("utf-8", "replace").strip()
                    if text.startswith("#"):
                        reply = text[1:]
                        if reply.startswith("ERR"):
                            log.warning("ESP32 rejected %r: %s", line, reply)
                            return None
                        return reply
                log.warning("No reply from ESP32 to %r", line)
                return None
            except (serial.SerialException, OSError) as exc:
                log.warning("Serial error on %r: %s - will reopen", line, exc)
                self._close_port()                     # unplugged? retry next time
                return None
 
    # ---- timing ------------------------------------------------------------
    def _begin(self, duration: Optional[float]) -> None:
        if duration is None:
            duration = DEFAULT_MOVE_SECONDS
        duration = max(0.1, min(float(duration), MAX_MOVE_SECONDS))
        with self._state_lock:
            self._gen += 1
            self._moving = True
            self._stop_at = time.monotonic() + duration
            self._fail_count = 0
 
    def _heartbeat_loop(self) -> None:
        while not self._quit.wait(HEARTBEAT_INTERVAL):
            with self._state_lock:
                moving, stop_at, gen = self._moving, self._stop_at, self._gen
            if not moving:
                continue
            if time.monotonic() >= stop_at:
                with self._state_lock:
                    if self._gen != gen:        # a newer command arrived
                        continue
                self.stop()
                continue
            if self._cmd("H") is None:
                self._fail_count += 1
                if self._fail_count >= 3:
                    # ESP32 has already stopped itself via its watchdog.
                    log.error("Lost contact with ESP32 during a move.")
                    with self._state_lock:
                        if self._gen == gen:
                            self._moving = False
            else:
                self._fail_count = 0
 
    # ---- public API -------------------------------------------------------
    def ping(self) -> bool:
        return self._cmd("?") is not None
 
    def status(self) -> Optional[dict]:
        reply = self._cmd("?")
        try:
            return json.loads(reply) if reply is not None else None
        except ValueError:
            return None
 
    def set_speed(self, pct: int) -> bool:
        """Speed for the next moves, 0-100 %. Does not move the robot."""
        try:
            self.speed = max(0, min(100, int(pct)))
        except (TypeError, ValueError):
            log.warning("set_speed: bad value %r", pct)
            return False
        log.info("Speed set to %d%%", self.speed)
        return True
 
    def drive(self, throttle: int, steering: int,
              duration: Optional[float] = None) -> bool:
        self._begin(duration)
        ok = self._cmd(f"M,{int(throttle)},{int(steering)},{self.speed}") is not None
        if not ok:
            with self._state_lock:
                self._moving = False
        return ok
 
    def action(self, name: str, duration: Optional[float] = None) -> bool:
        code = ACTION_CODES[name]
        # Spin/pivot run at the ESP32's "maximumSpeed", which is only set by a
        # move. Send a zero move first to load our speed (motors stay stopped).
        if self._cmd(f"M,0,0,{self.speed}") is None:
            return False
        self._begin(UTURN_SECONDS if code == "UT" else duration)
        ok = self._cmd(f"A,{code}") is not None
        if not ok:
            with self._state_lock:
                self._moving = False
        return ok
 
    def stop(self) -> bool:
        with self._state_lock:
            self._gen += 1
            self._moving = False
        for _ in range(3):                      # stop matters: retry
            if self._cmd("S") is not None:
                return True
            time.sleep(0.1)
        log.error("Could not send stop (ESP32 watchdog will stop it within 1 s).")
        return False
 
    def is_moving(self) -> bool:
        with self._state_lock:
            return self._moving
 
    def close(self) -> None:
        if self._quit.is_set():
            return
        try:
            if self.is_moving():
                self.stop()
        finally:
            self._quit.set()
            with self._io_lock:
                self._close_port()
 
 
# --------------------------------------------------------------------------
# Module-level convenience functions (what max_robo.py calls)
# --------------------------------------------------------------------------
robot = Robot()
atexit.register(robot.close)
 
 
def connect() -> bool:
    """Call once at startup. Safe to call again later to reconnect."""
    try:
        st = robot.status()
        if st is None:
            return False
        log.info("ESP32 ready over USB: %s", st)
        return True
    except Exception as exc:                     # never kill the assistant
        log.exception("connect() failed: %s", exc)
        return False
 
 
def ping() -> bool:
    return robot.ping()
 
 
def _safe(fn, *args) -> bool:
    try:
        return bool(fn(*args))
    except Exception as exc:
        log.exception("robot command failed: %s", exc)
        return False
 
 
def move_forward(seconds: Optional[float] = None) -> bool:
    return _safe(robot.drive, 100, 0, seconds)
 
 
def move_backward(seconds: Optional[float] = None) -> bool:
    return _safe(robot.drive, -100, 0, seconds)
 
 
def turn_left(seconds: Optional[float] = None) -> bool:
    return _safe(robot.drive, 0, LEFT_STEERING, seconds)
 
 
def turn_right(seconds: Optional[float] = None) -> bool:
    return _safe(robot.drive, 0, RIGHT_STEERING, seconds)
 
 
def spin_left(seconds: Optional[float] = None) -> bool:
    return _safe(robot.action, "spin_left", seconds)
 
 
def spin_right(seconds: Optional[float] = None) -> bool:
    return _safe(robot.action, "spin_right", seconds)
 
 
def pivot_left(seconds: Optional[float] = None) -> bool:
    return _safe(robot.action, "pivot_left", seconds)
 
 
def pivot_right(seconds: Optional[float] = None) -> bool:
    return _safe(robot.action, "pivot_right", seconds)
 
 
def u_turn() -> bool:
    return _safe(robot.action, "u_turn", None)
 
 
def stop() -> bool:
    return _safe(robot.stop)
 
 
def set_speed(pct: int) -> bool:
    return _safe(robot.set_speed, pct)
 
 
def status() -> Optional[dict]:
    try:
        return robot.status()
    except Exception:
        return None
 
 
if __name__ == "__main__":
    # Quick bench test - PUT THE ROBOT ON A STAND FIRST (wheels off the ground).
    import sys
    if not connect():
        sys.exit("Cannot reach the ESP32 over USB. Check the cable, the "
                 "sketch patch, and `ls /dev/ttyUSB* /dev/ttyACM*`.")
    set_speed(40)
    for name, fn in [("forward", move_forward), ("backward", move_backward),
                     ("turn left", turn_left), ("turn right", turn_right),
                     ("spin left", spin_left), ("spin right", spin_right)]:
        print(f"-> {name} for 1 s")
        fn(1.0)
        time.sleep(1.5)
    print("-> stop")
    stop()
 