"""robot_hub.py (sim mode, real HTTP server) + mcp_server.py tools on top of it."""
import asyncio
import json
import threading
import time

import pytest
import requests

import config
from conftest import free_port


@pytest.fixture(scope="module")
def hub_url(tmp_path_factory):
    import uvicorn
    mp = pytest.MonkeyPatch()
    mp.setattr(config, "MS_PER_METER", 400)          # fast virtual robot
    mp.setattr(config, "MS_PER_90_DEG", 200)
    from robot_hub import Hub, create_app
    hub = Hub(mode="sim", camera_url=None, face_enabled=False,
              memory_db=tmp_path_factory.mktemp("mem") / "m.db",
              sim_options={"tilt_confirm_ms": 100, "level_clear_ms": 300})
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(create_app(hub), host="127.0.0.1", port=port,
                                           log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if requests.get(url + "/api/state", timeout=1).json().get("esp_online"):
                break
        except requests.RequestException:
            pass
        time.sleep(0.05)
    hub._test = True
    yield url, hub
    server.should_exit = True
    hub.close()
    mp.undo()


@pytest.fixture
def tools(hub_url, tmp_path):
    url, hub = hub_url
    import mcp_server
    from hub_client import HubClient
    from memory import Memory
    mcp_server.hub = HubClient(url)
    mcp_server._memory = Memory(tmp_path / "facts.db")
    # clean robot state for each test
    hub.sim_control({"reset_pose": True, "front_cm": "auto", "rear_cm": "auto",
                     "pitch": 0, "roll": 0, "wifi": True, "http_fault": None,
                     "selftest": {"bt": True, "usb": True, "tilt": True}})
    time.sleep(0.4)
    return mcp_server, hub


def state(url):
    return requests.get(url + "/api/state", timeout=2).json()


def test_pages_and_state(hub_url):
    url, _ = hub_url
    for p in ("/", "/face", "/static/app.js", "/static/face.js", "/static/style.css"):
        assert requests.get(url + p, timeout=2).status_code == 200
    s = state(url)
    assert s["mode"] == "sim" and s["esp_online"] and s["selftest"]["passed"]
    assert s["world"]["boxes"] and s["expression"]


def test_move_tool_moves_virtual_robot(tools, hub_url):
    m, hub = tools
    url, _ = hub_url
    x0 = state(url)["pose"]["x"]
    r = m.move_forward(0.5)
    assert r["ok"] and r["result"] == "done" and r["travelled_m_estimate"] == 0.5
    assert state(url)["pose"]["x"] == pytest.approx(x0 + 0.5, abs=0.02)
    r = m.turn_left(90)
    assert r["result"] == "done"
    assert state(url)["pose"]["heading"] == pytest.approx(90, abs=1)


def test_selftest_failed_refuses_with_sorry_and_sad_face(tools, hub_url):
    m, hub = tools
    url, _ = hub_url
    hub.sim_control({"selftest": {"bt": False}})
    time.sleep(0.3)
    r = m.move_forward(1.0)
    assert r["ok"] is False and r["error"] == "selftest_failed"
    assert r["say"].startswith("Sorry, I can't move")
    assert state(url)["expression"] == "sad"
    st = m.get_robot_status()
    assert st["selftest_passed"] is False and "bt" in st["failed_checks"]
    assert m.stop()["ok"]                                       # stop still works


def test_driving_into_wall_stops_with_obstacle(tools, hub_url):
    m, hub = tools
    url, _ = hub_url
    # robot starts at the room centre facing +x; the wall is 2 m away
    r = m.move_forward(3.0)
    assert r["result"] == "obstacle" and r["ok"] is False
    assert 1.4 < r["travelled_m_estimate"] < 2.0
    assert state(url)["expression"] == "surprised"
    evs = requests.get(url + "/api/events", params={"since": 0}, timeout=2).json()["events"]
    assert any(e["type"] == "obstacle" and e["source"] == "esp32" for e in evs)


def test_tilt_shows_dizzy_and_blocks_moves(tools, hub_url):
    m, hub = tools
    url, _ = hub_url
    hub.sim_control({"pitch": 70})
    time.sleep(0.4)
    assert state(url)["expression"] == "dizzy"
    assert m.turn_right(90)["error"] == "tipped"
    assert m.get_sensor_data()["tipped"] is True
    hub.sim_control({"pitch": 0})
    time.sleep(0.8)
    assert m.turn_right(30)["result"] == "done"


def test_busy_and_stop_during_move(tools, hub_url):
    m, hub = tools
    hub.sim_control({"front_cm": 150})                          # no wall in the way
    box = {}
    t = threading.Thread(target=lambda: box.setdefault("r", m.move_forward(2.0)))
    t.start()
    time.sleep(0.3)
    assert m.move_backward(1.0)["error"] == "busy"              # hub guard, no ESP32 call
    assert m.stop()["ok"]
    t.join()
    assert box["r"]["result"] == "stopped"


def test_leds_and_expressions(tools, hub_url):
    m, hub = tools
    url, _ = hub_url
    requests.post(url + "/api/led_state", json={"state": "listening"}, timeout=2)
    time.sleep(0.6)
    s = state(url)
    assert s["leds"]["yellow"] and s["expression"] == "listening"
    assert m.set_led("blue", True)["ok"]
    assert state(url)["leds"]["blue"] is True
    assert m.set_expression("love", 2)["ok"] and state(url)["expression"] == "love"
    assert m.set_expression("banana")["error"] == "bad_args"
    requests.post(url + "/api/led_state", json={"state": "idle"}, timeout=2)


def test_memory_tools(tools):
    m, _ = tools
    assert m.remember_fact("User's favourite food is dosa")["ok"]
    assert "dosa" in json.dumps(m.what_do_you_remember())
    assert m.remember_fact("my bank password is 1234")["ok"] is False
    assert m.forget_fact("dosa")["ok"]
    assert m.what_do_you_remember()["facts"] == []


def test_bad_args(tools):
    m, _ = tools
    assert m.move_forward(-1)["error"] == "bad_args"
    assert m.move_forward(config.MAX_MOVE_M + 0.5)["error"] == "bad_args"
    assert m.turn_left(0)["error"] == "bad_args"
    assert m.set_led("purple", True)["error"] == "bad_args"


def test_over_real_mcp_protocol(tools):
    """List and call tools through an in-process MCP client session."""
    m, _ = tools
    from mcp import Client

    async def run():
        async with Client(m.mcp) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            assert {"move_forward", "stop", "capture_image", "remember_fact",
                    "who_do_you_see", "set_expression"} <= names
            r = await c.call_tool("turn_left", {"degrees": 45})
            return json.loads(r.content[0].text)
    res = asyncio.run(run())
    assert res["result"] == "done"


def test_hub_unreachable_is_reported_not_raised():
    import mcp_server
    from hub_client import HubClient
    mcp_server.hub = HubClient(f"http://127.0.0.1:{free_port()}", timeout=0.5)
    r = mcp_server.move_forward(1.0)
    assert r["ok"] is False and r["error"] == "hub_unreachable" and "say" in r
    assert mcp_server.get_sensor_data()["ok"] is False


def test_look_says_camera_offline(tools):
    """No camera frame -> honest 'can't see', never a description of the placeholder."""
    m, _ = tools
    r = m.look("what do you see?")
    assert r["ok"] is False and r["error"] == "camera_offline" and "can't see" in r["say"]


def test_look_sends_frame_and_names_to_vision(tools, monkeypatch):
    m, _ = tools
    import vision
    seen = {}

    def fake_describe(jpeg, question, people, unknown):
        seen.update(jpeg=jpeg, question=question, people=people, unknown=unknown)
        return {"ok": True, "description": "I see you, Rinku, holding a phone."}
    monkeypatch.setattr(vision, "describe", fake_describe)
    monkeypatch.setattr(m.hub, "get_bytes",
                        lambda path, timeout=None: (b"\xff\xd8jpeg\xff\xd9",
                                                    {"X-Frame-Status": "live"}))
    monkeypatch.setattr(m.hub, "get", lambda path, **kw: {
        "ok": True, "visible": [{"name": "Rinku"}, {"name": None}]})
    r = m.look("what am I holding?")
    assert r["ok"] and r["description"].startswith("I see you")
    assert seen["people"] == ["Rinku"] and seen["unknown"] == 1
    assert seen["question"] == "what am I holding?" and r["picture"] == "live camera"


def test_vision_disabled_and_errors_never_raise(monkeypatch):
    import vision
    monkeypatch.setattr(config, "VISION_ENABLED", False)
    assert vision.describe(b"x", "hi")["error"] == "vision_disabled"
    monkeypatch.setattr(config, "VISION_ENABLED", True)

    class Boom:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    raise RuntimeError("model does not support image input")
    monkeypatch.setattr(vision, "_llm", lambda: Boom)
    r = vision.describe(b"x", "hi")
    assert r["ok"] is False and "VISION_MODEL" in r["hint"]
