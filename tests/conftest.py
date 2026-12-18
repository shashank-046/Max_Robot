"""Shared pytest setup: make max_v2/ and tests/ importable, provide a mock ESP32."""
import logging
import os
import socket
import sys

import pytest

import tempfile
# keep test runs out of the real data/logs/ folder
os.environ.setdefault("MAX_LOGS_DIR", tempfile.mkdtemp(prefix="maxrobo-logs-"))

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "max_v2"))
sys.path.insert(0, os.path.join(ROOT, "tests"))

from sim_esp32 import MockESP32  # noqa: E402
from esp_link import EspLink      # noqa: E402

logging.basicConfig(level=logging.INFO)


@pytest.fixture
def esp():
    """A running mock ESP32: 1 m = 0.4 s, 90 deg = 0.2 s, link timeout 0.6 s."""
    m = MockESP32(ms_per_meter=400, ms_per_90_deg=200, link_timeout_ms=600).start()
    yield m
    m.stop_all()


def make_link(esp, http=True, serial=True, **kw):
    opts = dict(serial_boot_wait=0, http_timeout=0.3, serial_timeout=0.3,
                ping_interval=0.15, link_timeout=0.6, http_retry_interval=0.5)
    opts.update(kw)
    lk = EspLink(esp.http_url if http else None,
                 esp.serial_port if serial else None, **opts)
    lk.start()                    # open serial up front, like the real system
    return lk


@pytest.fixture
def link(esp):
    events = []
    lk = make_link(esp, on_event=events.append)
    lk.events = events            # tests read what was delivered
    yield lk
    lk.close()


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port
