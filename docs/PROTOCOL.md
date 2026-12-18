# MAX ROBO v2: Pi ↔ ESP32 command protocol

Status: **draft v2.0 (Phase 1)**. The firmware (`firmware/max_esp32/max_esp32.ino`),
the Python client (`max_v2/esp_link.py`) and the mock ESP32 (`tests/mock_esp32.py`) must all
implement exactly this document. If you change one, change this file first.

---

## 1. Transports

The same commands, arguments and JSON replies work over both transports.

| | HTTP (primary) | USB serial (fallback) |
|---|---|---|
| Address | `http://<ESP32_IP>/api` or `http://max-esp32.local/api` | `/dev/ttyUSB*` / `/dev/ttyACM*`, **115200 8N1** |
| Request | `GET /api?cmd=<name>&<arg>=<value>&...` | one line: `<name> <arg>=<value> ...\n` |
| Reply | HTTP 200, body = one JSON object, `Content-Type: application/json` | one line: `#` + JSON object + `\n` |
| Pi timeout | 0.8 s | 0.5 s |
| Async events | no push, poll with `events` | pushed as `#EVENT {json}` lines **and** pollable with `events` |

The ESP32 answers on the transport the command came from.

### 1.1 Serial line rules

* Commands are ASCII, at most 128 characters, ending in `\n` (`\r` is ignored).
* Arguments are `key=value` pairs separated by spaces. Values contain no spaces.
* Lines the ESP32 sends:

| Line starts with | Meaning | Pi action |
|---|---|---|
| `#{` | reply to the last command | parse the JSON |
| `#EVENT ` | async event, followed by the event JSON (§5) | hand it to the event handler |
| `#BOOT ` | firmware has (re)started, e.g. `#BOOT fw=2.0.0 boot_id=8f3a1c` | reset state, re-read `selftest` |
| `#SELFTEST ` | human-readable self-test line, e.g. `#SELFTEST FAIL wifi=0 usb=1 bt=1 us=1 tilt=1` | log only (use the `selftest` cmd for data) |
| anything else | debug log | ignore (may log at DEBUG level) |

* **Correlating replies:** every command may carry `rid=<1..65535>`. The ESP32 copies it into
  the reply as `"rid"`. EspLink always sends one and throws away replies whose `rid` doesn't
  match (for example, a late reply to a command that already timed out). HTTP ignores `rid`
  but echoes it if given.

### 1.2 HTTP rules

