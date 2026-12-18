"""face_id.py with the enrolled photo, and sim_world.py geometry."""
import math

import numpy as np
import pytest

import config
from sim_world import Box, Pose, World, apply_motion

cv2 = pytest.importorskip("cv2")
PHOTOS = sorted(config.FACES_DIR.glob("*/*.jpg")) if config.FACES_DIR.exists() else []


@pytest.mark.skipif(not PHOTOS or not config.FACE_RECOG_MODEL.exists(),
                    reason="no enrolled photo or face models")
def test_recognises_enrolled_person_and_ignores_blank(tmp_path):
    from face_id import FaceID
    person = PHOTOS[0].parent.name
    fid = FaceID(faces_dir=config.FACES_DIR)
    assert fid.available and person in fid.people()
    img = cv2.imread(str(PHOTOS[0]))
    faces = fid.analyze(img)
    assert faces and faces[0]["name"] == person and faces[0]["similarity"] > 0.6
    x, y, w, h = faces[0]["box"]
    assert 0 <= x <= 1 and 0 <= y <= 1 and 0 < w < 1 and 0 < h < 1
    assert fid.analyze(np.full((480, 640, 3), 200, np.uint8)) == []
    # mirrored + resized copy still matches (different "camera" view)
    small = cv2.resize(cv2.flip(img, 1), None, fx=0.4, fy=0.4)
    f2 = fid.analyze(small)
    assert f2 and f2[0]["name"] == person
    # enroll into a temp folder
    fid2 = FaceID(faces_dir=tmp_path)
    assert fid2.people() == {}
    assert fid2.enroll("Tester", img) and fid2.people() == {"Tester": 1}
    assert not fid2.enroll("Nobody", np.zeros((100, 100, 3), np.uint8))


def test_motion_model():
    p = Pose(1, 1, 0)
    assert apply_motion(p, "forward", 2000, 4000, 650).x == pytest.approx(1.5)
    assert apply_motion(p, "backward", 4000, 4000, 650).x == pytest.approx(0.0)
    assert apply_motion(p, "turn_left", 650, 4000, 650).heading == pytest.approx(90)
    assert apply_motion(p, "turn_right", 325, 4000, 650).heading == pytest.approx(-45)
    q = apply_motion(Pose(0, 0, 90), "forward", 4000, 4000, 650)
    assert q.x == pytest.approx(0, abs=1e-9) and q.y == pytest.approx(1)


def test_ultrasonic_raycast():
    w = World(4, 3, 0.2, boxes=[])
    p = Pose(2, 1.5, 0)
    assert w.distance_cm(p) == pytest.approx(190)             # 2 m to wall - 0.1 bumper
    assert w.distance_cm(p, rear=True) == pytest.approx(190)
    w.boxes.append(Box(3, 1, 0.5, 1))
    assert w.distance_cm(p) == pytest.approx(90)
    assert w.distance_cm(Pose(2, 1.5, 90)) == pytest.approx(140)
    big = World(10, 10, 0.2, boxes=[])
    assert big.distance_cm(Pose(0.2, 5, 0)) == 400            # HC-SR04 max range
    assert w.clamp(Pose(-1, 9, 0)).x == pytest.approx(0.1)
