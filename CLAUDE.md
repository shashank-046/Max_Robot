# MAX ROBO: project memory for Claude

Claude Code reads this file automatically when it starts in `~/max-robo`.
**Keep it up to date:** at the end of a work session, ask Claude to "update CLAUDE.md
with what we did".

## What this is
"Max", a voice-controlled 4-wheel robot built by Rinku. The Raspberry Pi 4 (the brain)
handles voice, the LLM, the website, the camera and memory. The ESP32 + L298N (the body)
handles timed moves and safety: ultrasonic, tilt, Wi-Fi loss.
The original spec is in the v2 prompt. `docs/` holds PROTOCOL, WIRING and SETUP.

## Working rules (from Rinku)
- **Never run anything that moves real motors.** Give the command and remind Rinku to lift
  the wheels. The simulator (`--sim`) is fine to run.
- **Rinku writes and flashes the ESP32 firmware.** Claude doesn't write firmware. The
  firmware must follow `docs/PROTOCOL.md`, so change that doc first if the protocol changes.
- Don't delete or overwrite Rinku's files without asking. Move or back up instead.
- No hard-coded secrets, IPs or pins outside `max_v2/config.py` and `.env`.
- If the self-test fails, Max **keeps chatting** but refuses moves, saying
  "Sorry, I can't move right now" with a **sad face**.
- Ask when unsure about the hardware.
- **Max keeps only its last 8 conversations** (`MEM_KEEP_CONVERSATIONS=8`). One conversation
  runs from "Hey Max" until it goes idle (in `--text` mode, one run). Older ones are deleted
  automatically when a new one starts. Rinku first chose "store nothing", then (same day)
  "store the past 8 conversations". Claude ↔ Rinku continuity lives in this file + Claude's memory.

## Layout
- `max_v2/`: all v2 code. `robot_hub.py` (owns the ESP32 link, camera, face ID and simulator;
  website on :8000), `voice_loop.py`, `mcp_server.py` (LLM tools, mcp 2.x `MCPServer`),
  `esp_link.py` (HTTP first, USB serial fallback), `sim_esp32.py`/`sim_world.py`,
  `camera_service.py`, `face_id.py` (OpenCV YuNet+SFace, on the Pi), `vision.py` (camera frame →
  LLM for "what do you see"), `memory.py` (SQLite + FTS5; export/import), `logs.py`,
  `calibrate.py`, `config.py`, `hub_client.py`, `web/` (dashboard `index.html`/`app.js`,
  3D view `sim3d.js`, face `face.html`/`face.js`, `style.css`, `vendor/` = Three.js r170).
  `memory.py` keeps the last 8 conversations (a `conv` column, auto-pruned; old DBs are
  migrated with an FTS rebuild); `--conversations` lists them, `--erase-conversations` wipes them.
- `old_voice_assistant/`: v1 (`max_robo_ai.py`). Kept working.
- `models/{piper,vosk,face}/`, `data/` (memory.db, faces/Rinku/, captures/, logs/),
  `tests/` (53 pytest, about 30 s, no hardware), `systemd/` (user services), `docs/`.
- Python: `~/max-robo/.venv` (Python 3.13, aarch64). Secrets: `~/max-robo/.env`.

## How to run
```bash
cd ~/max-robo
.venv/bin/python max_v2/robot_hub.py --sim     # website http://192.168.1.21:8000 (/face)
.venv/bin/python max_v2/voice_loop.py          # or --text / --mute
.venv/bin/python -m pytest -q                  # all tests
```
Logs: `data/logs/{hub,voice,mcp}.log` and the website's Logs panel.
Max's memory: `.venv/bin/python max_v2/memory.py` (`--conversations`, `--history 20`,
`--export`, `--import`, `--forget-last N`, `--erase-conversations`).

## Auto-start (enabled 2026-11-30)
- `max-robo-hub` and `max-robo-voice` are **systemd user services**, enabled and installed in
  `~/.config/systemd/user/` (copies of `systemd/*.service`: re-copy and `daemon-reload` after editing).
