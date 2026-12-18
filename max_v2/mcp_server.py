"""
mcp_server.py - MAX ROBO's tools for the LLM (Model Context Protocol, stdio).

ALL command routing lives here: the LLM decides which tool to call; there is no
keyword/regex routing anywhere else (the one documented exception is the
spoken word "stop", see voice_loop.py).

The tools talk to robot_hub.py over HTTP (the hub owns the ESP32 link, camera
and face ID - only one process may own the USB serial port and the camera).

Launched by voice_loop.py as a subprocess. Works with any MCP client, e.g.
Claude Desktop / Claude Code:
    command: /home/rinku/max-robo/.venv/bin/python
    args:    ["/home/rinku/max-robo/max_v2/mcp_server.py"]
(robot_hub.py must be running.)

Uses mcp 2.x, where FastMCP was renamed MCPServer.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import config                                   # noqa: E402
from hub_client import HubClient                # noqa: E402
from mcp.server.mcpserver import MCPServer      # noqa: E402

# stdout is the MCP channel: logs MUST go to stderr (warnings) and data/logs/mcp.log
from logs import setup_logging      # noqa: E402
setup_logging("mcp", level=logging.INFO, console_level=logging.WARNING)
log = logging.getLogger("mcp_server")


def _logged(fn):
    """Log every tool call + result to mcp.log."""
    import functools
    import json as _json

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        t0 = __import__("time").monotonic()
        res = fn(*a, **kw)
        log.info("%s(%s) -> %s  [%.2fs]", fn.__name__,
                 ", ".join([repr(x) for x in a] + [f"{k}={v!r}" for k, v in kw.items()]),
                 _json.dumps(res)[:300], __import__("time").monotonic() - t0)
        return res
    return wrapper

hub = HubClient(config.HUB_URL)
_memory = None

COLORS = ("yellow", "blue", "green", "red", "white")
EXPRESSIONS = ("neutral", "happy", "excited", "love", "wink", "listening", "thinking",
               "speaking", "sad", "surprised", "scared", "angry", "confused", "sleepy",
               "dizzy")

mcp = MCPServer(
    name="max-robo",
    instructions=(
        "Tools for MAX ROBO, a small 4-wheel home robot with a face screen, a camera, "
        "front and rear ultrasonic sensors and a tilt sensor. Moves are timed (no wheel "
        "encoders), so distances are estimates. If a move tool returns ok=false, tell the "
        "user briefly why, using the 'say' field when present."),
)


def memory():
    global _memory
    if _memory is None:
        from memory import Memory
        _memory = Memory(config.MEMORY_DB)
    return _memory


def _move(cmd: str, **args) -> dict:
    if cmd == "move":
        units = args["m"] * config.MS_PER_METER
    else:
        units = args["deg"] / 90 * config.MS_PER_90_DEG
    res = hub.move(cmd, timeout=units / 1000 + 12, **args)
    keep = ("ok", "result", "error", "say", "action", "travelled_m_estimate",
            "turned_deg_estimate", "requested_m", "requested_deg", "detail")
    out = {k: res[k] for k in keep if k in res and res[k] is not None}
    if res.get("error") == "hub_unreachable":
        out["say"] = "Sorry, I can't reach my body right now."
    return out


def _check_distance(distance_m: float) -> str | None:
    if not isinstance(distance_m, (int, float)) or distance_m <= 0:
        return "distance_m must be a positive number of metres"
    if distance_m > config.MAX_MOVE_M:
        return f"distance_m must be at most {config.MAX_MOVE_M} m"
    return None


# ============================================================
# movement
# ============================================================

@mcp.tool(description=(
    f"Drive forward in a straight line, then stop. distance_m: metres, 0.05 to "
    f"{config.MAX_MOVE_M:g} (default 1). Blocks until the move ends and returns how it "
    "ended: result is 'done', 'obstacle' (something in front), 'tilt' (tipped over), "
    "'link_lost', 'wifi_lost', 'stopped' or 'refused' (with error + a 'say' sentence)."))
@_logged
def move_forward(distance_m: float = 1.0) -> dict:
    """Drive forward in a straight line, then stop (description set above). Blocks until the move ends and returns how it ended: result is
    'done', 'obstacle' (something in front), 'tilt' (tipped over), 'link_lost',
    'wifi_lost', 'stopped' or 'refused' (with error + a 'say' sentence)."""
    err = _check_distance(distance_m)
    if err:
        return {"ok": False, "error": "bad_args", "detail": err}
    return _move("move", dir="forward", m=round(max(0.05, distance_m), 2))


@mcp.tool(description=(
    f"Drive backward (reverse) in a straight line, then stop. distance_m: metres, "
    f"0.05 to {config.MAX_MOVE_M:g} (default 1). Uses the rear ultrasonic sensor for "
    "obstacles. Returns how the move ended, like move_forward."))
@_logged
def move_backward(distance_m: float = 1.0) -> dict:
    """Drive backward (reverse) in a straight line, then stop (description set above). Uses the rear ultrasonic sensor for obstacles.
    Returns how the move ended, like move_forward."""
    err = _check_distance(distance_m)
    if err:
        return {"ok": False, "error": "bad_args", "detail": err}
    return _move("move", dir="backward", m=round(max(0.05, distance_m), 2))


@mcp.tool()
@_logged
def turn_left(degrees: int = 90) -> dict:
    """Turn left (anticlockwise) in place by `degrees` (1 to 360, default 90),
    then stop. Returns how the turn ended."""
    if not 1 <= int(degrees) <= config.MAX_TURN_DEG:
        return {"ok": False, "error": "bad_args", "detail": "degrees must be 1..360"}
    return _move("turn", dir="left", deg=int(degrees))


@mcp.tool()
@_logged
def turn_right(degrees: int = 90) -> dict:
    """Turn right (clockwise) in place by `degrees` (1 to 360, default 90),
    then stop. Returns how the turn ended."""
    if not 1 <= int(degrees) <= config.MAX_TURN_DEG:
        return {"ok": False, "error": "bad_args", "detail": "degrees must be 1..360"}
    return _move("turn", dir="right", deg=int(degrees))


@mcp.tool()
@_logged
def stop() -> dict:
    """Stop all motors immediately. Always allowed, even while another move is running."""
    res = hub.stop()
    return {"ok": bool(res.get("ok")), "was_moving": res.get("was_moving"),
            **({"error": res.get("error")} if not res.get("ok") else {})}


# ============================================================
# face, LEDs
# ============================================================

@mcp.tool()
@_logged
def set_expression(expression: str, seconds: float = 4.0) -> dict:
    """Show a facial expression on Max's face screen for a few seconds.
    expression: neutral, happy, excited, love, wink, listening, thinking, speaking,
    sad, surprised, scared, angry, confused, sleepy or dizzy. Use it to react
    emotionally (e.g. 'happy' for good news, 'love' when complimented)."""
    if expression not in EXPRESSIONS:
        return {"ok": False, "error": "bad_args", "detail": "unknown expression"}
    return hub.post("/api/expression", {"name": expression,
                                        "seconds": max(1.0, min(float(seconds), 30.0))})


@mcp.tool()
@_logged
def set_led(color: str, on: bool) -> dict:
    """Switch one of the robot's LEDs on or off (for testing). color: yellow, blue,
    green, red or white (both headlights). The next voice state change resets it.
    Safety red (Wi-Fi lost / tipped) can't be switched off."""
    color = color.lower().strip()
    if color not in COLORS:
        return {"ok": False, "error": "bad_args", "detail": "color must be " + ", ".join(COLORS)}
    return hub.post("/api/led", {"name": color, "on": bool(on)})


