"""EspLink against the mock ESP32: no hardware needed.

Run:  cd ~/max-robo && .venv/bin/python -m pytest -v
"""
import threading
import time

from conftest import free_port, make_link
from esp_link import EspLink


def wait_until(pred, timeout=2.0, step=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return False


def run_in_thread(fn, *a, **kw):
    box = {}
    t = threading.Thread(target=lambda: box.setdefault("r", fn(*a, **kw)))
    t.start()
    return t, box


# ------------------------------------------------------------------ basics
def test_selftest_and_status_over_http(esp, link):
    st = link.call("selftest")
    assert st["ok"] and st["passed"] and st["moves_allowed"]
    assert link.last_transport == "http"
    s = link.call("status")
    assert s["ok"] and s["moving"] is False and s["last_result"] is None


def test_serial_only_link(esp):
    lk = make_link(esp, http=False)
    try:
        st = lk.call("selftest")
        assert st["ok"] and st["passed"]
        assert lk.last_transport == "serial"
    finally:
        lk.close()


def test_bad_args_and_unknown_cmd(esp, link):
    assert link.call("move", dir="sideways")["error"] == "bad_args"
    assert link.call("turn", dir="left", deg=999)["error"] == "bad_args"
    assert link.call("dance")["error"] == "unknown_cmd"


# ------------------------------------------------------------------ moves
def test_move_runs_to_done(esp, link):
    r = link.execute_move("move", dir="forward", m=1.0)
    assert r["ok"] and r["result"] == "done"
    assert r["travelled_m_estimate"] == 1.0
    assert esp.motor_starts == 1


def test_turn_runs_to_done(esp, link):
    r = link.execute_move("turn", dir="left", deg=90)
    assert r["result"] == "done" and r["action"] == "turn_left"
    assert r["turned_deg_estimate"] == 90


def test_busy_pi_side_and_esp_side(esp, link):
    t, box = run_in_thread(link.execute_move, "move", dir="forward", m=2.0)
    assert wait_until(lambda: esp.move is not None)
    # Pi-side guard: a second move never reaches the ESP32
    sent_before = len(esp.commands)
    r2 = link.execute_move("turn", dir="right")
    assert r2["error"] == "busy" and r2["result"] == "refused"
    assert not any(c[1] == "turn" for c in esp.commands[sent_before:])
    # ESP-side guard: a raw move is refused with busy
    assert link.call("move", dir="backward")["error"] == "busy"
    t.join()
    assert box["r"]["result"] == "done"
    assert esp.motor_starts == 1


# ------------------------------------------------------------------ stop
def test_stop_during_move(esp, link):
    t, box = run_in_thread(link.execute_move, "move", dir="forward", m=3.0)
    assert wait_until(lambda: esp.move is not None)
    time.sleep(0.3)
    assert link.stop()["ok"]
    t.join()
    r = box["r"]
    assert r["result"] == "stopped" and not r["ok"]
    assert 0 < r["travelled_m_estimate"] < 3.0


def test_stop_always_accepted(esp, link):
    """stop works when tipped, self-test failed and Wi-Fi lost (via serial)."""
    esp.set_tilt(60)
    assert wait_until(lambda: esp.tipped)
    assert link.stop()["ok"]
    esp.st["bt"] = False                      # self-test now failing
    assert link.call("move", dir="forward")["error"] == "selftest_failed"
    assert link.stop()["ok"]
    esp.st["bt"] = True
    esp.set_tilt(0)
    esp.set_wifi(False)
    r = link.stop()
    assert r["ok"] and link.last_transport == "serial"


# ------------------------------------------------------------------ obstacle
def test_obstacle_refuses_start(esp, link):
    esp.front_cm = 12
    r = link.execute_move("move", dir="forward")
    assert r["result"] == "refused" and r["error"] == "obstacle"
    assert esp.motor_starts == 0
    # backward uses the rear sensor; turns don't check by default
    assert link.execute_move("move", dir="backward", m=0.2)["result"] == "done"
    assert link.execute_move("turn", dir="left", deg=45)["result"] == "done"


def test_obstacle_during_move(esp, link):
    t, box = run_in_thread(link.execute_move, "move", dir="forward", m=2.0)
    assert wait_until(lambda: esp.move is not None)
    time.sleep(0.25)
    esp.front_cm = 15
    t.join()
    r = box["r"]
    assert r["result"] == "obstacle" and not r["ok"]
    assert 0 < r["travelled_m_estimate"] < 2.0
    # the event arrives (serial push and/or poll) exactly once
    link.poll_events()
    obstacles = [e for e in link.events if e["type"] == "obstacle"]
    assert len(obstacles) == 1 and obstacles[0]["cm"] == 15


def test_sensor_fault_during_move(esp, link):
    t, box = run_in_thread(link.execute_move, "move", dir="backward", m=2.0)
    assert wait_until(lambda: esp.move is not None)
    esp.rear_cm = None                        # three bad readings in a row
    t.join()
    assert box["r"]["result"] == "sensor_fault"


# ------------------------------------------------------------------ tilt
def test_tipped_stops_move_and_latches(esp, link):
    t, box = run_in_thread(link.execute_move, "move", dir="forward", m=3.0)
    assert wait_until(lambda: esp.move is not None)
    esp.set_tilt(50, 0)
    t.join()
    assert box["r"]["result"] == "tilt"
    assert link.call("move", dir="forward")["error"] == "tipped"
    link.poll_events()
    assert any(e["type"] == "tipped" for e in link.events)
    # level again: latch clears after level_clear_ms
    esp.set_tilt(0, 0)
    assert wait_until(lambda: not link.call("status")["tipped"], timeout=2)
    assert link.execute_move("turn", dir="right", deg=30)["result"] == "done"


def test_short_tilt_spike_is_ignored(esp, link):
    esp.set_tilt(50)
    time.sleep(0.03)                          # shorter than tilt_confirm_ms
    esp.set_tilt(0)
    time.sleep(0.15)
    assert not esp.tipped


# ------------------------------------------------------------------ Wi-Fi
def test_wifi_lost_during_move(esp, link):
    t, box = run_in_thread(link.execute_move, "move", dir="forward", m=3.0)
    assert wait_until(lambda: esp.move is not None)
    time.sleep(0.2)
    esp.set_wifi(False)
    t.join()
    assert box["r"]["result"] == "wifi_lost"
    assert box["r"]["transport"] == "serial"   # finished over the fallback
    assert any(e["type"] == "wifi_lost" for e in link.events)  # pushed on serial
    # moves refused over USB while Wi-Fi is down
    r = link.call("move", dir="forward")
    assert r["error"] == "wifi_lost" and link.last_transport == "serial"
    # Wi-Fi back: moves allowed again
    esp.set_wifi(True)
    assert wait_until(lambda: link.call("move", dir="forward", m=0.1).get("ok"), timeout=3)


def test_usb_moves_allowed_without_wifi_when_configured(esp, link):
    esp.allow_usb_moves_without_wifi = True
    esp.set_wifi(False)
    r = link.call("move", dir="forward", m=0.1)
    assert r["ok"] and link.last_transport == "serial"


# ------------------------------------------------------------------ fallback
def test_fallback_to_serial_and_back(esp, link):
    esp.http_fault = "hang"
    for _ in range(3):
        r = link.call("status")
        assert r["ok"] and link.last_transport == "serial"   # same call retried
    assert link.mode == "serial"
    # while on serial and no probe due, HTTP is not tried (no 0.3 s penalty)
    t0 = time.monotonic()
    link.call("status")
    assert time.monotonic() - t0 < 0.2
    # HTTP healthy again -> the next probe switches back
    esp.http_fault = None
    time.sleep(0.6)
    link.call("status")
    assert link.mode == "http" and link.last_transport == "http"


def test_moves_keep_running_through_http_outage(esp, link):
    """Pings fall back to serial at once, so the 0.6 s link timeout never fires."""
    t, box = run_in_thread(link.execute_move, "move", dir="forward", m=2.5)
    assert wait_until(lambda: esp.move is not None)
    esp.http_fault = "hang"
    t.join()
    assert box["r"]["result"] == "done"


def test_lost_http_reply_does_not_double_move(esp, link):
    esp.http_fault = "drop_reply"             # ESP32 runs it, reply never arrives
    r = link.call("move", dir="forward", m=1.0)
    assert r["ok"] and r.get("recovered")
    assert esp.motor_starts == 1              # NOT sent again over serial
    esp.http_fault = None
    link.stop()


def test_link_lost_when_pi_goes_silent(esp, link):
    r = link.call("move", dir="forward", m=3.0)    # no execute_move -> no pings
    assert r["ok"]
    assert wait_until(lambda: esp.move is None, timeout=2)
    assert link.call("status")["last_result"]["reason"] == "link_lost"


# ------------------------------------------------------------------ robustness
def test_unreachable_never_raises():
    lk = EspLink(f"http://127.0.0.1:{free_port()}", "/dev/does-not-exist",
                 serial_boot_wait=0, http_timeout=0.2, serial_timeout=0.2)
    r = lk.call("status")
    assert r["ok"] is False and r["error"] == "unreachable"
    assert lk.execute_move("move", dir="forward")["result"] == "refused"
    assert lk.stop()["ok"] is False
    assert lk.poll_events() == []


def test_events_dedupe_and_reboot(esp, link):
    link.poll_events()
    n = len(link.events)
    assert link.poll_events() == []          # nothing new
    assert len(link.events) == n
    # simulate an ESP32 reboot: new boot_id, ids restart
    esp.boot_id = "beef01"
    esp.events.clear()
    esp.next_event_id = 1
    esp._event("boot", fw="x")
    link.poll_events()                       # notices the new boot_id
    link.poll_events()
    assert link.events[-1]["type"] == "boot" and link.events[-1]["id"] == 1


def test_led_state_respects_red_priority(esp, link):
    assert link.call("led_state", state="listening")["applied"] is True
    esp.set_tilt(80)
    assert wait_until(lambda: esp.tipped)
    r = link.call("led_state", state="speaking")
    assert r["ok"] and r["applied"] is False and r["red_reason"] == "tipped"
