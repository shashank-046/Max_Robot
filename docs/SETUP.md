# MAX ROBO v2: setup, from a fresh Pi to a talking, driving robot

Everything runs on the Raspberry Pi 4 in `~/max-robo`. Steps 1–6 are already done on
this Pi; they're here so you can rebuild it from scratch.

```
voice_loop.py ──MCP (stdio)──► mcp_server.py ──HTTP──► robot_hub.py ──Wi-Fi / USB──► ESP32
 mic + speaker                  robot tools             camera, face ID, website
                                                         └─► http://<pi-ip>:8000
```

| Process | What it does | Runs as |
|---|---|---|
| `robot_hub.py` | The only owner of the ESP32 link (serial port) and the camera. Runs face ID and the simulator, and serves the website. | `max-robo-hub.service` |
| `voice_loop.py` | Wake word, speech-to-text, LLM, text-to-speech, memory. Starts `mcp_server.py` itself. | `max-robo-voice.service` |
| `mcp_server.py` | The LLM's tools. All command routing lives here. | started by the voice loop |

---

## 1. System packages
```bash
sudo apt update
sudo apt install -y python3-venv python3-dev libportaudio2 pipewire-audio
```

## 2. Python environment
```bash
cd ~/max-robo
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## 3. Models (`models/`)
| Folder | File | Source |
|---|---|---|
| `models/piper/` | `en_US-amy-medium.onnx` + `.onnx.json` | Piper voices (rhasspy/piper-voices on Hugging Face) |
| `models/vosk/` | `vosk-model-small-en-us-0.15/` | https://alphacephei.com/vosk/models |
| `models/face/` | `face_detection_yunet_2023mar.onnx`, `face_recognition_sface_2021dec.onnx` | github.com/opencv/opencv_zoo |

## 4. Secrets and settings
```bash
cp .env.example .env      # then fill in the API keys
chmod 600 .env
```
`ROBOT_MODE=sim` uses the virtual robot. Switch to `real` once the ESP32 is flashed.

## 5. Serial port permission
```bash
sudo usermod -aG dialout $USER     # log out and back in afterwards
```
(`rinku` is already in `dialout`.)

## 6. Bluetooth speaker as the default output
```bash
bluetoothctl                 # then: scan on / pair <MAC> / trust <MAC> / connect <MAC>
wpctl status                 # find the JBL sink's id
wpctl set-default <id>
```
`trust` makes it reconnect by itself after a reboot.

## 7. Teach Max your face
Put one or more clear, front-facing photos in `data/faces/<YourName>/`. Your photo is already
in `data/faces/Rinku/`. You can also open the website and press **Teach my face** while you're
in front of the camera (or after uploading a test photo). Photos never leave the Pi.

## 8. Try it in the simulator (no hardware needed)
```bash
cd ~/max-robo
.venv/bin/python max_v2/robot_hub.py --sim
# open http://<pi-ip>:8000 on your phone or laptop (hostname -I shows the IP)
.venv/bin/python max_v2/voice_loop.py --text      # in a second terminal: type to Max
```
On the website you can:
* drive with the buttons or the arrow keys
* click the map to drop obstacles, then drive at one (the virtual robot stops 20 cm before it)
* tip it over, turn Wi-Fi off, break HTTP (to watch the fallback to USB serial), or fail a
  self-test part; Max's face and LEDs react
* upload a photo to test face recognition while the camera is offline
* open `/face` on the robot's own screen: `chromium --kiosk http://localhost:8000/face`

## 9. The real ESP32
1. Flash your firmware. It must implement `docs/PROTOCOL.md`, and `docs/WIRING.md` has
   the pins and power rules.
2. Give the ESP32 a fixed address: static IP `192.168.1.50` in the firmware, **and**
   reserve it in your router (or pick an address outside the router's DHCP range).
3. Check it from the Pi: `curl 'http://192.168.1.50/api?cmd=selftest'`
4. Set `ROBOT_MODE=real` in `.env`.
5. **Wheels off the ground** for the first test:
   ```bash
   .venv/bin/python max_v2/robot_hub.py --real
   ```
   Use the website buttons and check that left is left. If it isn't, flip `SWAP_LEFT_RIGHT`
   in the firmware.
6. Calibrate on the floor (the robot drives about 1 m):
   ```bash
   .venv/bin/python max_v2/calibrate.py
   ```
   Copy the two values into the firmware **and** `.env`.

## 10. Start everything at boot (systemd user services)
```bash
mkdir -p ~/.config/systemd/user
cp ~/max-robo/systemd/*.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now max-robo-hub.service max-robo-voice.service
sudo loginctl enable-linger $USER          # start at boot, even before you log in
```
Logs: `journalctl --user -u max-robo-hub -f` and `journalctl --user -u max-robo-voice -f`.
Stop: `systemctl --user stop max-robo-voice max-robo-hub`.

These are **user** services because the Bluetooth speaker lives in your user's PipeWire
session, and a system service can't play to it.

## 11. Tests
```bash
cd ~/max-robo && .venv/bin/python -m pytest -v     # about 30 s, no hardware needed
```

## Useful commands
| What | Command |
|---|---|
| Logs on the website | the **Logs** panel at the bottom of the dashboard (Hub / Voice / Robot tools / Timing) |
| Logs in a terminal | `tail -f ~/max-robo/data/logs/hub.log` (also `voice.log`, `mcp.log`) |
| What Max remembers | `.venv/bin/python max_v2/memory.py` |
| Wipe Max's memory | `.venv/bin/python max_v2/voice_loop.py --wipe-memory` |
| Camera check | `.venv/bin/python max_v2/camera_service.py` |
| Fake ESP32 on its own | `.venv/bin/python max_v2/sim_esp32.py` |
| Old v1 assistant | `.venv/bin/python old_voice_assistant/max_robo_ai.py` |

## Known limits
* **Seeing sends pictures off the Pi.** When you ask "what do you see?", the `look` tool sends
  one camera frame to your LLM provider (Apinex). Face recognition and the face photos stay
  on the Pi. To switch seeing off, set `VISION_ENABLED=0` in `.env`.
* **The LLM is slow.** The `free/gpt-6-luna` model took 4–27 s per reply in testing, and
  that dominates the response time. A faster model in `.env` (`APINEX_MODEL`) helps most.
* **No wheel encoders.** Distances and the virtual robot's position are estimates from timing,
  and they drift as the battery drains. Recalibrate after changing batteries.
* **"Stop" during a move** is heard offline by Vosk without the wake word. At other times a
  spoken "stop" goes through the wake word and speech-to-text first (2–4 s). The website's
  STOP button and the ESP32's own safety checks are always faster.
