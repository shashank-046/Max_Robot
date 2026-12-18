"""
calibrate.py - measure MS_PER_METER and MS_PER_90_DEG for timed moves.

There are no wheel encoders, so "1 metre" means "drive for MS_PER_METER ms".
This tool drives a known time, you measure what really happened, and it
computes the corrected values to paste into the firmware CONFIG and .env.

Needs robot_hub.py running in REAL mode:
    .venv/bin/python max_v2/robot_hub.py --real        (or the systemd service)
    .venv/bin/python max_v2/calibrate.py

!! THE ROBOT WILL DRIVE. Put it on the floor with at least 1.5 m of clear
   space in front, battery charged (speed drops as the battery drains), and
   keep a hand near the battery switch. !!
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import config                          # noqa: E402
from hub_client import HubClient       # noqa: E402

hub = HubClient(config.HUB_URL)


def ask_float(prompt: str) -> float | None:
    while True:
        raw = input(prompt).strip()
        if raw.lower() in ("", "s", "skip"):
            return None
        try:
            v = float(raw)
            if v > 0:
                return v
        except ValueError:
            pass
        print("  Please type a positive number (or Enter to skip).")


def confirm(msg: str) -> bool:
    return input(f"{msg} [type GO to continue, anything else to skip]: ").strip().upper() == "GO"


def run(cmd: str, **args) -> dict:
    res = hub.move(cmd, timeout=30, **args)
    print(f"  -> result: {res.get('result')} {res.get('error') or ''}")
    if res.get("result") != "done":
        print("  The move did not finish normally (obstacle/tilt/refused?) - "
              "this run can't be used.")
    return res


def main() -> None:
    st = hub.get("/api/state")
    if st.get("ok") is False:
        sys.exit(f"Robot hub not reachable at {config.HUB_URL}. Start it with --real first.")
    if st.get("mode") != "real":
        print("WARNING: the hub is in SIM mode - this would only calibrate the simulator.")
        if not confirm("Continue anyway?"):
            return
    if not (st.get("selftest") or {}).get("moves_allowed"):
        sys.exit("The ESP32 self-test hasn't passed / moves are blocked. Fix that first.")

    ms_m, ms_90 = config.MS_PER_METER, config.MS_PER_90_DEG
    print(f"\nCurrent values: MS_PER_METER={ms_m}  MS_PER_90_DEG={ms_90}")
    print("SAFETY: robot on the floor, 1.5 m clear in front, hand near the battery switch.\n")

    # ---- distance -------------------------------------------------------------
    new_m = []
    for i in range(2):
        if not confirm(f"Distance run {i + 1}/2: drive FORWARD '1 m' ({ms_m} ms)?"):
            break
        print("  Mark the robot's front bumper position on the floor now.")
        if run("move", dir="forward", m=1.0).get("result") != "done":
            continue
        cm = ask_float("  How far did it really go, in cm? ")
        if cm:
            new_m.append(round(ms_m * 100 / cm))
            print(f"  -> this run says MS_PER_METER = {new_m[-1]}")
        if confirm("  Drive it back to the start (backward '1 m')?"):
            run("move", dir="backward", m=1.0)

    # ---- turning ----------------------------------------------------------------
    new_90 = []
    for i in range(2):
        if not confirm(f"Turn run {i + 1}/2: turn LEFT '90°' ({ms_90} ms)?"):
            break
        print("  Note which way the robot faces now (e.g. along a floor tile line).")
        if run("turn", dir="left", deg=90).get("result") != "done":
            continue
        deg = ask_float("  How many degrees did it really turn? ")
        if deg:
            new_90.append(round(ms_90 * 90 / deg))
            print(f"  -> this run says MS_PER_90_DEG = {new_90[-1]}")

    print("\n" + "=" * 56)
    if new_m:
        v = round(sum(new_m) / len(new_m))
        print(f"MS_PER_METER  = {v}      (was {ms_m})")
    if new_90:
        v = round(sum(new_90) / len(new_90))
        print(f"MS_PER_90_DEG = {v}      (was {ms_90})")
    if new_m or new_90:
        print("\nPut these values in BOTH places:")
        print("  1. firmware CONFIG (max_esp32.ino), then re-flash the ESP32")
        print("  2. ~/max-robo/.env (the hub uses them to animate the virtual robot)")
    else:
        print("No measurements taken.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        hub.stop()
        print("\nStopped.")
