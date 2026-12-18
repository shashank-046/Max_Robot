"""
voice_commands.py - turn a transcribed sentence into a robot move.

Use it on what the USER said (the Deepgram transcript), not on the LLM's
reply: an answer like "I can't turn left right now" must not move the robot.

    from voice_commands import handle_voice_command
    spoken = handle_voice_command(transcript)
    if spoken:            # it was a movement command and has been executed
        speak(spoken)     # short confirmation, skip the LLM
"""

from __future__ import annotations

import re
from typing import Callable, Optional

import robot_control as rc

_NUM_WORDS = {
    "a": 1, "one": 1, "two": 2, "to": 2, "too": 2, "three": 3, "four": 4,
    "for": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "half a": 0.5, "a half": 0.5,
}
_NUM = r"(\d+(?:\.\d+)?|half a|a half|a|one|two|three|four|five|six|seven|eight|nine|ten|to|too|for)"
_DURATION_RE = re.compile(rf"\bfor\s+{_NUM}\s+(?:second|sec)s?\b")
_SPEED_RE = re.compile(r"\b(?:speed|speed to|set speed to|set speed)\s+(?:to\s+)?(\d{1,3})\s*(?:%|percent)?")


def _num(tok: str) -> Optional[float]:
    tok = tok.strip()
    if tok in _NUM_WORDS:
        return float(_NUM_WORDS[tok])
    try:
        return float(tok)
    except ValueError:
        return None


def _clean(text: str) -> str:
    text = text.lower().replace("-", " ")
    text = re.sub(r"[^a-z0-9%.\s]", " ", text)
    text = re.sub(r"\bmax\b", " ", text)          # "hey max, go forward"
    text = re.sub(r"\bhey\b", " ", text)
    return re.sub(r"\s+", " ", text).strip()


# (pattern, function, spoken confirmation, takes_duration)
# Order matters: more specific phrases first, stop always first.
_COMMANDS: list[tuple[re.Pattern, Callable, str, bool]] = [
    (re.compile(r"^(?:please )?(?:stop|halt|freeze|brake|emergency stop|stay)\b|\b(?:stop moving|stop the robot|stop now|stop stop)\b"),
     rc.stop, "Stopping.", False),
    (re.compile(r"\b(?:u turn|you turn|turn around|180)\b"),
     rc.u_turn, "Turning around.", False),
    (re.compile(r"\bspin (?:to the )?left\b|\bspin anticlockwise\b|\bspin counter ?clockwise\b"),
     rc.spin_left, "Spinning left.", True),
    (re.compile(r"\bspin (?:to the )?right\b|\bspin clockwise\b"),
     rc.spin_right, "Spinning right.", True),
    (re.compile(r"\bpivot (?:to the )?left\b"),
     rc.pivot_left, "Pivoting left.", True),
    (re.compile(r"\bpivot (?:to the )?right\b"),
     rc.pivot_right, "Pivoting right.", True),
    (re.compile(r"\b(?:go|move|drive|come|head)\s+(?:forward|forwards|ahead|straight)\b|^(?:forward|forwards)\b"),
     rc.move_forward, "Moving forward.", True),
    (re.compile(r"\b(?:go|move|drive|back)\s+(?:back|backward|backwards|reverse|up)\b|^(?:reverse|backward|backwards)\b|\breverse\b"),
     rc.move_backward, "Backing up.", True),
    (re.compile(r"\b(?:turn|go|steer)\s+(?:to the\s+)?left\b|^left\b"),
     rc.turn_left, "Turning left.", True),
    (re.compile(r"\b(?:turn|go|steer)\s+(?:to the\s+)?right\b|^right\b"),
     rc.turn_right, "Turning right.", True),
]


def parse(text: str):
    """Return (function, confirmation, seconds_or_None, speed_or_None) or None."""
    t = _clean(text)
    if not t:
        return None

    speed = None
    m = _SPEED_RE.search(t)
    if m:
        speed = max(0, min(100, int(m.group(1))))
    elif re.search(r"\b(?:slow down|slower|slowly)\b", t):
        speed = max(20, rc.robot.speed - 20)
    elif re.search(r"\b(?:speed up|faster|full speed)\b", t):
        speed = 100 if "full speed" in t else min(100, rc.robot.speed + 20)

    seconds = None
    m = _DURATION_RE.search(t)
    if m:
        seconds = _num(m.group(1))

    for pattern, fn, said, takes_duration in _COMMANDS:
        if pattern.search(t):
            return fn, said, (seconds if takes_duration else None), speed

    if speed is not None:                       # "set speed to 50 percent" alone
        return None, f"Speed set to {speed} percent.", None, speed
    return None


def handle_voice_command(text: str) -> Optional[str]:
    """Run a movement command if `text` contains one.

    Returns a short sentence to speak, or None when the text is not a
    movement command (then let the LLM answer as usual).
    """
    try:
        parsed = parse(text)
    except Exception:
        return None
    if parsed is None:
        return None
    fn, said, seconds, speed = parsed

    if speed is not None:
        rc.set_speed(speed)
    if fn is None:
        return said

    if fn in (rc.stop, rc.u_turn):
        ok = fn()
    else:
        ok = fn(seconds)

    if not ok:
        return "I can't reach my motors right now."
    return said


if __name__ == "__main__":
    # Dry run of the parser only - does not need the robot.
    samples = [
        "Hey Max, go forward", "move forward for 3 seconds", "turn left",
        "stop", "please stop", "spin right for two seconds", "do a u-turn",
        "pivot left", "back up", "set speed to 40 percent", "slow down and go forward",
        "what's the weather today", "I can't stop laughing", "tell me about the right brothers",
    ]
    for s in samples:
        p = parse(s)
        print(f"{s!r:45} -> " + ("(not a command)" if p is None else
              f"{getattr(p[0], '__name__', None)} secs={p[2]} speed={p[3]} say={p[1]!r}"))
