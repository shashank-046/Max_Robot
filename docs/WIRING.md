# MAX ROBO v2: wiring and pin map

Status: **draft (Phase 1)**. Pins come from the firmware CONFIG section. Most sensor/LED pins
are still **placeholders** until you confirm what's actually wired. Phase 8 regenerates this table
from the final `max_esp32.ino`.

## Power rules (read before touching a wire)

* **The ESP32 is powered ONLY through its USB port (from the Pi). Never connect the L298N's 5 V output to ESP32 VIN or 3.3 V.**
* **Motor battery (2× 18650, 7.4 V) → L298N 12 V input ONLY, through an on/off switch. GND is the only wire shared between the motor side and the ESP32.**
* **HC-SR04 ECHO outputs 5 V: always use a divider (1 kΩ from ECHO to the GPIO, 2 kΩ from the GPIO to GND) to bring it to 3.3 V. Power the HC-SR04 from 5 V.**
* **MPU6050 on 3.3 V. Every LED through a 220 Ω resistor.**
* **Pi on the official 5 V 3 A supply (it showed undervoltage warnings before).**
* **Battery OFF before changing any wire. First tests with the wheels off the ground.**

Where the HC-SR04's 5 V comes from: the ESP32 DevKit's `VIN`/`5V` pin carries USB 5 V when
it's powered by USB. Two HC-SR04s draw about 30 mA, which is fine. Don't take it from the
L298N's 5 V regulator, because that would join the motor supply to the ESP32's 5 V rail.

## Pin map (ESP32-WROOM-32 DevKit, 30-pin)

| Part | Pin on part | ESP32 GPIO | Notes |
|---|---|---|---|
| L298N | ENA | 18 | PWM, left motors (OUT1/OUT2). Remove the ENA jumper. **Confirmed (current robot)** |
| L298N | IN1 | 19 | left direction. **Confirmed** |
| L298N | IN2 | 21 | left direction. **Confirmed** |
| L298N | ENB | 22 | PWM, right motors (OUT3/OUT4). Remove the ENB jumper. **Confirmed** |
| L298N | IN3 | 23 | right direction. **Confirmed** |
| L298N | IN4 | 16 | right direction. **Confirmed** |
| L298N | GND | GND | the **only** wire shared with the motor side |
| LED yellow | anode via 220 Ω | 25 | listening. *placeholder* |
| LED blue | anode via 220 Ω | 26 | processing / self-test OK blink. *placeholder* |
| LED green | anode via 220 Ω | 27 | speaking. *placeholder* |
| LED red | anode via 220 Ω | 32 | Wi-Fi lost / tipped / self-test fail. *placeholder* |
| LED white L | anode via 220 Ω | 33 | on while moving. *placeholder* |
| LED white R | anode via 220 Ω | 13 | on while moving. *placeholder* |
| HC-SR04 front | TRIG | 14 | 3.3 V trigger is fine for HC-SR04. GPIO14 toggles briefly at boot (harmless here). *placeholder* |
| HC-SR04 front | ECHO | 35 | **through 1 k/2 k divider.** Input-only pin. *placeholder* |
| HC-SR04 rear | TRIG | 5 | GPIO5 is a strapping pin (pulled up at boot). OK for TRIG, but nothing on it may pull it low at boot. *placeholder* |
| HC-SR04 rear | ECHO | 39 (VN) | **through 1 k/2 k divider.** Input-only. See the note on GPIO39 below. *placeholder* |
| HC-SR04 ×2 | VCC / GND | 5V (VIN) / GND | 5 V from the DevKit's VIN pin (USB 5 V) |
| MPU6050 | SDA | 17 | `Wire.begin(17, 4)`. Most GY-521 boards have 4.7 k pull-ups on board. *placeholder* |
| MPU6050 | SCL | 4 | *placeholder* |
| MPU6050 | VCC / GND | 3V3 / GND | |
| Tilt switch SW-520D (alt.) | one leg | 34 | only if `TILT_MODE = TILT_SWITCH`. **External 10 kΩ pull-up to 3.3 V** (34 has no internal pull). Other leg to GND |
| Battery divider (optional) | middle of 20 k / 10 k | 36 (VP) | *proposed*: 8.4 V max → 2.8 V. Must be an ADC1 pin, because ADC2 doesn't work while Wi-Fi is on |

### Pin checks done

* No GPIO is used twice. The firmware will also check this at boot and refuse to run if it is.
* Strapping pins 0, 2, 12 and 15 aren't used. GPIO5 is a strapping pin too (see the note above).
* Input-only pins 34, 35, 36 and 39 are used only as inputs.
* No flash pins (6–11) are used. GPIO16/17 are free on WROOM-32 (they're only taken on WROVER modules with PSRAM).
* GPIO39 note (ESP32 errata 3.11): GPIO36/39 can see ~80 ns false lows while some internal
  analog blocks power up. That can cut an echo pulse short, which reads as "too close" and
  gives a false obstacle stop on the rear sensor. The median-of-3 filter covers most of this.
  If you see phantom rear obstacles, move rear ECHO to a normal GPIO.

## Free pins left

GPIO 36 (proposed battery sense), plus 1/3 (UART0, used by USB serial, so don't use them),
0/2/12/15 (strapping, avoid).
