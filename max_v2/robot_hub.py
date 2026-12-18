"""
robot_hub.py - the one process that owns MAX ROBO's body and serves the website.

    voice_loop.py ──MCP──► mcp_server.py ──HTTP──► robot_hub.py ──► ESP32 (or simulator)
                                                    │  camera + face ID
    browser  ◄──── website + live state (SSE) ──────┘

Why a hub: the USB serial port and the camera can only have ONE owner, and the
website must see the same state the voice assistant changes. So the hub owns
EspLink, CameraService and FaceID; everything else talks to it over HTTP.

Modes (ROBOT_MODE in .env, or --sim / --real):
  sim   built-in virtual ESP32 (sim_esp32.py) in a virtual room (sim_world.py).
        Driving at a wall really triggers the obstacle stop. Sensors, tilt,
        Wi-Fi and self-test failures can be injected from the website.
  real  the real ESP32 over Wi-Fi HTTP with USB serial fallback.

Run:   .venv/bin/python max_v2/robot_hub.py --sim
Open:  http://<pi-ip>:8000         dashboard
       http://<pi-ip>:8000/face    full-screen face (for the robot's own screen)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Optional

import config
from esp_link import EspLink
from sim_world import Box, Pose, World, apply_motion

log = logging.getLogger("hub")

WEB_DIR = Path(__file__).resolve().parent / "web"

EXPRESSIONS = ["neutral", "happy", "excited", "love", "wink", "listening", "thinking",
               "speaking", "sad", "surprised", "scared", "angry", "confused", "sleepy",
               "dizzy"]
LED_STATE_TO_EXPR = {"listening": "listening", "processing": "thinking",
                     "speaking": "speaking", "idle": "neutral"}
# Why a move was refused -> what Max should say (MCP passes this to the LLM)
REFUSAL_SAY = {
    "selftest_failed": "Sorry, I can't move right now. My self-test failed.",
    "wifi_lost": "Sorry, I can't move right now. I lost Wi-Fi.",
    "tipped": "Sorry, I can't move. I've tipped over, please set me upright.",
    "sensor_fault": "Sorry, I can't move right now. One of my safety sensors isn't working.",
    "obstacle": "I can't go that way, something is in front of me.",
    "busy": "I'm already moving. Say stop if you want me to stop.",
    "unreachable": "Sorry, I can't reach my motors right now.",
}
SAFE_EVENT_EXPR = {"obstacle": ("surprised", 3.0), "wifi_lost": ("sad", 4.0),
                   "link_lost": ("confused", 3.0), "sensor_fault": ("confused", 3.0)}
SLEEPY_AFTER_S = 120


class Hub:
    def __init__(self, mode: str = config.ROBOT_MODE,
                 camera_url: Optional[str] = config.CAMERA_URL,
                 face_enabled: bool = config.FACE_ENABLED,
                 memory_db: Optional[Path] = config.MEMORY_DB,
                 sim_options: Optional[dict] = None):
        self.mode = "real" if mode == "real" else "sim"
        self.hub_id = uuid.uuid4().hex[:8]
        self.lock = threading.RLock()
        self.version = 0
        self._quit = threading.Event()

        # ---- body -----------------------------------------------------------
        self.world = World(config.SIM_ROOM_W, config.SIM_ROOM_H, config.SIM_ROBOT_LEN)
        self.pose: Pose = self.world.start_pose()
        self.trail: deque = deque(maxlen=400)
        self.sim = None
        self.sim_override = {"front": None, "rear": None}
        if self.mode == "sim":
            from sim_esp32 import MockESP32
            opts = dict(ms_per_meter=config.MS_PER_METER, ms_per_90_deg=config.MS_PER_90_DEG,
                        link_timeout_ms=int(config.ESP32_LINK_TIMEOUT_S * 1000),
                        tilt_confirm_ms=300, level_clear_ms=2000)
            opts.update(sim_options or {})
            self.sim = MockESP32(**opts).start()
            self.link = EspLink(self.sim.http_url, self.sim.serial_port,
                                on_event=self._on_esp_event, serial_boot_wait=0)
        else:
            self.link = EspLink(on_event=self._on_esp_event, on_boot=self._on_esp_boot)
        self.link.start()

        self.esp_online = False
        self.status: dict = {}
        self.sensors: dict = {}
        self.selftest: dict = {}
        self.led_state = "idle"
        self.led_manual: dict[str, bool] = {}
        self.active_move: Optional[dict] = None
        self.last_move: Optional[dict] = None
        self._move_lock = threading.Lock()

        # ---- face / mood ----------------------------------------------------------
        self.base_expr = "neutral"
        self.temp_expr: Optional[str] = None
        self.temp_until = 0.0
        self.gaze = {"x": 0.0, "y": 0.0}
        self.last_activity = time.monotonic()

        # ---- camera + face ID ----------------------------------------------------
        self.camera = None
        if camera_url:
            from camera_service import CameraService
            self.camera = CameraService(camera_url).start()
        self.face = None
        if face_enabled:
            try:
                from face_id import FaceID
                self.face = FaceID()
            except Exception:                    # noqa: BLE001
                log.exception("Face ID disabled")
        self.faces: list[dict] = []
        self._last_greet: dict[str, float] = {}
        self._last_face_ts = None

        # ---- memory (read-only view for the website) --------------------------------
        self.memory = None
        if memory_db:
            try:
                from memory import Memory
                self.memory = Memory(memory_db)
            except Exception:                    # noqa: BLE001
                log.exception("Memory view disabled")

        # ---- logs ------------------------------------------------------------------
        self.events: deque = deque(maxlen=200)
        self._next_event_id = 1
        self.chat: deque = deque(maxlen=30)

        for target, name in ((self._tick_loop, "hub-tick"), (self._poll_loop, "hub-poll"),
                             (self._events_loop, "hub-events"), (self._face_loop, "hub-face")):
            threading.Thread(target=target, name=name, daemon=True).start()
        self.add_event("hub_started", source="hub", mode=self.mode)

    # ==========================================================
    # small helpers
    # ==========================================================
    def bump(self) -> None:
        with self.lock:
            self.version += 1

    def touch(self) -> None:
        self.last_activity = time.monotonic()

    def add_event(self, etype: str, source: str = "hub", **fields) -> dict:
        with self.lock:
            ev = {"id": self._next_event_id, "ts": time.time(), "type": etype,
                  "source": source, **fields}
            self._next_event_id += 1
            self.events.append(ev)
            self.version += 1
        log.info("event %s %s", etype, {k: v for k, v in fields.items()})
        return ev

    def set_expression(self, name: str, seconds: Optional[float] = None) -> dict:
        if name not in EXPRESSIONS:
            return {"ok": False, "error": "bad_args",
                    "detail": "expression must be one of " + ", ".join(EXPRESSIONS)}
        with self.lock:
            if seconds and seconds > 0:
                self.temp_expr, self.temp_until = name, time.monotonic() + min(seconds, 60)
            else:
                self.base_expr, self.temp_expr = name, None
            self.version += 1
        self.touch()
        return {"ok": True, "expression": name}

    def expression(self) -> str:
        now = time.monotonic()
        st = self.status
        if st.get("tipped") or self.sensors.get("tipped"):
            return "dizzy"
        if self.temp_expr and now < self.temp_until:
            return self.temp_expr
        if st and st.get("wifi") is False:
            return "sad"
        if self.base_expr == "neutral" and now - self.last_activity > SLEEPY_AFTER_S:
            return "sleepy"
        return self.base_expr

    # ==========================================================
    # ESP32 events
    # ==========================================================
    def _on_esp_event(self, ev: dict) -> None:
        etype = ev.get("type", "?")
        fields = {k: v for k, v in ev.items() if k not in ("type", "id")}
        self.add_event(etype, source="esp32", esp_id=ev.get("id"), **fields)
        if etype in SAFE_EVENT_EXPR:
            name, secs = SAFE_EVENT_EXPR[etype]
            self.set_expression(name, secs)
        elif etype == "wifi_ok":
            self.set_expression("happy", 2)
        elif etype == "selftest":
            threading.Thread(target=self._refresh_selftest, daemon=True).start()

    def _on_esp_boot(self, line: str) -> None:
        self.add_event("esp_boot", source="esp32", line=line)
        threading.Thread(target=self._refresh_selftest, daemon=True).start()

    def _refresh_selftest(self) -> None:
        st = self.link.call("selftest")
        if st.get("ok"):
            with self.lock:
                self.selftest = st
                self.version += 1

    def _events_loop(self) -> None:
        while not self._quit.wait(config.EVENT_POLL_S):
            self.link.poll_events()

    # ==========================================================
    # status / sensors polling
    # ==========================================================
    def _poll_loop(self) -> None:
        last_selftest = 0.0
        while not self._quit.is_set():
            st = self.link.call("status")
            se = self.link.call("sensors") if st.get("ok") else {}
            with self.lock:
                was = self.esp_online
                self.esp_online = bool(st.get("ok"))
                if st.get("ok"):
                    self.status = st
                if se.get("ok"):
                    self.sensors = se
                self.version += 1
            if was != self.esp_online:
                self.add_event("esp_online" if self.esp_online else "esp_offline",
                               detail=st.get("detail", ""))
            if self.esp_online and time.monotonic() - last_selftest > 5:
                self._refresh_selftest()
                last_selftest = time.monotonic()
            self._quit.wait(0.25 if self.active_move else config.SENSOR_POLL_S)

    # ==========================================================
    # pose + simulator tick (20 Hz)
    # ==========================================================
    def _tick_loop(self) -> None:
        while not self._quit.wait(0.05):
            with self.lock:
                mv = self.active_move
                if mv and mv.get("t0") is not None:
                    el = (time.monotonic() - mv["t0"]) * 1000
                    el = min(el, mv["planned_ms"] or el)
                    p = apply_motion(mv["start_pose"], mv["action"], el,
                                     config.MS_PER_METER, config.MS_PER_90_DEG)
                    self.pose = self.world.clamp(p) if self.sim else p
                    mv["progress"] = round(el / mv["planned_ms"], 3) if mv["planned_ms"] else None
                    self._add_trail()
                    self.version += 1
                if self.sim is not None:
                    f = self.sim_override["front"]
                    r = self.sim_override["rear"]
                    self.sim.front_cm = f if f != "auto" and f is not None else \
                        self.world.distance_cm(self.pose)
                    self.sim.rear_cm = r if r != "auto" and r is not None else \
                        self.world.distance_cm(self.pose, rear=True)
                    if f == "none":
                        self.sim.front_cm = None
                    if r == "none":
                        self.sim.rear_cm = None
                if self.temp_expr and time.monotonic() >= self.temp_until:
                    self.temp_expr = None
                    self.version += 1

    def _add_trail(self) -> None:
        pt = (round(self.pose.x, 3), round(self.pose.y, 3))
        if not self.trail or self.trail[-1] != pt:
            self.trail.append(pt)

    # ==========================================================
    # moves
    # ==========================================================
    def run_move(self, cmd: str, args: dict) -> dict:
        """Blocking move/turn through EspLink, with virtual-robot animation."""
        if cmd not in ("move", "turn"):
            return {"ok": False, "error": "bad_args"}
        if not self._move_lock.acquire(blocking=False):
            res = {"ok": False, "cmd": cmd, "result": "refused", "error": "busy"}
            res["say"] = REFUSAL_SAY["busy"]
            return res
        self.touch()
        try:
            with self.lock:
                self.active_move = {"cmd": cmd, "args": args, "action": None, "t0": None,
                                    "planned_ms": None, "start_pose": self.pose,
                                    "progress": 0.0}
                self.version += 1

            def on_start(reply: dict) -> None:
                with self.lock:
                    self.active_move.update(action=reply.get("action"),
                                            planned_ms=reply.get("planned_ms") or
                                            reply.get("remaining_ms"),
                                            t0=time.monotonic(), move_id=reply.get("move_id"))
                    self.version += 1
                self.add_event("move_start", action=reply.get("action"),
                               planned_ms=reply.get("planned_ms"))

            res = self.link.execute_move(cmd, on_start=on_start, **args)
            self._finish_move(res)
            st = self.link.call("status")            # fresh "moving: false" right away
            if st.get("ok"):
                with self.lock:
                    self.status = st
            return res
        finally:
            with self.lock:
                self.active_move = None
                self.version += 1
            self._move_lock.release()

    def _finish_move(self, res: dict) -> None:
        with self.lock:
            mv = self.active_move or {}
            if mv.get("t0") is not None and res.get("elapsed_ms") is not None:
                p = apply_motion(mv["start_pose"], mv["action"], res["elapsed_ms"],
                                 config.MS_PER_METER, config.MS_PER_90_DEG)
                self.pose = self.world.clamp(p) if self.sim else p
                self._add_trail()
            self.last_move = {k: res.get(k) for k in
                              ("cmd", "result", "error", "action", "elapsed_ms", "planned_ms",
                               "travelled_m_estimate", "turned_deg_estimate", "detail")}
            self.version += 1
        result = res.get("result")
        if result == "refused":
            err = res.get("error", "unreachable")
            res["say"] = REFUSAL_SAY.get(err, "Sorry, I can't move right now.")
            self.set_expression("surprised" if err == "obstacle" else "sad", 4)
            self.add_event("move_refused", error=err, say=res["say"])
        elif result == "done":
            self.set_expression("happy", 1.5)
        elif result == "tilt":
            res["say"] = "I've tipped over!"
        elif result == "obstacle":
            res["say"] = "I stopped, there's something in my way."
        elif result in ("wifi_lost", "link_lost", "sensor_fault", "unknown"):
            self.set_expression("sad", 4)
        self.add_event("move_end", result=result, action=res.get("action"),
                       error=res.get("error"))

    def stop(self) -> dict:
        self.touch()
        res = self.link.stop()
        self.add_event("stop", ok=res.get("ok"))
        return res

    # ==========================================================
    # LEDs
    # ==========================================================
    def set_led_state(self, state: str) -> dict:
        if state not in LED_STATE_TO_EXPR:
            return {"ok": False, "error": "bad_args"}
        with self.lock:
            self.led_state = state
            self.led_manual.clear()
            self.base_expr = LED_STATE_TO_EXPR[state]
            self.version += 1
        self.touch()
        return self.link.call("led_state", state=state)

    def set_led(self, name: str, on: bool) -> dict:
        res = self.link.call("led", name=name, on=1 if on else 0)
        if res.get("ok"):
            with self.lock:
                self.led_manual[name] = bool(on)
                self.version += 1
        return res

    def leds(self) -> dict:
        st = self.status or {}
        moving = bool(st.get("moving")) or bool(self.active_move and self.active_move.get("t0"))
        red = st.get("red", "off") if self.esp_online else "off"
        out = {"yellow": False, "blue": False, "green": False, "red": red,
               "white_l": moving, "white_r": moving}
        if red == "off":
            out[{"listening": "yellow", "processing": "blue",
                 "speaking": "green"}.get(self.led_state, "none")] = True
            out.pop("none", None)
        for name, on in self.led_manual.items():
            if name == "white":
                out["white_l"] = out["white_r"] = on or moving
            elif name == "red":
                if red == "off":
                    out["red"] = "solid" if on else "off"
            elif red == "off":
                out[name] = on
        return out

    # ==========================================================
    # camera + faces
    # ==========================================================
    def _face_loop(self) -> None:
        import numpy as np
        try:
            import cv2
        except ImportError:
            return
        while not self._quit.wait(config.FACE_INTERVAL_S):
            if self.camera is None or self.face is None or not self.face.available:
                continue
            jpeg, ts = self.camera.latest()
            if jpeg is None:
                if self.faces:
                    with self.lock:
                        self.faces = []
                        self.version += 1
                continue
            if ts == self._last_face_ts:
                continue
            self._last_face_ts = ts
            img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
            try:
                faces = self.face.analyze(img)
            except Exception:                    # noqa: BLE001
                log.exception("face analysis failed")
                continue
            with self.lock:
                self.faces = faces
                if faces:
                    x, y, w, h = faces[0]["box"]
                    self.gaze = {"x": round((0.5 - (x + w / 2)) * 2, 2),
                                 "y": round(((y + h / 2) - 0.5) * 2, 2)}
                else:
                    self.gaze = {"x": 0.0, "y": 0.0}
                self.version += 1
            for f in faces:
                name = f.get("name")
                if not name:
                    continue
                self.touch()
                last = self._last_greet.get(name, -1e9)
                if time.monotonic() - last > config.FACE_GREET_COOLDOWN_S:
                    self._last_greet[name] = time.monotonic()
                    self.add_event("face_seen", name=name, similarity=f["similarity"])
                    self.set_expression("love", 3)

    def decode_upload(self, data: bytes):
        """Decode an uploaded image, downscale, return (bgr, jpeg) or (None, None)."""
        import cv2
        import numpy as np
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return None, None
        h, w = img.shape[:2]
        s = min(1.0, 1280 / max(h, w))
        if s < 1:
            img = cv2.resize(img, (int(w * s), int(h * s)))
        ok, enc = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
        return (img, enc.tobytes()) if ok else (None, None)

    def current_frame_bgr(self):
        if self.camera is None:
            return None
        jpeg, _ = self.camera.latest()
        if jpeg is None:
            return None
        import cv2
        import numpy as np
        return cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)

    # ==========================================================
    # simulator controls
    # ==========================================================
    def sim_control(self, body: dict) -> dict:
        if self.sim is None:
            return {"ok": False, "error": "not_sim", "detail": "only in sim mode"}
        s = self.sim
        for side in ("front", "rear"):
            key = f"{side}_cm"
            if key in body:
                v = body[key]
                self.sim_override[side] = (v if v in ("auto", "none", None)
                                           else max(0.0, min(400.0, float(v))))
                if v is None:
                    self.sim_override[side] = "auto"
        if "pitch" in body or "roll" in body:
            s.set_tilt(float(body.get("pitch", s.pitch)), float(body.get("roll", s.roll)))
        if "wifi" in body:
            s.set_wifi(bool(body["wifi"]))
        if "http_fault" in body:
            s.http_fault = body["http_fault"] or None
        if "selftest" in body:
            for k, v in body["selftest"].items():
                if k in ("usb", "bt", "us_front", "us_rear", "tilt", "wifi"):
                    s.st[k] = bool(v)
            threading.Thread(target=self._refresh_selftest, daemon=True).start()
        with self.lock:
            if body.get("reset_pose"):
                self.pose = self.world.start_pose()
                self.trail.clear()
            if body.get("clear_boxes"):
                self.world.boxes.clear()
            if "add_box" in body:
                b = body["add_box"]
                size = float(b.get("size", 0.3))
                self.world.boxes.append(Box(float(b["x"]) - size / 2, float(b["y"]) - size / 2,
                                            size, size))
            self.version += 1
        self.add_event("sim_change", detail=json.dumps(body)[:200])
        return {"ok": True}

    # ==========================================================
    # snapshot for the website
    # ==========================================================
    def snapshot(self) -> dict:
        with self.lock:
            mv = self.active_move
            return {
                "mode": self.mode, "hub_id": self.hub_id, "version": self.version,
                "esp_online": self.esp_online,
                "transport": self.link.mode, "last_transport": self.link.last_transport,
                "selftest": self.selftest, "status": self.status, "sensors": self.sensors,
                "leds": self.leds(), "led_state": self.led_state,
                "pose": self.pose.as_dict(), "trail": list(self.trail)[-200:],
                "world": self.world.as_dict() if self.sim else None,
                "active_move": ({k: mv.get(k) for k in ("cmd", "action", "planned_ms",
                                                         "progress", "args")}
                                if mv else None),
                "last_move": self.last_move,
                "expression": self.expression(), "gaze": self.gaze,
                "faces": self.faces,
                "people": self.face.people() if self.face and self.face.available else {},
                "face_error": (self.face.error if self.face else "disabled"),
                "camera": self.camera.status() if self.camera else {"connected": False,
                                                                     "error": "no camera configured"},
                "events": list(self.events)[-40:],
                "chat": list(self.chat),
                "sim": ({"override": self.sim_override, "http_fault": self.sim.http_fault,
                         "wifi": self.sim.wifi, "pitch": self.sim.pitch, "roll": self.sim.roll,
                         "selftest": dict(self.sim.st)} if self.sim else None),
                "config": {"ms_per_meter": config.MS_PER_METER,
                           "ms_per_90_deg": config.MS_PER_90_DEG,
                           "swap_left_right": config.SWAP_LEFT_RIGHT,
                           "user_name": config.USER_NAME},
            }

    def close(self) -> None:
        self._quit.set()
        try:
            self.link.stop()
        except Exception:                        # noqa: BLE001
            pass
        self.link.close()
        if self.camera:
            self.camera.stop()
        if self.sim:
            self.sim.stop_all()


# ============================================================
# web app (Starlette)
# ============================================================

def create_app(hub: Hub):
    from starlette.applications import Starlette
    from starlette.concurrency import run_in_threadpool
    from starlette.requests import Request
    from starlette.responses import (FileResponse, JSONResponse, Response,
                                     StreamingResponse)
    from starlette.routing import Mount, Route
    from starlette.staticfiles import StaticFiles

    async def body_json(request: Request) -> dict:
        try:
            data = await request.json()
            return data if isinstance(data, dict) else {}
        except Exception:                        # noqa: BLE001
            return {}

    def j(data, status=200):
        return JSONResponse(data, status_code=status)

    # ---- pages ---------------------------------------------------------------
    async def index(request):
        return FileResponse(WEB_DIR / "index.html")

    async def face_page(request):
        return FileResponse(WEB_DIR / "face.html")

    # ---- state -----------------------------------------------------------------
    async def state(request):
        return j(hub.snapshot())

    async def stream(request: Request):
        async def gen():
            last = -1
            yield "retry: 2000\n\n"
            while not hub._quit.is_set():
                if await request.is_disconnected():
                    break
                if hub.version != last:
                    last = hub.version
                    yield f"data: {json.dumps(hub.snapshot())}\n\n"
                await asyncio.sleep(0.1)
        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})

    async def events(request: Request):
        since = int(request.query_params.get("since", 0))
        with hub.lock:
            evs = [e for e in hub.events if e["id"] > since]
            latest = hub._next_event_id - 1
        return j({"ok": True, "hub_id": hub.hub_id, "latest": latest, "events": evs})

    # ---- robot -------------------------------------------------------------------
    async def move(request: Request):
        b = await body_json(request)
        cmd = request.path_params["kind"]
        if cmd == "move":
            args = {"dir": b.get("dir"), "m": b.get("m", 1.0)}
        elif cmd == "turn":
            args = {"dir": b.get("dir"), "deg": b.get("deg", 90)}
        else:
            return j({"ok": False, "error": "bad_args"}, 404)
        if b.get("wait", True):
            return j(await run_in_threadpool(hub.run_move, cmd, args))
        # fire-and-forget (website buttons): wait briefly for refusals
        box: dict = {}
        t = threading.Thread(target=lambda: box.setdefault("r", hub.run_move(cmd, args)),
                             daemon=True)
        t.start()
        await asyncio.sleep(0.15)
        for _ in range(10):
            if "r" in box:
                return j(box["r"])
            if hub.active_move and hub.active_move.get("t0"):
                break
            await asyncio.sleep(0.1)
        return j({"ok": True, "started": True, "cmd": cmd})

    async def stop(request):
        return j(await run_in_threadpool(hub.stop))

    async def esp_cmd(request: Request):
        """Read-only ESP32 queries: status, sensors, selftest."""
        cmd = request.path_params["cmd"]
        if cmd not in ("status", "sensors", "selftest"):
            return j({"ok": False, "error": "unknown_cmd"}, 404)
        res = await run_in_threadpool(hub.link.call, cmd)
        if cmd == "selftest" and res.get("ok"):
            with hub.lock:
                hub.selftest = res
        return j(res)

    async def led_state(request: Request):
        b = await body_json(request)
        return j(await run_in_threadpool(hub.set_led_state, str(b.get("state", ""))))

    async def led(request: Request):
        b = await body_json(request)
        return j(await run_in_threadpool(hub.set_led, str(b.get("name", "")),
                                         bool(b.get("on"))))

    async def expression(request: Request):
        b = await body_json(request)
        return j(hub.set_expression(str(b.get("name", "")), b.get("seconds")))

    async def speech(request: Request):
        b = await body_json(request)
        role = b.get("role") if b.get("role") in ("user", "max", "system") else "system"
        text = str(b.get("text", ""))[:500]
        if text:
            with hub.lock:
                hub.chat.append({"ts": time.time(), "role": role, "text": text})
                hub.version += 1
            hub.touch()
        return j({"ok": True})

    # ---- camera / faces ------------------------------------------------------------
    placeholder: dict = {}

    def offline_jpeg() -> bytes:
        if "jpg" not in placeholder:
            import cv2
            import numpy as np
            img = np.full((360, 640, 3), (40, 34, 30), np.uint8)
            cv2.putText(img, "Camera offline", (170, 170), cv2.FONT_HERSHEY_SIMPLEX, 1.2,
                        (220, 220, 220), 2, cv2.LINE_AA)
            cv2.putText(img, "upload a test photo to try face detection", (95, 215),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.65, (160, 160, 160), 1, cv2.LINE_AA)
            placeholder["jpg"] = cv2.imencode(".jpg", img)[1].tobytes()
        return placeholder["jpg"]

    async def camera_jpg(request):
        """Newest frame. X-Frame-Status: live | test | stale | none (placeholder),
        X-Frame-Age: seconds - so the vision tool never describes the placeholder."""
        jpeg, ts = hub.camera.latest() if hub.camera else (None, 0)
        if jpeg is None:
            status, age = "none", -1.0
        elif hub.camera.status().get("source") == "test_image":
            status, age = "test", 0.0
        else:
            age = max(0.0, time.time() - ts)
            status = "live" if age <= config.VISION_MAX_FRAME_AGE_S else "stale"
        return Response(jpeg or offline_jpeg(), media_type="image/jpeg",
                        headers={"Cache-Control": "no-store", "X-Frame-Status": status,
                                 "X-Frame-Age": f"{age:.1f}"})

    async def camera_mjpeg(request: Request):
        async def gen():
            last = object()
            while not hub._quit.is_set() and not await request.is_disconnected():
                jpeg, ts = hub.camera.latest() if hub.camera else (None, 0)
                if jpeg is None:
                    jpeg, ts = offline_jpeg(), "offline"
                if ts != last:
                    last = ts
                    yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " +
                           str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n")
                await asyncio.sleep(0.1)
        return StreamingResponse(gen(), media_type="multipart/x-mixed-replace; boundary=frame")

    async def capture(request):
        if hub.camera is None:
            return j({"ok": False, "error": "no_camera"})
        res = await run_in_threadpool(hub.camera.capture_now)
        if res.get("ok"):
            hub.add_event("capture", path=res["path"])
        return j(res)

    async def test_image(request: Request):
        if hub.camera is None:
            return j({"ok": False, "error": "no_camera"})
        if request.method == "DELETE":
            hub.camera.set_test_image(None)
            hub.bump()
            return j({"ok": True})
        data = await request.body()
        if len(data) > 15 * 1024 * 1024:
            return j({"ok": False, "error": "too_big"}, 413)
        img, jpeg = await run_in_threadpool(hub.decode_upload, data)
        if jpeg is None:
            return j({"ok": False, "error": "not_an_image"}, 400)
        hub.camera.set_test_image(jpeg)
        hub._last_face_ts = None
        hub.bump()
        return j({"ok": True})

    async def faces_enroll(request: Request):
        b = await body_json(request)
        name = str(b.get("name") or config.USER_NAME)
        if hub.face is None or not hub.face.available:
            return j({"ok": False, "error": "face_id_unavailable"})
        img = await run_in_threadpool(hub.current_frame_bgr)
        if img is None:
            return j({"ok": False, "error": "no_frame"})
        ok = await run_in_threadpool(hub.face.enroll, name, img)
        hub._last_face_ts = None
        hub.bump()
        return j({"ok": ok, "error": None if ok else "no_face_found", "name": name})

    async def faces_list(request):
        return j({"ok": True, "people": hub.face.people() if hub.face else {},
                  "visible": hub.faces})

    async def memory_view(request):
        if hub.memory is None:
            return j({"ok": False, "error": "memory_unavailable"})
        m = hub.memory
        return j({"ok": True, "facts": m.facts(), "summary": m.latest_summary(),
                  "messages": m.message_count()})

    async def sim(request: Request):
        b = await body_json(request)
        try:
            return j(await run_in_threadpool(hub.sim_control, b))
        except (ValueError, KeyError, TypeError) as exc:
            return j({"ok": False, "error": "bad_args", "detail": str(exc)}, 400)

    async def logs_view(request: Request):
        """Tail of a log: name=hub|voice (text lines) or timing (voice CSV rows)."""
        from logs import LOG_FILES, tail, tail_csv
        name = request.query_params.get("name", "hub")
        try:
            n = max(10, min(1000, int(request.query_params.get("lines", 300))))
        except ValueError:
            n = 300
        if name == "timing":
            rows = await run_in_threadpool(tail_csv, config.LOG_FILE, min(n, 200))
            return j({"ok": True, "name": name, "path": str(config.LOG_FILE), "rows": rows})
        path = LOG_FILES.get(name)
        if path is None:
            return j({"ok": False, "error": "bad_args", "detail": "name=hub|voice|timing"}, 400)
        lines = await run_in_threadpool(tail, path, n)
        return j({"ok": True, "name": name, "path": str(path), "exists": path.exists(),
                  "lines": lines})

    routes = [
        Route("/", index), Route("/face", face_page),
        Route("/api/logs", logs_view),
        Route("/api/state", state), Route("/api/stream", stream),
        Route("/api/events", events),
        Route("/api/robot/{kind:str}", move, methods=["POST"]),
        Route("/api/stop", stop, methods=["POST"]),
        Route("/api/esp/{cmd:str}", esp_cmd),
        Route("/api/led_state", led_state, methods=["POST"]),
        Route("/api/led", led, methods=["POST"]),
        Route("/api/expression", expression, methods=["POST"]),
        Route("/api/speech", speech, methods=["POST"]),
        Route("/api/camera.jpg", camera_jpg), Route("/api/camera.mjpg", camera_mjpeg),
        Route("/api/camera/capture", capture, methods=["POST"]),
        Route("/api/camera/test_image", test_image, methods=["POST", "DELETE"]),
        Route("/api/faces", faces_list),
        Route("/api/faces/enroll", faces_enroll, methods=["POST"]),
        Route("/api/memory", memory_view),
        Route("/api/sim", sim, methods=["POST"]),
        Mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static"),
    ]
    return Starlette(routes=routes)


def main() -> None:
    ap = argparse.ArgumentParser(description="MAX ROBO hub + website")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--sim", action="store_true", help="virtual ESP32 (no hardware)")
    g.add_argument("--real", action="store_true", help="real ESP32")
    ap.add_argument("--port", type=int, default=config.HUB_PORT)
    ap.add_argument("--no-camera", action="store_true")
    a = ap.parse_args()
    from logs import setup_logging
    log_path = setup_logging("hub")
    try:
        os.nice(10)      # the voice loop (speech, TTS) gets the CPU first
    except OSError:
        pass
    mode = "sim" if a.sim else "real" if a.real else config.ROBOT_MODE
    hub = Hub(mode=mode, camera_url=None if a.no_camera else (config.CAMERA_URL or None))
    import uvicorn
    print(f"\nMAX ROBO hub ({hub.mode.upper()} mode) on http://{config.HUB_HOST}:{a.port}")
    print(f"  dashboard : http://<this-pi-ip>:{a.port}/")
    print(f"  face only : http://<this-pi-ip>:{a.port}/face")
    print(f"  log file  : {log_path}\n")
    try:
        # open browser tabs keep the live streams open forever: don't wait for them
        uvicorn.run(create_app(hub), host=config.HUB_HOST, port=a.port, log_level="warning",
                    timeout_graceful_shutdown=2)
    finally:
        hub.close()


if __name__ == "__main__":
    main()
