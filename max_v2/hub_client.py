"""
hub_client.py - tiny HTTP client for robot_hub.py (used by mcp_server.py and
voice_loop.py). Never raises: failures come back as {"ok": False, ...}.
"""

from __future__ import annotations

import logging
import threading
from typing import Optional

import requests

import config

log = logging.getLogger("hub_client")


class HubClient:
    def __init__(self, base_url: str = config.HUB_URL, timeout: float = 3.0):
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self._local = threading.local()

    def _s(self) -> requests.Session:
        s = getattr(self._local, "s", None)
        if s is None:
            s = self._local.s = requests.Session()
        return s

    def get(self, path: str, timeout: Optional[float] = None, **params) -> dict:
        try:
            r = self._s().get(self.base + path, params=params or None,
                              timeout=timeout or self.timeout)
            return r.json()
        except Exception as exc:                 # noqa: BLE001
            return {"ok": False, "error": "hub_unreachable",
                    "detail": f"robot hub not reachable at {self.base} ({type(exc).__name__})"}

    def post(self, path: str, body: Optional[dict] = None,
             timeout: Optional[float] = None) -> dict:
        try:
            r = self._s().post(self.base + path, json=body or {},
                               timeout=timeout or self.timeout)
            return r.json()
        except Exception as exc:                 # noqa: BLE001
            return {"ok": False, "error": "hub_unreachable",
                    "detail": f"robot hub not reachable at {self.base} ({type(exc).__name__})"}

    def fire(self, path: str, body: Optional[dict] = None) -> None:
        """Fire-and-forget POST in a background thread (LED states, chat log)."""
        threading.Thread(target=self.post, args=(path, body, 2.0), daemon=True).start()

    def get_bytes(self, path: str, timeout: Optional[float] = None):
        """(bytes, headers) or (None, {"error": ...})."""
        try:
            r = self._s().get(self.base + path, timeout=timeout or self.timeout)
            r.raise_for_status()
            return r.content, dict(r.headers)
        except Exception as exc:                 # noqa: BLE001
            return None, {"error": f"{type(exc).__name__}: {exc}"}

    # convenience
    def move(self, cmd: str, timeout: float, **args) -> dict:
        return self.post(f"/api/robot/{cmd}", {**args, "wait": True}, timeout=timeout)

    def stop(self) -> dict:
        res = self.post("/api/stop", timeout=3.0)
        if not res.get("ok"):                    # one retry: stop matters
            res = self.post("/api/stop", timeout=3.0)
        return res
