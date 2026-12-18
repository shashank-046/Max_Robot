"""
vision.py - let Max really SEE: send the current camera frame to a vision LLM.

The camera frame is downscaled (VISION_MAX_SIDE) and sent to the configured
OpenAI-compatible model (VISION_MODEL, default = APINEX_MODEL) together with
the question and the names that the on-Pi face recognition found, so the
answer can say "you, Rinku" instead of "a man".

PRIVACY: this sends the camera picture to your LLM provider (Apinex).
Face recognition itself stays on the Pi. Turn it off with VISION_ENABLED=0.
"""

from __future__ import annotations

import base64
import logging
import time

import config

log = logging.getLogger("vision")

_client = None


def _llm():
    global _client
    if _client is None:
        from openai import OpenAI
        _client = OpenAI(api_key=config.APINEX_API_KEY or "missing",
                         base_url=config.APINEX_BASE_URL,
                         timeout=config.VISION_TIMEOUT_S, max_retries=0)
    return _client


def prepare_jpeg(jpeg: bytes, max_side: int = config.VISION_MAX_SIDE) -> bytes:
    """Downscale + re-encode to keep the upload small (faster, cheaper)."""
    try:
        import cv2
        import numpy as np
        img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return jpeg
        h, w = img.shape[:2]
        s = min(1.0, max_side / max(h, w))
        if s < 1:
            img = cv2.resize(img, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA)
        ok, enc = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])
        return enc.tobytes() if ok else jpeg
    except ImportError:
        return jpeg


def describe(jpeg: bytes, question: str, people: list[str] | None = None,
             unknown_faces: int = 0) -> dict:
    """Ask the vision model about the picture. Never raises."""
    if not config.VISION_ENABLED:
        return {"ok": False, "error": "vision_disabled",
                "say": "My vision is switched off in the settings."}
    people = people or []
    who = ""
    if people:
        who = (f"Face recognition says these known people are in the picture: "
               f"{', '.join(people)}. {config.USER_NAME} is the person you are talking to, "
               f"so refer to {config.USER_NAME} as 'you'. ")
    if unknown_faces:
        who += f"There {'is' if unknown_faces == 1 else 'are'} also {unknown_faces} face(s) " \
               "Max doesn't recognise. "
    prompt = (
        "You are the eyes of Max, a small home robot; this is the picture from its camera "
        "right now. " + who +
        f"Answer this, speaking as Max in first person ('I see...'): {question}\n"
        "Be concrete (objects, people, what they're doing, colours, text you can read, "
        "rough positions left/right/near/far). Keep it to two short spoken sentences "
        "unless the question asks for detail. No lists, no markdown. If the image is "
        "too dark or blurry, say so.")
    b64 = base64.b64encode(prepare_jpeg(jpeg)).decode()
    t0 = time.monotonic()
    try:
        r = _llm().chat.completions.create(
            model=config.VISION_MODEL, max_tokens=config.VISION_MAX_TOKENS,
            messages=[{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}}]}])
        text = (r.choices[0].message.content or "").strip()
        secs = round(time.monotonic() - t0, 2)
        log.info("vision %.2fs: %s -> %s", secs, question, text[:200])
        if not text:
            return {"ok": False, "error": "empty_reply", "say": "I couldn't make sense of the picture."}
        return {"ok": True, "description": text, "seconds": secs, "model": config.VISION_MODEL}
    except Exception as exc:                     # noqa: BLE001
        log.error("vision call failed: %s", exc)
        msg = str(exc)
        hint = ("this model can't read images - set VISION_MODEL in .env"
                if "image" in msg.lower() or "vision" in msg.lower() else "vision service error")
        return {"ok": False, "error": "vision_failed", "detail": msg[:200], "hint": hint,
                "say": "Sorry, I couldn't look properly just now."}
