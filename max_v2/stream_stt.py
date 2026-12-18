"""
stream_stt.py - Deepgram live (streaming) speech-to-text.

Why: the old way recorded the whole sentence, THEN uploaded the WAV and waited
for the transcript (2-15 s on this Wi-Fi). Streaming sends each 50 ms block
to Deepgram while you are still talking, so when you stop, only the last
fraction of a second is left to transcribe (~0.3-1 s).

    s = DeepgramStream(api_key)          # opens the websocket in the background
    s.send(chunk)                        # int16 numpy blocks at 16 kHz, as recorded
    text, err = s.finish()               # after the speaker stops
    s.abort()                            # nothing was said: just close

Never raises. On any problem finish() returns (None, "reason") and the caller
falls back to the normal upload (Ears.stt).
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import urllib.parse

log = logging.getLogger("stream_stt")

URL = "wss://api.deepgram.com/v1/listen"
_ABORT = object()


class DeepgramStream:
    def __init__(self, api_key: str, sample_rate: int = 16000, model: str = "nova-3",
                 language: str = "en", open_timeout: float = 5.0):
        params = {"model": model, "language": language, "punctuate": "true",
                  "smart_format": "true", "encoding": "linear16",
                  "sample_rate": str(sample_rate), "channels": "1"}
        self.url = f"{URL}?{urllib.parse.urlencode(params)}"
        self.api_key = api_key
        self.open_timeout = open_timeout
        self._q: queue.Queue = queue.Queue()
        self._finals: list[str] = []
        self.error: str | None = None
        self._done = threading.Event()
        self.bytes_sent = 0
        threading.Thread(target=self._run, name="deepgram-stream", daemon=True).start()

    # ---- background --------------------------------------------------------
    def _run(self) -> None:
        try:
            from websockets.sync.client import connect
            with connect(self.url, additional_headers={"Authorization": f"Token {self.api_key}"},
                         open_timeout=self.open_timeout, max_size=None) as ws:
                rx = threading.Thread(target=self._receive, args=(ws,), daemon=True)
                rx.start()
                while True:
                    item = self._q.get()
                    if item is _ABORT:
                        return
                    if item is None:                 # end of speech: flush + close
                        ws.send(json.dumps({"type": "CloseStream"}))
                        break
                    ws.send(item)
                    self.bytes_sent += len(item)
                rx.join(timeout=8)                   # final results arrive, then close
        except Exception as exc:                     # noqa: BLE001
            self.error = f"{type(exc).__name__}: {exc}"[:200]
            log.warning("Deepgram stream failed: %s", self.error)
        finally:
            self._done.set()

    def _receive(self, ws) -> None:
        try:
            for msg in ws:
                if isinstance(msg, bytes):
                    continue
                data = json.loads(msg)
                if data.get("type") == "Results" and data.get("is_final"):
                    alt = (data.get("channel", {}).get("alternatives") or [{}])[0]
                    text = (alt.get("transcript") or "").strip()
                    if text:
                        self._finals.append(text)
        except Exception as exc:                     # noqa: BLE001 - normal close lands here too
            if not self._finals and not self.error and "1000" not in str(exc):
                self.error = f"receive: {exc}"[:200]

    # ---- public ------------------------------------------------------------
    def send(self, chunk) -> None:
        """Queue one block of int16 audio (numpy array or bytes)."""
        if self._done.is_set():
            return
        data = chunk if isinstance(chunk, (bytes, bytearray)) else chunk.astype("<i2").tobytes()
        self._q.put(bytes(data))

    def finish(self, timeout: float = 6.0) -> tuple[str | None, str | None]:
        """Tell Deepgram the speech ended; return (transcript, error)."""
        self._q.put(None)
        if not self._done.wait(timeout):
            return None, "timeout waiting for Deepgram"
        if self.error and not self._finals:
            return None, self.error
        return " ".join(self._finals).strip(), None

    def abort(self) -> None:
        self._q.put(_ABORT)