- The Pi boots to the desktop with autologin for rinku, so the user session (PipeWire/Bluetooth)
  is active. Linger isn't needed.
- The voice service runs `systemd/connect_speaker.sh` first, which reconnects the JBL from
  `SPEAKER_BT_MAC` in `.env` and sets it as default. The JBL is now trusted in bluetoothctl.
- **Restart the hub with `systemctl --user restart max-robo-hub`**, not kill + a manual start
  (that would clash with the service on port 8000). Logs: `journalctl --user -u max-robo-hub -f`.
- Before running `voice_loop.py` by hand, stop the service: `systemctl --user stop max-robo-voice`.
- JBL problems seen: at boot (17:43) bluetoothd *rejected* the JBL's auto-connect because it wasn't
  trusted (fixed: trusted). The voice loop now has a **Bluetooth watchdog** (every 15 s, reconnects
  via `connect_speaker.sh`) and **playback recovery** (reopens the output after a write error or a
  reconnect), so Max can't stay silent after the speaker drops.

## Facts learned the hard way
- Opening the USB serial port resets the ESP32 (DTR), so EspLink opens it once at startup.
- The Pi has one Wi-Fi radio. The ESP32 joins the home Wi-Fi as a station (static IP
  192.168.1.50 planned) instead of making its own hotspot.
- Apinex `free/gpt-6-luna` does tool calling **and** images. It's slow and variable (3–27 s).
  The other free models return 402 (paid plan only).
- Deepgram takes 0.3 s once connected but about 1.7 s to connect, so the voice loop warms up
  the connections on the wake word.
- Headless Chromium can't reach the network from Claude's sandbox. To check the UI, copy `web/`
  to a scratch folder, stub fetch/EventSource with a saved `/api/state`, and drive Chromium through
  its DevTools port from Python (`websockets`). `--screenshot` fires at page load, which is too early for the 3D view.
- MJPEG and SSE must start after the page `load` event, or the page "loads" forever.
- The camera at http://192.168.1.32:8080/stream.mjpg (phone/IP cam) goes on and off.
- `pkill -f robot_hub.py` kills its own shell. Use `kill $(pgrep -f "^.venv/bin/python max_v2/robot_hub.py")`.

## Status (last updated 2026-11-30)

### Session log: 2026-11-30 (first big build session)
1. **Cleanup:** removed the old VS Code server, pip cache, duplicate Vosk zips and test files
   (about 0.8 GB). Kept `backups/max-robo-backup.tar.gz`.
2. **Reorganised folders:** `voice/` → `old_voice_assistant/`, `pi/` → `max_v2/`, models into
   `models/{piper,vosk,face}`, venv and `.env` moved to the project root, `README.md` folder guide.
3. **Phase 1 (plan):** `docs/PROTOCOL.md` (HTTP + serial command protocol, events, error codes,
   Pi-side rules) and `docs/WIRING.md` (pin map + power rules).
4. **Phase 3:** `esp_link.py` (HTTP first, per-call serial fallback, never resends move/turn,
   event de-duplication) plus a fake ESP32 (`sim_esp32.py`, HTTP + pty) and tests.
5. **Phases 4–8:** robot hub, MCP server, memory, camera service, on-Pi face ID (Rinku's photo
   in `data/faces/Rinku/`), voice loop (MCP tools, LED/face states, safety speech, self-test
   gate, offline "stop" listener during moves), calibration tool, systemd user services,
   `docs/SETUP.md`, `.env.example`.
6. **Website:** face screen with 15 expressions (checked visually; sad and angry were fixed),
   camera view with face boxes and test-photo upload, LEDs/self-test/sensors/tilt, simulator
   fault controls, events, conversation, memory panel.
7. **Logs:** `data/logs/{hub,voice,mcp}.log` (rotating, 2 MB × 3) plus a Logs panel with Hub /
   Voice / Robot tools / Timing tabs. Fixed the hub hanging on stop (2 s graceful timeout).