* Always HTTP 200 for a parsed request, success or not. The `ok` field carries the result.
  HTTP 404 only for unknown paths, never for unknown `cmd` (that's `ok:false, error:"unknown_cmd"`).
* `GET` only, so it can be tested from a browser or `curl`.
* The phone web page keeps its old routes (`/`, `/move`, `/action`, `/stop`, `/heartbeat`,
  `/status`, see §7). The Pi uses **only** `/api`.

---

## 2. Common reply fields

Every reply contains:

```json
{"ok": true, "cmd": "status", "rid": 12}
```

Every failed reply also has `error`, and may have `detail` (text for logs, never parsed):

```json
{"ok": false, "cmd": "move", "error": "obstacle", "detail": "front 14 cm < 20 cm", "front_cm": 14}
```

### 2.1 Error codes

| `error` | When |
|---|---|
| `busy` | a timed move is already running (or the phone page is driving) |
| `obstacle` | ultrasonic in the direction of travel reads below `OBSTACLE_STOP_CM` |
| `tipped` | the tipped latch is set (§4.3) |
| `wifi_lost` | Wi-Fi is down and `ALLOW_USB_MOVES_WITHOUT_WIFI` is false |
| `selftest_failed` | boot self-test hasn't passed (moves refused) |
| `sensor_fault` | the front ultrasonic (for forward moves), the rear ultrasonic (for backward moves) or the tilt sensor isn't working, so the move can't be made safely *(addition to the spec list)* |
| `bad_args` | missing, unknown or out-of-range argument |
| `unknown_cmd` | `cmd` not in §3 *(addition to the spec list)* |

Refusal checks run in this order, and the first failure wins:
`bad_args → selftest_failed → wifi_lost → tipped → sensor_fault → busy → obstacle`.

---

## 3. Commands

### 3.1 `selftest`
No args. Returns the stored boot self-test result (it doesn't re-run it; the Wi-Fi part is
updated when Wi-Fi reconnects).

```json
{"ok": true, "cmd": "selftest",
 "passed": true,                      // = wifi && usb && bt
 "wifi": true, "usb": true, "bt": true,
 "ultrasonic": {"front": true, "rear": true},
 "tilt": true, "tilt_mode": "mpu6050", // or "switch"
 "moves_allowed": true,               // passed && front/rear ultrasonic && tilt
 "fw": "2.0.0", "boot_id": "8f3a1c", "uptime_ms": 15320}
```

`ok` is true even when `passed` is false (the command itself worked).

### 3.2 `move`
| arg | values | default |
|---|---|---|
| `dir` | `forward` \| `backward` | required |
| `m` | 0.05 – 10.0 (metres; the Pi limits it further with `MAX_MOVE_M`) | 1.0 |

Starts a timed move: `duration_ms = m × MS_PER_METER`. Returns right away; it does **not**
wait for the move to finish.

```json
{"ok": true, "cmd": "move", "move_id": 7, "action": "forward", "planned_ms": 4000}
```

### 3.3 `turn`
| arg | values | default |
|---|---|---|
| `dir` | `left` \| `right` | required |
| `deg` | 1 – 360 (integer) | 90 |

Turns in place: `duration_ms = deg / 90 × MS_PER_90_DEG`. The reply has the same shape as
`move` (`action` = `turn_left` / `turn_right`). There's no obstacle check unless
`TURN_OBSTACLE_CHECK` is true. `SWAP_LEFT_RIGHT` is applied **inside the firmware**, so
`dir=left` always means the robot's real left.

### 3.4 `stop`
No args. **Always accepted**, in every state, including self-test failed, tipped, busy and
Wi-Fi lost. Cuts the motors immediately (no ramp). If a move was running, it ends with
reason `stopped`.

```json
{"ok": true, "cmd": "stop", "was_moving": true}
```

### 3.5 `status`
```json
{"ok": true, "cmd": "status",
 "moving": true,
 "action": "forward",          // forward|backward|turn_left|turn_right|manual|null
 "move_id": 7,
 "remaining_ms": 2310,
 "last_result": {               // the last FINISHED move, null after boot
   "move_id": 6, "action": "turn_left", "reason": "done",
   "planned_ms": 650, "elapsed_ms": 651},
 "wifi": true, "rssi": -58, "ip": "192.168.1.50",
 "tipped": false,
 "led_state": "processing",    // listening|processing|speaking|idle
 "red": "off",                 // off|solid|blink - what the red LED is doing and why:
 "red_reason": null,           // wifi_lost|tipped|selftest_failed|null
 "boot_id": "8f3a1c", "uptime_ms": 81234}
```

#### Move end reasons (`last_result.reason`)
| reason | Meaning |
|---|---|
| `done` | ran the full planned time |
| `obstacle` | ultrasonic dropped below the limit during the move |
| `tilt` | tilt limit exceeded (the tipped latch is now set) |
| `link_lost` | no message of any kind from the Pi for `LINK_TIMEOUT_MS` |
| `wifi_lost` | Wi-Fi dropped during the move |
| `stopped` | a `stop` command (from Pi, phone page or serial) |
| `sensor_fault` | 3 invalid ultrasonic readings in a row in the direction of travel |

The Pi estimates distance as `elapsed_ms / planned_ms × requested distance` (no encoders).

### 3.6 `sensors`
```json
{"ok": true, "cmd": "sensors",
 "front_cm": 87.4,          // null = no valid echo (out of range or sensor fault)
 "rear_cm": null,
 "front_ok": true, "rear_ok": false,
 "pitch": 1.8, "roll": -0.6,// degrees, null in switch mode
 "tilt_ok": true,
 "tipped": false,
 "battery_v": null}         // only if a battery divider is fitted (see WIRING.md)
```

### 3.7 `led_state`
| arg | values |
|---|---|
| `state` | `listening` \| `processing` \| `speaking` \| `idle` |

Sets the Pi-owned state LED and clears any manual `led` override. While red has priority
(Wi-Fi lost, tipped, self-test failed), the state is **stored but not shown**, and appears
once red clears.

```json
{"ok": true, "cmd": "led_state", "state": "speaking", "applied": false, "red_reason": "tipped"}
```

### 3.8 `led`
| arg | values |
|---|---|
| `name` | `yellow` \| `blue` \| `green` \| `red` \| `white` (both whites) |
| `on` | `0` \| `1` |

A manual override for wiring tests. It holds until the next `led_state`. Safety red always
wins over a manual `red on=0`, and the whites always come on while the motors run.

### 3.9 `events`
| arg | values | default |
|---|---|---|
| `since` | last event id the Pi has seen | 0 |

```json
{"ok": true, "cmd": "events", "boot_id": "8f3a1c", "latest": 14,
 "dropped": false,          // true if events after `since` fell out of the ring buffer
 "events": [ {event}, ... ]}// id > since, oldest first, at most 16 per reply
```

If `boot_id` differs from the last one the Pi saw, the ESP32 has rebooted, so the Pi resets
its `since` to 0.

### 3.10 `ping`
No args. Refreshes the link timer (any valid command does that too). It's cheap, so the Pi
sends it every 500 ms while a move runs.

```json
{"ok": true, "cmd": "ping", "moving": true, "move_id": 7, "remaining_ms": 1810}
```

---

## 4. Timing and safety rules (firmware side)

### 4.1 One action at a time
* While a timed move runs, `move` / `turn` and phone-page drive commands → `busy`.
* While the phone page is driving (manual mode, protected by the 900 ms watchdog), `move` /
  `turn` → `busy`. Manual mode ends 900 ms after the last phone command or on `stop`.
* `stop` always works.

### 4.2 Link timeout
While a timed move runs, if **no valid command of any kind** arrives on **either** transport
for `LINK_TIMEOUT_MS` (1500 ms), the move ends with `link_lost`.

### 4.3 Tipped latch
`|pitch|` or `|roll|` > `TILT_LIMIT_DEG` for `TILT_CONFIRM_MS` (or the tilt switch trips) →
motors cut, event `tipped`, latch set. The latch clears after the robot has been level for
2 s continuously → event `level`. While latched, `move`/`turn` → `tipped`.

### 4.4 Wi-Fi loss
Motors cut, event `wifi_lost` (serial only, since HTTP is down), red solid, moves refused
(`wifi_lost`) on every transport unless `ALLOW_USB_MOVES_WITHOUT_WIFI`. On reconnect: event
`wifi_ok`, the self-test Wi-Fi field is set to true, and blue blinks 3 times.

---

## 5. Events

```json
{"id": 14, "t_ms": 81234, "type": "obstacle", "move_id": 7, "dir": "front", "cm": 17.2}
```

| `type` | Extra fields | Pi says (voice_loop) |
|---|---|---|
| `boot` | `fw` | – |
| `selftest` | `passed`, `wifi`, `usb`, `bt`, `us_front`, `us_rear`, `tilt` | failure: "My … check failed" |
| `move_end` | `move_id`, `action`, `reason`, `planned_ms`, `elapsed_ms` | – (the MCP tool reports it) |
| `obstacle` | `move_id`, `dir` (`front`/`rear`), `cm` | "Obstacle detected" |
| `tipped` | `pitch`, `roll` (null in switch mode) | "I've tipped over" |
| `level` | – | – |
| `wifi_lost` | – | "I lost Wi-Fi, stopping" |
| `wifi_ok` | `ip`, `rssi` | – |
| `sensor_fault` | `sensor` (`us_front`/`us_rear`/`tilt`) | – (logged) |
| `link_lost` | `move_id` | – (logged) |

* The ring buffer holds the last **32** events, and ids grow from 1 after each boot.
* Over serial, each event is also pushed right away as `#EVENT {json}`.
* The Pi de-duplicates by `(boot_id, id)`, because it may get the same event pushed on serial
  and from polling `events`.

---

## 6. Examples

```bash
# HTTP
curl 'http://max-esp32.local/api?cmd=selftest'
curl 'http://192.168.1.50/api?cmd=move&dir=forward&m=0.5'     # WHEELS OFF THE GROUND
curl 'http://192.168.1.50/api?cmd=stop'
curl 'http://192.168.1.50/api?cmd=events&since=0'
```

```text
# Serial (e.g. `python -m serial.tools.miniterm /dev/ttyUSB0 115200`)
> selftest rid=1
< #{"ok":true,"cmd":"selftest","rid":1,"passed":true,...}
> turn dir=left deg=90 rid=2
< #{"ok":true,"cmd":"turn","rid":2,"move_id":3,"action":"turn_left","planned_ms":650}
< #EVENT {"id":9,"t_ms":50211,"type":"move_end","move_id":3,"action":"turn_left","reason":"done","planned_ms":650,"elapsed_ms":651}
> move dir=sideways rid=3
< #{"ok":false,"cmd":"move","rid":3,"error":"bad_args","detail":"dir must be forward|backward"}
```

---

## 7. Legacy phone web page routes (kept, ESP32 side only)

| Route | Use |
|---|---|
| `/` | phone driving page (unchanged look) |
| `/move?t=&r=&s=` | manual drive: throttle, steering (`r=-100` = left), speed |
| `/action?a=SL\|SR\|PL\|PR\|UT` | spin / pivot / U-turn |
| `/stop` | stop |
| `/heartbeat` | refreshes the 900 ms manual-drive watchdog |
| `/status` | status for the page |

Manual drive is subject to the same tilt, Wi-Fi and obstacle (front/rear by throttle sign)
checks, and to `busy` during a timed move.

---

## 8. Pi-side behaviour (`max_v2/esp_link.py`), what the firmware can rely on

* **The serial port is opened once at Pi startup and kept open.** Opening it toggles DTR,
  which resets most ESP32 DevKits, so expect exactly one reset when the Pi software starts
  (and `#BOOT` after it). The Pi never opens the port mid-move.
* **Per-call fallback:** if one HTTP request fails, the Pi immediately retries the same
  command over serial. After 3 HTTP failures in a row, serial becomes primary, and HTTP is
  re-probed every 30 s. Your firmware must therefore accept any command on either transport
  at any time, and a `ping` on serial must refresh the same link timer as one on HTTP.
* **move/turn are never resent blindly.** If an HTTP `move` times out after it may have
  arrived, the Pi sends `status` (over serial) instead, and treats `moving:true` as "the move
  started". So `status.move_id` / `status.action` must be filled in as soon as a move starts.
* While a move runs, the Pi sends `ping` every 500 ms and stops when `ping.moving` is false
  or `ping.move_id` changes. It then reads `status.last_result` (it must match `move_id`).
* Events are de-duplicated by `id` within one `boot_id`. Push each `#EVENT` on serial **and**
  keep it in the ring buffer.

Pi-side error codes (never sent by the ESP32): `unreachable` (no transport answered) and
`link_error` (a bug in esp_link, logged with a traceback). The Pi also uses `busy` for its
own one-move-at-a-time guard.
