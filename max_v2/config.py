"""
config.py - every tunable value for the Pi side of MAX ROBO v2.

Values come from the environment / .env so you can change them without editing
code. Secrets (API keys) live ONLY in .env, never here.

Secrets and overrides: ~/max-robo/.env (shared with old_voice_assistant/).
Models: ~/max-robo/models/piper/ (voice) and ~/max-robo/models/vosk/ (wake word).
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_DIR / ".env")

MODELS_DIR = PROJECT_DIR / "models"
PIPER_MODEL = MODELS_DIR / "piper" / "en_US-amy-medium.onnx"
VOSK_MODEL = MODELS_DIR / "vosk" / "vosk-model-small-en-us-0.15"
DATA_DIR = PROJECT_DIR / "data"                  # memory.db, camera captures


def _str(name: str, default: str) -> str:
    return os.getenv(name, default).strip()


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


def _int(name: str, default: int) -> int:
    return int(_float(name, default))


def _bool(name: str, default: bool) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


# ============================================================
# ESP32 LINK (see docs/PROTOCOL.md)
# ============================================================
# HTTP base URL of the ESP32. Use the static IP (faster than mDNS lookups).
ESP32_HTTP_URL = _str("ESP32_HTTP_URL", "http://192.168.1.50")
HTTP_TIMEOUT_S = _float("ESP32_HTTP_TIMEOUT_S", 0.8)

# USB serial fallback. "" = auto-detect /dev/serial/by-id/*, ttyUSB*, ttyACM*.
ESP32_SERIAL_PORT = _str("ESP32_SERIAL_PORT", "")
SERIAL_BAUD = _int("ESP32_SERIAL_BAUD", 115200)
SERIAL_TIMEOUT_S = _float("ESP32_SERIAL_TIMEOUT_S", 0.5)
# Opening the port resets most ESP32 DevKits (DTR). Wait this long for it to boot.
SERIAL_BOOT_WAIT_S = _float("ESP32_SERIAL_BOOT_WAIT_S", 2.0)

# Switch to serial after this many HTTP failures in a row...
HTTP_FAILS_BEFORE_SERIAL = _int("ESP32_HTTP_FAILS_BEFORE_SERIAL", 3)
# ...and try HTTP again this often while on serial.
HTTP_RETRY_INTERVAL_S = _float("ESP32_HTTP_RETRY_INTERVAL_S", 30.0)

# While a move runs: ping the ESP32 this often (its LINK_TIMEOUT_MS is 1500).
MOVE_PING_INTERVAL_S = _float("ESP32_MOVE_PING_INTERVAL_S", 0.5)
# Must match LINK_TIMEOUT_MS in the firmware (used to size Pi-side deadlines).
ESP32_LINK_TIMEOUT_S = _float("ESP32_LINK_TIMEOUT_S", 1.5)

# How many times `stop` is retried if the ESP32 doesn't answer.
STOP_RETRIES = _int("ESP32_STOP_RETRIES", 3)

# Limits the Pi enforces before sending (the firmware enforces them too).
MAX_MOVE_M = _float("MAX_MOVE_M", 10.0)   # protocol allows up to 10 m
MAX_TURN_DEG = _int("MAX_TURN_DEG", 360)


# ============================================================
# ROBOT HUB (robot_hub.py: owns the ESP32 link, camera, face ID, website)
# ============================================================
# "sim"  = built-in virtual ESP32 + virtual room (no hardware needed)
# "real" = the real ESP32 over Wi-Fi/USB
ROBOT_MODE = _str("ROBOT_MODE", "sim").lower()
HUB_HOST = _str("HUB_HOST", "0.0.0.0")           # 0.0.0.0 = reachable from your phone/laptop
HUB_PORT = _int("HUB_PORT", 8000)
HUB_URL = _str("HUB_URL", f"http://127.0.0.1:{HUB_PORT}")   # how the MCP server / voice loop reach it
EVENT_POLL_S = _float("EVENT_POLL_S", 0.3)        # ESP32 events poll interval
SENSOR_POLL_S = _float("SENSOR_POLL_S", 0.5)      # sensors/status refresh for the website

# Values the hub uses to animate the virtual robot. Keep equal to the firmware.
MS_PER_METER = _int("MS_PER_METER", 4000)
MS_PER_90_DEG = _int("MS_PER_90_DEG", 650)
SWAP_LEFT_RIGHT = _bool("SWAP_LEFT_RIGHT", False)  # applied in firmware; shown only

# Virtual room for sim mode (metres). Robot starts in the middle facing +x.
SIM_ROOM_W = _float("SIM_ROOM_W", 4.0)
SIM_ROOM_H = _float("SIM_ROOM_H", 3.0)
SIM_ROBOT_LEN = _float("SIM_ROBOT_LEN", 0.25)     # sensor sits this far from the centre / 2

# ============================================================
# CAMERA (camera_service.py)
# ============================================================
CAMERA_URL = _str("CAMERA_URL", "http://192.168.1.32:8080/stream.mjpg")
CAPTURE_INTERVAL_S = _float("CAPTURE_INTERVAL_S", 5.0)
CAPTURE_RETENTION_H = _float("CAPTURE_RETENTION_H", 24.0)
CAPTURE_DIR = DATA_DIR / "captures"
CAMERA_MIN_FREE_GB = _float("CAMERA_MIN_FREE_GB", 1.0)
CAMERA_BACKOFF_MAX_S = _float("CAMERA_BACKOFF_MAX_S", 30.0)

# ============================================================
# FACE RECOGNITION (face_id.py) - runs only on this Pi, nothing is uploaded
# ============================================================
FACE_ENABLED = _bool("FACE_ENABLED", True)
FACES_DIR = DATA_DIR / "faces"                    # data/faces/<Name>/*.jpg
FACE_DETECT_MODEL = MODELS_DIR / "face" / "face_detection_yunet_2023mar.onnx"
FACE_RECOG_MODEL = MODELS_DIR / "face" / "face_recognition_sface_2021dec.onnx"
FACE_INTERVAL_S = _float("FACE_INTERVAL_S", 1.0)  # run recognition this often
FACE_MATCH_THRESHOLD = _float("FACE_MATCH_THRESHOLD", 0.363)  # SFace cosine (OpenCV default)
FACE_GREET_COOLDOWN_S = _float("FACE_GREET_COOLDOWN_S", 600)  # greet the same person at most every 10 min

# ============================================================
# MEMORY (memory.py)
# ============================================================
MEMORY_DB = Path(_str("MEMORY_DB", str(DATA_DIR / "memory.db")))
# How many past conversations Max keeps on disk (Rinku's choice: 8).
# One conversation = from "Hey Max" until Max goes back to idle (follow-ups
# included); in --text mode, one run of the program. When a new one starts,
# anything older than the last MEM_KEEP_CONVERSATIONS is deleted for good.
# 0 = store nothing (RAM only while running). "remember that..." facts are separate.
MEM_KEEP_CONVERSATIONS = _int("MEM_KEEP_CONVERSATIONS", 8)
MEM_STORE_CONVERSATIONS = MEM_KEEP_CONVERSATIONS > 0
MEM_RECENT_TURNS = _int("MEM_RECENT_TURNS", 10)       # verbatim turns per request
MEM_SUMMARISE_AFTER = _int("MEM_SUMMARISE_AFTER", 20)  # un-summarised turns before a summary
MEM_MAX_FACTS = _int("MEM_MAX_FACTS", 20)
MEM_RECALL_SNIPPETS = _int("MEM_RECALL_SNIPPETS", 3)
MEM_PROMPT_TOKEN_BUDGET = _int("MEM_PROMPT_TOKEN_BUDGET", 800)

# ============================================================
# VOICE LOOP / LLM (voice_loop.py)
# ============================================================
DEEPGRAM_API_KEY = os.getenv("DEEPGRAM_API_KEY", "")
APINEX_API_KEY = os.getenv("APINEX_API_KEY", "")
APINEX_BASE_URL = _str("APINEX_BASE_URL", "https://api.apinex.bond/v1")
APINEX_MODEL = _str("APINEX_MODEL", "free/gpt-6-luna")
# "native" = OpenAI tool calling (tested OK with free/gpt-6-luna on 2026-11-30)
# "json"   = fallback: the model replies {"tool":..,"args":..} or {"say":..}
LLM_TOOL_MODE = _str("LLM_TOOL_MODE", "native").lower()
LLM_TIMEOUT_S = _float("LLM_TIMEOUT_S", 25.0)
LLM_MAX_TOOL_ROUNDS = _int("LLM_MAX_TOOL_ROUNDS", 4)
MAX_TOKENS = _int("MAX_TOKENS", 80)
USER_NAME = _str("USER_NAME", "Rinku")

MIC_DEVICE = _str("MIC_DEVICE", "USB PnP")
SPEAKER_DEVICE = _str("SPEAKER_DEVICE", "default")
SILENCE_DURATION = _float("SILENCE_DURATION", 1.5)
# Stream audio to Deepgram while you talk (fast). 0 = upload after you stop (old way).
STT_STREAMING = _bool("STT_STREAMING", True)
FOLLOWUP_SECONDS = _float("FOLLOWUP_SECONDS", 6.0)
SELFTEST_RETRY_S = _float("SELFTEST_RETRY_S", 10.0)
LOG_FILE = Path(_str("VOICE_LOG_FILE", str(DATA_DIR / "max_robo_log.csv")))

# ============================================================
# VISION (vision.py): Max describes what the camera sees
# Sends the camera frame to the LLM provider (not the face database).
# ============================================================
VISION_ENABLED = _bool("VISION_ENABLED", True)
VISION_MODEL = _str("VISION_MODEL", APINEX_MODEL)     # must accept images
VISION_MAX_SIDE = _int("VISION_MAX_SIDE", 640)        # downscale before upload
VISION_MAX_TOKENS = _int("VISION_MAX_TOKENS", 150)
VISION_TIMEOUT_S = _float("VISION_TIMEOUT_S", 25.0)
VISION_MAX_FRAME_AGE_S = _float("VISION_MAX_FRAME_AGE_S", 15.0)   # older = "camera offline"
