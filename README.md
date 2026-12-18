# MAX ROBO: folder guide

| Folder / file | What's inside |
|---|---|
| `max_v2/` | **New robot code (v2)**, see the table below |
| `max_v2/web/` | The website: dashboard (`index.html`, `app.js`), face screen (`face.html`, `face.js`), `style.css` |
| `old_voice_assistant/` | Your v1 assistant (`max_robo_ai.py`, …). Untouched apart from model paths, and still runs. |
| `models/piper/` | Max's speaking voice (Piper, en_US-amy-medium) |
| `models/vosk/` | Offline "Hey Max" wake-word model |
| `models/face/` | Face detection + recognition models (OpenCV YuNet + SFace) |
| `firmware/` | ESP32 code (you write and flash it; it must follow `docs/PROTOCOL.md`) |
| `tests/` | Automated tests (47, about 30 s, no hardware needed) |
| `docs/` | `SETUP.md` (start here), `PROTOCOL.md` (Pi ↔ ESP32), `WIRING.md` (pins + power rules) |
| `systemd/` | Services that start everything at boot |
| `data/` | Runtime data: `memory.db`, `faces/<Name>/` photos, `captures/`, the voice log |
| `backups/` | `max-robo-backup.tar.gz` (old scripts, Nov 24) |
| `.venv/`, `.env` | Python environment; API keys and settings (secret) |

## `max_v2/` files

| File | Role |
|---|---|
| `robot_hub.py` | **Start this first.** Owns the ESP32 link, camera, face ID and simulator; serves the website on port 8000 |
| `voice_loop.py` | The voice assistant (wake word → STT → LLM with tools → TTS), memory, LED and face states |
| `mcp_server.py` | The LLM's robot tools (move, turn, stop, sensors, camera, faces, memory) |
| `esp_link.py` | Talks to the ESP32: Wi-Fi HTTP first, USB serial fallback |
| `sim_esp32.py`, `sim_world.py` | Virtual ESP32 and virtual room for simulator mode |
| `camera_service.py`, `face_id.py` | Camera stream + snapshots; on-Pi face recognition |
| `memory.py` | Long-term memory (SQLite) |
| `calibrate.py` | Measures MS_PER_METER / MS_PER_90_DEG on the real robot |
| `config.py` | Every setting (overridable in `.env`) |

## Quick start
```bash
cd ~/max-robo
.venv/bin/python max_v2/robot_hub.py --sim        # website: http://<pi-ip>:8000
.venv/bin/python max_v2/voice_loop.py             # talk: "Hey Max, move forward"
.venv/bin/python max_v2/voice_loop.py --text      # or type instead
.venv/bin/python -m pytest -v                     # tests
```