8. **Vision:** the `look` tool sends the camera frame plus recognised names to the LLM. Max now
   describes the scene and says "I see you, Rinku". Its answer is spoken directly to save one LLM
   round. It honestly says it can't see when the camera is offline or stale.
9. **Latency:** the voice loop warms up the Deepgram and LLM connections on the wake word.
   Benchmarked the models: only `free/gpt-6-luna` and `free/qwen-3.8-max` work on the free plan.
10. **Memory policy:** first "Max stores nothing" (the old chats were erased), then changed to
    **keep the last 8 conversations** on disk, auto-pruned. Checked across two separate runs: Max
    remembered "my cat is called Biscuit". Claude ↔ Rinku continuity lives in this file + Claude's
    auto-memory. Resume with VS Code "past conversations" or `cd ~ && claude --continue`.
11. **3D simulation:** `web/sim3d.js`. Real-size car model like Rinku's reference picture
    (acrylic plates, brass posts, yellow motors, black-tyre wheels, 2×18650, ESP32, L298N,
    HC-SR04 front + rear, wires, face screen). The wheels spin from actual motion, the beams are
    coloured by distance with a hit dot, LEDs and headlights light up, it tilts, and clicking the
    floor drops a box. Light mode turns on automatically on slow or software GPUs, or with `?lite=1`.
    Checked by screenshot from the back and the front; **not yet watched while driving** on a
    real GPU.

Tests: 53 passing (`.venv/bin/python -m pytest -q`, about 30 s).

12. **Speed work (voice was slower than v1):**
    - Root cause found: the Pi is **under-voltage** (`vcgencmd get_throttled` = 0x50005, CPU stuck
      at 600 MHz instead of 1500). Piper took 3.6 s to make 2.2 s of speech. Fix = official 5 V 3 A PSU.
    - Streaming STT (`max_v2/stream_stt.py`, Deepgram websocket while recording, `STT_STREAMING=1`,
      falls back to upload). Measured: 0.5–1.3 s after speech end, against 3.6–3.8 s for upload.
    - Pre-made TTS phrases (`Speaker.preload`) + instant acknowledgements when a tool starts
      (`ACKS`: "Moving forward.", "Let me look." ...), first spoken chunk at 28 chars (was 50),
      hub runs at `os.nice(10)`.

### Not done / next
- Power supply **fixed by Rinku** (2026-11-30 evening): `get_throttled` = 0x50000 (no current
  under-voltage). Measured after: STT 0.4–0.7 s, speech end → voice 6–9 s; the rest is the free LLM.
- Optional speed-up not done yet: the smaller Piper voice `en_US-amy-low` (faster, slightly lower quality).
- **ESP32 firmware** (Rinku is writing it, following `docs/PROTOCOL.md`), then a real-mode
  test with the wheels off the ground (`ROBOT_MODE=real`), then `calibrate.py` on the floor.
- Rinku should check the 3D view while driving (wheel direction, turning, smoothness) and
  report anything odd.
- The **JBL speaker** wasn't connected when last checked (the default sink was the headphone
  jack). Pair it and run `wpctl set-default`.
- **LLM decision (2026-11-30): stay on Apinex `free/gpt-6-luna`.** The Claude API was discussed
  (separate pay-as-you-go billing; Haiku 5.5 would cost about $0.40/month at 50 commands/day) and
  postponed by Rinku. If revisited: add `LLM_PROVIDER=claude|apinex`, keep Apinex as the fallback.
- Not built yet: a faster or paid LLM (the free model takes 3–27 s), an emoji font on the Pi
  (`fonts-noto-color-emoji`), battery voltage sensing on GPIO36 (20k/10k divider).
- Open spec questions from Phase 1, still unanswered: what's actually wired (LEDs, both
  ultrasonics, MPU6050 vs tilt switch), and battery sensing yes/no.
