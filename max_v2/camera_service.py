"""
camera_service.py - keep the latest camera frame, save one every few seconds.

* Reads the MJPEG stream (CAMERA_URL) with requests and splits it on the JPEG
  start/end markers FFD8 / FFD9 - lighter on a Pi than OpenCV's decoder.
* Only the newest frame is kept in memory.
* Saves a JPEG every CAPTURE_INTERVAL_S to
      data/captures/YYYY-MM-DD/max_YYYYmmdd_HHMMSS.jpg
  and deletes files older than CAPTURE_RETENTION_H (checked once a minute),
  removing empty date folders.
* Stream drops -> reconnect with backoff 1, 2, 4 ... CAMERA_BACKOFF_MAX_S.
  Never raises; problems show up in status().
* "Test picture" mode: the website can upload a photo that is used as the
  camera image (handy while the real camera is offline).

Run alone:  python max_v2/camera_service.py   (prints status every 2 s)
"""

from __future__ import annotations

import datetime as dt
import logging
import shutil
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import requests

import config

log = logging.getLogger("camera")

SOI, EOI = b"\xff\xd8", b"\xff\xd9"
MAX_BUFFER = 4 * 1024 * 1024          # drop garbage if no frame within 4 MB


class CameraService:
    def __init__(self, url: str = config.CAMERA_URL,
                 capture_dir: Path = config.CAPTURE_DIR,
                 interval_s: float = config.CAPTURE_INTERVAL_S,
                 retention_h: float = config.CAPTURE_RETENTION_H,
                 backoff_max_s: float = config.CAMERA_BACKOFF_MAX_S,
                 min_free_gb: float = config.CAMERA_MIN_FREE_GB,
                 on_frame: Optional[Callable[[bytes, float], None]] = None,
                 save_enabled: bool = True):
        self.url = url
        self.capture_dir = Path(capture_dir)
        self.interval_s = interval_s
        self.retention_s = retention_h * 3600
        self.backoff_max_s = backoff_max_s
        self.min_free_gb = min_free_gb
        self.on_frame = on_frame
        self.save_enabled = save_enabled

        self._lock = threading.Lock()
        self._frame: Optional[bytes] = None
        self._frame_ts = 0.0
        self._test_image: Optional[bytes] = None
        self._test_ts = 0.0
        self._quit = threading.Event()
        self._connected = False
        self._error: Optional[str] = None
        self._reconnects = 0
        self._frames = 0
        self._fps = 0.0
        self._low_disk = False
        self._last_saved: Optional[str] = None
        self._threads: list[threading.Thread] = []

    # ---- lifecycle ---------------------------------------------------------
    def start(self) -> "CameraService":
        for target, name in ((self._reader_loop, "camera-reader"),
                             (self._saver_loop, "camera-saver")):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)
        return self

    def stop(self) -> None:
        self._quit.set()

    # ---- public ------------------------------------------------------------
    def latest(self) -> tuple[Optional[bytes], float]:
        """(jpeg bytes, unix time) of the newest frame, or (None, 0)."""
        with self._lock:
            if self._test_image is not None:
                return self._test_image, self._test_ts
            return self._frame, self._frame_ts

    def set_test_image(self, jpeg: Optional[bytes]) -> None:
        with self._lock:
            self._test_image = jpeg
            self._test_ts = time.time()
        if jpeg is not None and self.on_frame:
            self.on_frame(jpeg, time.time())

    def status(self) -> dict:
        with self._lock:
            age = time.time() - self._frame_ts if self._frame_ts else None
            return {"url": self.url,
                    "source": "test_image" if self._test_image is not None else "stream",
                    "connected": self._connected,
                    "fps": round(self._fps, 1),
                    "frame_age_s": round(age, 1) if age is not None else None,
                    "error": self._error, "reconnects": self._reconnects,
                    "low_disk": self._low_disk, "last_saved": self._last_saved}

    def capture_now(self) -> dict:
        """Save the newest frame immediately. Returns path + timestamp or error."""
        jpeg, ts = self.latest()
        if jpeg is None:
            return {"ok": False, "error": "no_frame",
                    "detail": self._error or "camera has not sent a frame yet"}
        if self.save_enabled is False:
            return {"ok": False, "error": "saving_disabled"}
        path = self._save(jpeg, ts or time.time())
        if path is None:
            return {"ok": False, "error": "save_failed"}
        return {"ok": True, "path": str(path),
                "timestamp": dt.datetime.fromtimestamp(ts or time.time()).isoformat(timespec="seconds")}

    # ---- stream reader -------------------------------------------------------
    def _reader_loop(self) -> None:
        backoff = 1.0
        while not self._quit.is_set():
            try:
                self._read_stream()
                backoff = 1.0                    # clean end of stream
            except Exception as exc:             # noqa: BLE001 - never crash
                with self._lock:
                    was = self._connected
                    self._connected = False
                    self._error = f"{type(exc).__name__}: {exc}"[:200]
                if was:
                    log.warning("Camera stream dropped: %s", self._error)
                else:
                    log.debug("Camera not reachable: %s", self._error)
            with self._lock:
                self._reconnects += 1
            if self._quit.wait(backoff):
                return
            backoff = min(backoff * 2, self.backoff_max_s)

    def _read_stream(self) -> None:
        with requests.get(self.url, stream=True, timeout=(3, 5)) as resp:
            resp.raise_for_status()
            buf = b""
            count_start, count = time.monotonic(), 0
            # read1() returns whatever has arrived (iter_content would wait for
            # a full 8 KB block, adding lag with small frames / low fps)
            read1 = getattr(resp.raw, "read1", None)
            while True:
                chunk = read1(65536) if read1 else resp.raw.read(4096)
                if not chunk:
                    break
                if self._quit.is_set():
                    return
                buf += chunk
                while True:
                    start = buf.find(SOI)
                    if start < 0:
                        buf = b""
                        break
                    end = buf.find(EOI, start + 2)
                    if end < 0:
                        buf = buf[start:]        # wait for the rest of this frame
                        break
                    frame = buf[start:end + 2]
                    buf = buf[end + 2:]
                    now = time.time()
                    with self._lock:
                        if not self._connected:
                            log.info("Camera connected: %s", self.url)
                        self._frame, self._frame_ts = frame, now
                        self._connected, self._error = True, None
                        self._frames += 1
                    count += 1
                    if self.on_frame and self._test_image is None:
                        self.on_frame(frame, now)
                if len(buf) > MAX_BUFFER:
                    buf = b""
                el = time.monotonic() - count_start
                if el >= 2.0:
                    with self._lock:
                        self._fps = count / el
                    count_start, count = time.monotonic(), 0
        raise ConnectionError("stream ended")

    # ---- saving + cleanup ------------------------------------------------------
    def _save(self, jpeg: bytes, ts: float) -> Optional[Path]:
        t = dt.datetime.fromtimestamp(ts)
        folder = self.capture_dir / t.strftime("%Y-%m-%d")
        path = folder / f"max_{t.strftime('%Y%m%d_%H%M%S')}.jpg"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            path.write_bytes(jpeg)
            with self._lock:
                self._last_saved = str(path)
            return path
        except OSError as exc:
            log.error("Could not save %s: %s", path, exc)
            return None

    def _check_disk(self) -> None:
        try:
            self.capture_dir.mkdir(parents=True, exist_ok=True)
            free_gb = shutil.disk_usage(self.capture_dir).free / 1e9
        except OSError:
            return
        low = free_gb < self.min_free_gb
        if low and not self._low_disk:
            log.warning("Low disk space: %.2f GB free (< %.1f GB)", free_gb, self.min_free_gb)
        self._low_disk = low

    def cleanup(self, now: Optional[float] = None) -> int:
        """Delete captures older than the retention time. Returns files removed."""
        now = now or time.time()
        removed = 0
        if not self.capture_dir.is_dir():
            return 0
        for day in sorted(self.capture_dir.iterdir()):
            if not day.is_dir():
                continue
            for f in day.glob("*.jpg"):
                try:
                    if now - f.stat().st_mtime > self.retention_s:
                        f.unlink()
                        removed += 1
                except OSError:
                    pass
            try:
                if not any(day.iterdir()):
                    day.rmdir()
            except OSError:
                pass
        if removed:
            log.info("Camera cleanup: removed %d old capture(s)", removed)
        return removed

    def _saver_loop(self) -> None:
        last_cleanup = 0.0
        last_saved_ts = 0.0
        while not self._quit.wait(self.interval_s):
            if time.monotonic() - last_cleanup >= 60:
                self.cleanup()
                self._check_disk()
                last_cleanup = time.monotonic()
            with self._lock:
                frame, ts, test = self._frame, self._frame_ts, self._test_image
            # save only fresh frames from the real stream (not the test picture)
            if self.save_enabled and frame is not None and test is None \
                    and ts != last_saved_ts and time.time() - ts < self.interval_s * 2:
                self._save(frame, ts)
                last_saved_ts = ts


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    cam = CameraService().start()
    try:
        while True:
            time.sleep(2)
            print(cam.status())
    except KeyboardInterrupt:
        cam.stop()
