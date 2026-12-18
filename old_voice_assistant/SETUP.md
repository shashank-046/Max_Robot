Max voice → ESP32 motors: setup and integration
Files (copy all three into ~/maxrobo next to max_robo.py):

File	What it does
robot_control.py	Wi-Fi join, move_forward() … u_turn(), stop(), set_speed(), background heartbeat, auto-stop timer
voice_commands.py	Turns a transcript like "go forward for 3 seconds" into a call, returns a short sentence to speak
SETUP.md	This file
No new pip packages are needed: requests is already in your requirements.txt.

1. The Wi-Fi problem you must decide first
The ESP32 runs its own access point (MAX_ROBOT) with no internet. The Pi 4 has only one Wi-Fi radio (wlan0). If wlan0 joins MAX_ROBOT, the Pi loses the internet, and Deepgram and Apinex stop working. So the Pi needs two network paths. Pick one:

Option	Cost	Changes
A. USB Wi-Fi dongle (recommended)	~₹400–800	Home Wi-Fi stays on wlan0, the dongle (wlan1) joins MAX_ROBOT. No firmware change. This is the module's default.
B. Ethernet for internet	free on the bench	wlan0 joins MAX_ROBOT, internet via cable. Set ROBOT_WIFI_IFACE=wlan0. Useless once the robot drives around.
C. ESP32 joins your home Wi-Fi instead (WIFI_AP_STA)	free	Needs an ESP32 firmware change. Then set ROBOT_HOST to the ESP32's home-network IP and ROBOT_AUTO_WIFI=0. The robot then only works where your home Wi-Fi reaches.
The module refuses to take over the interface that carries your internet unless you set ROBOT_ALLOW_PRIMARY_WIFI=1, so it can't silently break the voice assistant.

Things to check on your Pi (run these and keep the output)
# 1. Is NetworkManager in charge? (Pi OS Bookworm: yes. Bullseye: usually dhcpcd)
nmcli general status

# 2. What Wi-Fi interfaces exist? You want to see wlan1 after plugging in the dongle
nmcli device            # or: ip link

# 3. Which interface carries the internet?
ip route show default

# 4. Can your user run nmcli without sudo? (over SSH it may say "Not authorized")
nmcli connection show
If step 1 fails (no NetworkManager, older Pi OS with dhcpcd), the module will NOT edit wpa_supplicant for you. Add this to /etc/wpa_supplicant/wpa_supplicant-wlan1.conf by hand and run sudo systemctl enable --now wpa_supplicant@wlan1, then set ROBOT_AUTO_WIFI=0:

network={
    ssid="MAX_ROBOT"
    psk="<your-hotspot-password>"
}
If step 4 says "Not authorized", create the profile once by hand (then the module only has to bring it up, or autoconnect does it at boot):

sudo nmcli connection add type wifi ifname wlan1 con-name MAX_ROBOT ssid MAX_ROBOT \
  wifi-sec.key-mgmt wpa-psk wifi-sec.psk <your-hotspot-password> \
  ipv4.method auto ipv4.never-default yes ipv6.method ignore connection.autoconnect yes
sudo nmcli connection up MAX_ROBOT
curl http://192.168.4.1/status     # should print {"mode":"STOPPED",...}
ipv4.never-default yes is the important part: it stops the ESP32 network from becoming the Pi's default route, so internet traffic keeps going out through your home Wi-Fi.

Optional .env entries
ROBOT_WIFI_IFACE=wlan1
ROBOT_PASSWORD=<your-hotspot-password>
ROBOT_DEFAULT_SPEED=60
ROBOT_DEFAULT_MOVE_SECONDS=2
ROBOT_MAX_MOVE_SECONDS=10
robot_control.py reads plain environment variables. If max_robo.py calls load_dotenv() (python-dotenv is in your requirements, so it probably does), import robot_control after that call so the .env values apply.