# ============================================================
# sensing
# ============================================================

@mcp.tool()
@_logged
def get_sensor_data() -> dict:
    """Current sensor readings: front/rear distance in cm (None = nothing detected
    or sensor fault), pitch/roll tilt in degrees, whether tipped over, Wi-Fi
    signal strength and whether the robot is moving."""
    st = hub.get("/api/state")
    if st.get("ok") is False:
        return st
    se, s = st.get("sensors") or {}, st.get("status") or {}
    return {"ok": bool(st.get("esp_online")),
            "front_cm": se.get("front_cm"), "rear_cm": se.get("rear_cm"),
            "pitch_deg": se.get("pitch"), "roll_deg": se.get("roll"),
            "tipped": se.get("tipped"), "battery_v": se.get("battery_v"),
            "wifi": s.get("wifi"), "wifi_rssi_dbm": s.get("rssi"),
            "moving": s.get("moving"), "action": s.get("action")}


@mcp.tool()
@_logged
def get_robot_status() -> dict:
    """Overall robot health: whether the body (ESP32) is online, the boot
    self-test result (and whether moving is allowed), link type (Wi-Fi or USB),
    current/last move, camera state and the current facial expression."""
    st = hub.get("/api/state")
    if st.get("ok") is False:
        return st
    t = st.get("selftest") or {}
    failed = [k for k in ("wifi", "usb", "bt", "tilt") if t.get(k) is False]
    us = t.get("ultrasonic") or {}
    failed += [f"ultrasonic_{k}" for k in ("front", "rear") if us.get(k) is False]
    return {"ok": True, "mode": st.get("mode"), "body_online": st.get("esp_online"),
            "selftest_passed": t.get("passed"), "moves_allowed": t.get("moves_allowed"),
            "failed_checks": failed, "link": st.get("transport"),
            "moving": (st.get("status") or {}).get("moving"),
            "last_move": st.get("last_move"), "expression": st.get("expression"),
            "camera_connected": (st.get("camera") or {}).get("connected"),
            "tipped": (st.get("status") or {}).get("tipped")}


