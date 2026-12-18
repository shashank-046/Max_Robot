"""
logs.py - log files for MAX ROBO (data/logs/), shared by the hub and voice loop.

    data/logs/hub.log     robot_hub.py  (ESP32 link, events, camera, face ID, web)
    data/logs/voice.log   voice_loop.py (everything it prints: what it heard,
                          what Max said, tool calls, timings, errors)
    data/logs/mcp.log     mcp_server.py (every robot tool call and its result)

Files rotate at 2 MB (3 old copies kept), so they can't fill the SD card.
Watch live in a terminal:   tail -f ~/max-robo/data/logs/voice.log
Or on the website: the "Logs" panel.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

import config

LOGS_DIR = Path(os.getenv("MAX_LOGS_DIR", str(config.DATA_DIR / "logs")))
LOG_FILES = {"hub": LOGS_DIR / "hub.log", "voice": LOGS_DIR / "voice.log",
             "mcp": LOGS_DIR / "mcp.log"}
MAX_BYTES = 2 * 1024 * 1024
BACKUPS = 3
FORMAT = "%(asctime)s [%(name)s] %(levelname)s %(message)s"


def setup_logging(name: str, level: int = logging.INFO,
                  console_level: int = logging.INFO) -> Path:
    """Log to data/logs/<name>.log (rotating) and to the console."""
    path = LOG_FILES[name]
    path.parent.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(min(level, console_level))
    for h in list(root.handlers):
        root.removeHandler(h)
    fh = RotatingFileHandler(path, maxBytes=MAX_BYTES, backupCount=BACKUPS, encoding="utf-8")
    fh.setFormatter(logging.Formatter(FORMAT, "%Y-%m-%d %H:%M:%S"))
    fh.setLevel(level)
    ch = logging.StreamHandler(sys.__stderr__)
    ch.setFormatter(logging.Formatter("[%(name)s] %(levelname)s %(message)s"))
    ch.setLevel(console_level)
    root.addHandler(fh)
    root.addHandler(ch)
    return path


class Tee:
    """Copy everything written to stdout/stderr into a log file, with a
    timestamp at the start of each line (voice_loop.py uses print a lot).
    Rotates like the hub log: voice.log -> voice.log.1 ... .3 at 2 MB."""

    def __init__(self, stream, path: Path):
        self.stream = stream
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._file = open(path, "a", encoding="utf-8")
        self._lock = threading.Lock()
        self._at_line_start = True

    def _rotate(self) -> None:
        self._file.close()
        for i in range(BACKUPS - 1, 0, -1):
            src = self.path.with_name(f"{self.path.name}.{i}")
            if src.exists():
                src.replace(self.path.with_name(f"{self.path.name}.{i + 1}"))
        self.path.replace(self.path.with_name(f"{self.path.name}.1"))
        self._file = open(self.path, "a", encoding="utf-8")

    def write(self, text):
        n = self.stream.write(text)
        if not text:
            return n
        with self._lock:
            out = []
            for part in text.splitlines(keepends=True):
                if self._at_line_start and part.strip():
                    out.append(time.strftime("%Y-%m-%d %H:%M:%S "))
                out.append(part)
                self._at_line_start = part.endswith("\n")
            try:
                self._file.write("".join(out))
                self._file.flush()
                if self._file.tell() > MAX_BYTES:
                    self._rotate()
            except Exception:                  # noqa: BLE001 - logging must never crash Max
                pass
        return n

    def flush(self):
        self.stream.flush()

    def isatty(self):
        return self.stream.isatty()

    def fileno(self):
        return self.stream.fileno()


def tail(path: Path, lines: int = 200, max_bytes: int = 256 * 1024) -> list[str]:
    """Last `lines` lines of a text file (reads at most max_bytes from the end)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    out = data.splitlines()
    if size > max_bytes and out:
        out = out[1:]                          # first line is probably cut
    return out[-lines:]


def tail_csv(path: Path, rows: int = 50) -> list[dict]:
    """Last rows of the voice timing CSV as dicts."""
    import csv
    import io
    try:
        with open(path, encoding="utf-8") as f:
            header = f.readline()
    except OSError:
        return []
    body = tail(path, rows)
    if body and body[0] == header.strip():
        body = body[1:]
    reader = csv.DictReader(io.StringIO(header + "\n".join(body)))
    try:
        return list(reader)
    except csv.Error:
        return []

