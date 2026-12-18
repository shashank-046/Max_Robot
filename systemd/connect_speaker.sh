#!/bin/sh
# Reconnect the Bluetooth speaker (SPEAKER_BT_MAC in ~/max-robo/.env) before Max
# starts, and make it the default output. Never fails: Max starts anyway.
MAC=$(grep -E '^SPEAKER_BT_MAC=' "$HOME/max-robo/.env" 2>/dev/null | cut -d= -f2 | tr -d ' "')
[ -z "$MAC" ] && exit 0
for i in 1 2 3 4 5 6 7 8 9 10; do
    if bluetoothctl info "$MAC" 2>/dev/null | grep -q "Connected: yes"; then break; fi
    bluetoothctl connect "$MAC" >/dev/null 2>&1
    sleep 2
done
sleep 2
ID=$(wpctl status 2>/dev/null | sed -n '/Sinks:/,/Sources:/p' | grep -i "$(bluetoothctl info "$MAC" | sed -n 's/^\s*Name: //p')" | grep -o '[0-9]\+\.' | head -1 | tr -d .)
[ -n "$ID" ] && wpctl set-default "$ID"
exit 0