@mcp.tool()
@_logged
def capture_image() -> dict:
    """Only SAVES a photo file from the camera (returns its path and timestamp).
    It does not look at it - to see or describe anything, use `look`."""
    return hub.post("/api/camera/capture", timeout=5)


@mcp.tool()
@_logged
def look(question: str = "What do you see?") -> dict:
    """Use your camera eyes: look at what is in front of you right now and answer
    `question` about it. Use this for ANY question about what you see: 'what do
    you see', 'describe the room', 'what am I holding', 'what colour is my shirt',
    'read this', 'how many people', 'is the door open', 'what's in front of you'.
    Returns a spoken-style description, the names of recognised people and
    whether the picture is live."""
    jpeg, headers = hub.get_bytes("/api/camera.jpg", timeout=5)
    h = {k.lower(): v for k, v in headers.items()}
    if jpeg is None:
        return {"ok": False, "error": "hub_unreachable",
                "say": "Sorry, I can't reach my camera right now."}
    status = h.get("x-frame-status", "live")
    if status in ("none", "stale"):
        return {"ok": False, "error": "camera_offline", "frame_status": status,
                "say": "My camera isn't sending pictures right now, so I can't see anything."}
    faces = hub.get("/api/faces")
    visible = faces.get("visible") or [] if faces.get("ok") else []
    people = [f["name"] for f in visible if f.get("name")]
    unknown = sum(1 for f in visible if not f.get("name"))
    from vision import describe
    res = describe(jpeg, question, people, unknown)
    res.update({"people_recognised": people, "unknown_faces": unknown,
                "picture": "test photo" if status == "test" else "live camera"})
    return res


@mcp.tool()
@_logged
def who_do_you_see() -> dict:
    """Quick, private check of WHO is in view (on-robot face recognition only,
    no picture leaves the robot): names of known people and count of unknown faces.
    For describing anything else in the scene, use `look`."""
    res = hub.get("/api/faces")
    if not res.get("ok"):
        return res
    vis = res.get("visible") or []
    return {"ok": True, "faces_visible": len(vis),
            "known_people_visible": [f["name"] for f in vis if f.get("name")],
            "unknown_faces": sum(1 for f in vis if not f.get("name")),
            "people_max_knows": list((res.get("people") or {}).keys())}


# ============================================================
# memory
# ============================================================

@mcp.tool()
@_logged
def remember_fact(fact: str) -> dict:
    """Store a lasting fact about the user, e.g. 'User's favourite colour is blue'.
    Use when the user says 'remember that...'. Never store passwords, PINs,
    keys or card numbers."""
    return memory().add_fact(fact, source="user")


@mcp.tool()
@_logged
def recall(query: str) -> dict:
    """Search older conversations for keywords (e.g. 'birthday', 'trip').
    Returns up to 3 matching snippets with dates."""
    hits = memory().recall(query, exclude_recent=False)
    return {"ok": True, "matches": hits}


@mcp.tool()
@_logged
def forget_fact(query: str) -> dict:
    """Forget the stored fact(s) that best match `query`. Use for 'forget that...'."""
    return memory().forget_fact(query)


@mcp.tool()
@_logged
def what_do_you_remember() -> dict:
    """Everything Max remembers about the user: stored facts and a summary of
    past conversations. Use for 'what do you remember about me?'."""
    m = memory()
    return {"ok": True, "facts": m.facts(), "summary": m.latest_summary()}


if __name__ == "__main__":
    mcp.run()          # stdio transport
