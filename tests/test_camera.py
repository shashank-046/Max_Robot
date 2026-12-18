"""camera_service.py against a local fake MJPEG server."""
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from camera_service import CameraService
from conftest import free_port

JPEG = b"\xff\xd8" + b"fakejpegdata" + b"\xff\xd9"


class FakeStream:
    def __init__(self):
        self.port = free_port()
        self.frames = 0
        self.up = True
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=f")
                self.end_headers()
                try:
                    while outer.up:
                        outer.frames += 1
                        body = JPEG[:-2] + str(outer.frames).encode() + b"\xff\xd9"
                        # split a frame across writes to test the marker parser
                        self.wfile.write(b"--f\r\nContent-Type: image/jpeg\r\n\r\n" + body[:5])
                        self.wfile.flush()
                        self.wfile.write(body[5:] + b"\r\n")
                        time.sleep(0.05)
                except OSError:
                    pass

        class S(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True
        self.srv = S(("127.0.0.1", self.port), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.up = False
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def stream():
    s = FakeStream()
    yield s
    s.close()


def wait(pred, t=3.0):
    end = time.time() + t
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_reads_latest_frame_and_captures(stream, tmp_path):
    cam = CameraService(f"http://127.0.0.1:{stream.port}/s", capture_dir=tmp_path,
                        interval_s=0.2).start()
    try:
        assert wait(lambda: cam.status()["connected"])
        jpeg, ts = cam.latest()
        assert jpeg.startswith(b"\xff\xd8") and jpeg.endswith(b"\xff\xd9") and b"fakejpegdata" in jpeg
        r = cam.capture_now()
        assert r["ok"] and os.path.exists(r["path"])
        assert "/max_" in r["path"] and r["path"].endswith(".jpg")
        assert wait(lambda: cam.status()["last_saved"] is not None)   # periodic saves
    finally:
        cam.stop()


def test_offline_camera_never_raises(tmp_path):
    cam = CameraService(f"http://127.0.0.1:{free_port()}/x", capture_dir=tmp_path,
                        backoff_max_s=0.2).start()
    try:
        time.sleep(0.5)
        st = cam.status()
        assert not st["connected"] and st["error"] and st["reconnects"] >= 1
        assert cam.capture_now()["error"] == "no_frame"
    finally:
        cam.stop()


def test_reconnects_after_drop(tmp_path):
    s = FakeStream()
    cam = CameraService(f"http://127.0.0.1:{s.port}/s", capture_dir=tmp_path,
                        backoff_max_s=0.3).start()
    try:
        assert wait(lambda: cam.status()["connected"])
        s.up = False                          # server stops sending: stream ends
        assert wait(lambda: not cam.status()["connected"])
        s.up = True
        assert wait(lambda: cam.status()["connected"], 5)
    finally:
        cam.stop()
        s.close()


def test_cleanup_removes_old_files_and_empty_folders(tmp_path):
    cam = CameraService("http://x", capture_dir=tmp_path, retention_h=1)
    day = tmp_path / "2026-01-01"
    day.mkdir()
    old = day / "max_20260101_000000.jpg"
    old.write_bytes(JPEG)
    two_h = time.time() - 7200
    os.utime(old, (two_h, two_h))
    keep_day = tmp_path / "2026-11-30"
    keep_day.mkdir()
    (keep_day / "max_new.jpg").write_bytes(JPEG)
    assert cam.cleanup() == 1
    assert not day.exists() and (keep_day / "max_new.jpg").exists()


def test_test_image_mode(tmp_path):
    cam = CameraService("http://127.0.0.1:1/none", capture_dir=tmp_path)
    cam.set_test_image(JPEG)
    assert cam.latest()[0] == JPEG and cam.status()["source"] == "test_image"
    cam.set_test_image(None)
    assert cam.latest()[0] is None
