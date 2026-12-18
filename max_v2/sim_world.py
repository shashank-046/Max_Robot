"""
sim_world.py - where the (virtual) robot is, and what its ultrasonics would see.

Pose: x, y in metres, heading in degrees (0 = facing +x, positive = turned left,
counter-clockwise, like a maths angle). There are no wheel encoders, so in REAL
mode this is dead reckoning from move timing - a good picture, not ground truth.

In SIM mode the room (walls + boxes) also produces the ultrasonic distances,
so driving the virtual robot at a wall really triggers the obstacle stop.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional

HC_SR04_MAX_CM = 400.0


@dataclass
class Pose:
    x: float
    y: float
    heading: float           # degrees

    def as_dict(self) -> dict:
        return {"x": round(self.x, 3), "y": round(self.y, 3),
                "heading": round(self.heading % 360, 1)}


@dataclass
class Box:
    x: float                 # min corner
    y: float
    w: float
    h: float

    def as_dict(self) -> dict:
        return {"x": self.x, "y": self.y, "w": self.w, "h": self.h}


def apply_motion(start: Pose, action: str, fraction_ms: float,
                 ms_per_meter: float, ms_per_90: float) -> Pose:
    """Pose after `action` has run for `fraction_ms` milliseconds."""
    if action in ("forward", "backward"):
        d = fraction_ms / ms_per_meter * (1 if action == "forward" else -1)
        rad = math.radians(start.heading)
        return Pose(start.x + d * math.cos(rad), start.y + d * math.sin(rad), start.heading)
    if action in ("turn_left", "turn_right"):
        deg = fraction_ms / ms_per_90 * 90 * (1 if action == "turn_left" else -1)
        return Pose(start.x, start.y, start.heading + deg)
    return Pose(start.x, start.y, start.heading)


def _ray_rect(ox, oy, dx, dy, x0, y0, x1, y1, inside: bool) -> Optional[float]:
    """Distance along the ray to the rectangle edge (slab method)."""
    tmin, tmax = -math.inf, math.inf
    for o, d, lo, hi in ((ox, dx, x0, x1), (oy, dy, y0, y1)):
        if abs(d) < 1e-12:
            if o < lo or o > hi:
                return None
            continue
        t1, t2 = (lo - o) / d, (hi - o) / d
        tmin, tmax = max(tmin, min(t1, t2)), min(tmax, max(t1, t2))
    if tmax < max(tmin, 0):
        return None
    if inside:                                   # leaving the room: far edge
        return tmax if tmax >= 0 else None
    return tmin if tmin >= 0 else None


@dataclass
class World:
    width: float = 4.0
    height: float = 3.0
    robot_len: float = 0.25
    boxes: list[Box] = field(default_factory=lambda: [
        Box(3.2, 0.4, 0.4, 0.5),                 # a "sofa" near the right wall
        Box(0.6, 2.2, 0.6, 0.4),                 # a "table"
    ])

    def start_pose(self) -> Pose:
        return Pose(self.width / 2, self.height / 2, 0.0)

    def distance_cm(self, pose: Pose, rear: bool = False) -> float:
        """What the front (or rear) HC-SR04 would read, in cm (max 400)."""
        heading = pose.heading + (180 if rear else 0)
        rad = math.radians(heading)
        dx, dy = math.cos(rad), math.sin(rad)
        # sensor sits at the bumper
        ox = pose.x + dx * self.robot_len / 2
        oy = pose.y + dy * self.robot_len / 2
        best = _ray_rect(ox, oy, dx, dy, 0, 0, self.width, self.height, inside=True)
        best = best if best is not None else 0.0
        for b in self.boxes:
            t = _ray_rect(ox, oy, dx, dy, b.x, b.y, b.x + b.w, b.y + b.h, inside=False)
            if t is not None and t < best:
                best = t
        return round(min(best * 100, HC_SR04_MAX_CM), 1)

    def clamp(self, pose: Pose) -> Pose:
        """Keep the robot inside the room (when sensors are overridden)."""
        m = self.robot_len / 2
        return Pose(min(max(pose.x, m), self.width - m),
                    min(max(pose.y, m), self.height - m), pose.heading)

    def as_dict(self) -> dict:
        return {"width": self.width, "height": self.height,
                "robot_len": self.robot_len,
                "boxes": [b.as_dict() for b in self.boxes]}