2. Bench test (wheels off the ground)
cd ~/maxrobo && source bin/activate      # or however you activate the venv
python voice_commands.py                  # parser dry run, no robot needed
python robot_control.py                   # drives each move for 1 s at 40%
Watch which way it actually goes. See section 4 if left/right are mirrored.

3. Integration into max_robo.py (only these lines)
I haven't seen your current max_robo.py, so the names below (transcribe, speak, text) are placeholders for whatever your loop uses.

At the top, after load_dotenv():

import robot_control
from voice_commands import handle_voice_command
Once at startup, before the main loop:

if robot_control.connect():
    print("Motors online")
else:
    print("Motors offline - voice assistant will still work")
In the main loop, right after you get the transcript and after the exit-command check, before calling the LLM:

robot_reply = handle_voice_command(text)
if robot_reply:
    speak(robot_reply)          # e.g. "Moving forward."
    continue                    # skip the LLM for movement commands
In your exit / shutdown path ("exit", "bye", "shut down"):

robot_control.stop()
(An atexit hook also stops the motors when Python exits normally. If the Pi crashes or loses power, the heartbeat stops and the ESP32's 900 ms watchdog stops the motors by itself.)

Why the transcript and not the LLM reply: an answer like "I can't turn left without seeing" would otherwise move the robot. Matching the user's own words is predictable and also skips the 1–3 s LLM round trip, so moves start faster.

Phrases it understands
Say	Does
"stop", "halt", "freeze", "please stop"	stop()
"go / move / drive forward", "go ahead"	move_forward()
"go back", "back up", "reverse"	move_backward()
"turn left / right"	turn_left() / turn_right()
"spin left / right", "spin clockwise"	spin_left() / spin_right()
"pivot left / right"	pivot_left() / pivot_right()
"u-turn", "turn around"	u_turn()
"... for 3 seconds" / "for two seconds"	sets the move length (max 10 s)
"set speed to 40 percent", "slow down", "faster", "full speed"	set_speed()
Ordinary questions ("what's the weather", "I can't stop laughing") are left for the LLM.

4. Behaviour and things to know
Every voice move is timed (2 s by default). A voice "stop" has to get through wake word + Deepgram, which takes 2–4 s, so a move that runs until you say stop could hit a wall first. You can raise the default in .env.
Heartbeat: while a move is active, a background thread sends /heartbeat every 300 ms. When the move time ends it sends /stop. If 3 heartbeats in a row fail it gives up (the ESP32 has already stopped itself).
Errors never crash the assistant. Every function returns True/False; failures are logged with a [robot] prefix. If the ESP32 is unreachable, Max says "I can't reach my motors right now."
Spin/pivot speed: the firmware uses the speed from the last /move for spins and pivots, so the module sends a zero /move with your speed first. The motors stay stopped during that call.
Left/right naming in your firmware is mirrored. In the ESP32 code, driveRobot says positive steering is LEFT, but your web page sends r=-100 for the ◀ button; and /action?a=SL calls spinRobot(true), which is labelled "SPIN RIGHT". Your dossier mentions a "reversed steering correction", so I assumed the web page is what physically works and copied its values. If your bench test shows left and right swapped, set ROBOT_SWAP_LEFT_RIGHT=1 in .env. The /status mode text will say the opposite direction either way; that's the firmware label, not a bug in this module.
ESP32 allows 4 Wi-Fi clients. The Pi plus a phone running the web page is fine. If both send commands at once, the last command wins.
5. What I tested
I ran both files against a mock ESP32 that copies your firmware's routes, 900 ms watchdog and 700 ms U-turn timer. All 20 checks passed: moves survive past the watchdog and auto-stop on time, stop works mid-move, a new command replaces the old timer, spin speed follows set_speed, U-turn ends on the ESP32 timer, voice phrases map to the right calls, non-commands are ignored, and with the ESP32 unreachable every call returns False without crashing. Not tested: the nmcli Wi-Fi step and real motors, which need your Pi.

