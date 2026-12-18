"""
face_id.py - find faces in a camera frame and recognise known people.

Runs 100 % on the Pi (OpenCV YuNet detector + SFace recogniser, models in
models/face/). Photos of known people live in data/faces/<Name>/*.jpg; add a
person by dropping a clear, front-facing photo in a new folder, or from the
website ("Teach my face").

    fid = FaceID()
    faces = fid.analyze(bgr_image)
    # [{"box": [x, y, w, h] (0..1 of the image), "score": 0.93,
    #   "name": "Rinku" or None, "similarity": 0.71}]
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Optional

import numpy as np

import config

log = logging.getLogger("face_id")

try:
    import cv2
except ImportError:              # the hub still runs without face ID
    cv2 = None

DETECT_MAX_SIDE = 640            # downscale before detection (speed on a Pi 4)
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


class FaceID:
    def __init__(self, faces_dir: Path = config.FACES_DIR,
                 det_model: Path = config.FACE_DETECT_MODEL,
                 rec_model: Path = config.FACE_RECOG_MODEL,
                 threshold: float = config.FACE_MATCH_THRESHOLD):
        self.faces_dir = Path(faces_dir)
        self.threshold = threshold
        self._lock = threading.Lock()            # OpenCV nets are not thread-safe
        self.known: list[tuple[str, np.ndarray]] = []
        self.available = False
        self.error: Optional[str] = None
        if cv2 is None:
            self.error = "opencv not installed"
            return
        if not (Path(det_model).exists() and Path(rec_model).exists()):
            self.error = f"face models missing in {Path(det_model).parent}"
            log.warning(self.error)
            return
        try:
            self._det = cv2.FaceDetectorYN.create(str(det_model), "", (320, 320), 0.8, 0.3, 5)
            self._rec = cv2.FaceRecognizerSF.create(str(rec_model), "")
            self.available = True
        except Exception as exc:                 # noqa: BLE001
            self.error = f"could not load face models: {exc}"
            log.error(self.error)
            return
        self.reload_known()

    # ---- known people ------------------------------------------------------
    def reload_known(self) -> int:
        known = []
        if self.faces_dir.is_dir():
            for person in sorted(p for p in self.faces_dir.iterdir() if p.is_dir()):
                for img_path in sorted(person.iterdir()):
                    if img_path.suffix.lower() not in IMAGE_EXTS:
                        continue
                    img = cv2.imread(str(img_path))
                    feat = self._feature_of_largest(img) if img is not None else None
                    if feat is None:
                        log.warning("No face found in %s - skipped", img_path)
                        continue
                    known.append((person.name, feat))
        with self._lock:
            self.known = known
        log.info("Face ID: %d photo(s) of %d people loaded", len(known),
                 len({n for n, _ in known}))
        return len(known)

    def people(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for name, _ in self.known:
            out[name] = out.get(name, 0) + 1
        return out

    def enroll(self, name: str, bgr) -> bool:
        """Save a photo for `name` if it contains a face, and start using it."""
        name = "".join(c for c in name.strip() if c.isalnum() or c in " _-")[:40].strip()
        if not self.available or not name or bgr is None:
            return False
        feat = self._feature_of_largest(bgr)
        if feat is None:
            return False
        folder = self.faces_dir / name
        folder.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(folder / f"enrolled_{time.strftime('%Y%m%d_%H%M%S')}.jpg"), bgr)
        with self._lock:
            self.known.append((name, feat))
        log.info("Face ID: enrolled a new photo of %s", name)
        return True

    # ---- detection / recognition -------------------------------------------
    def _detect(self, bgr):
        """Faces in a downscaled copy. Returns (small_img, faces array, scale)."""
        h, w = bgr.shape[:2]
        scale = min(1.0, DETECT_MAX_SIDE / max(h, w))
        small = cv2.resize(bgr, (int(w * scale), int(h * scale))) if scale < 1 else bgr
        with self._lock:
            self._det.setInputSize((small.shape[1], small.shape[0]))
            _, faces = self._det.detect(small)
        return small, (faces if faces is not None else np.zeros((0, 15))), scale

    def _feature(self, small, face_row):
        with self._lock:
            return self._rec.feature(self._rec.alignCrop(small, face_row)).copy()

    def _feature_of_largest(self, bgr):
        small, faces, _ = self._detect(bgr)
        if len(faces) == 0:
            return None
        biggest = max(faces, key=lambda f: f[2] * f[3])
        return self._feature(small, biggest)

    def _match(self, feat) -> tuple[Optional[str], float]:
        best_name, best = None, 0.0
        with self._lock:
            known = list(self.known)
            for name, ref in known:
                sim = float(self._rec.match(feat, ref, cv2.FaceRecognizerSF_FR_COSINE))
                if sim > best:
                    best_name, best = name, sim
        return (best_name if best >= self.threshold else None), best

    def analyze(self, bgr, recognise: bool = True) -> list[dict]:
        if not self.available or bgr is None:
            return []
        small, faces, _ = self._detect(bgr)
        sh, sw = small.shape[:2]
        out = []
        for f in faces:
            x, y, w, h = (float(v) for v in f[:4])
            item = {"box": [round(x / sw, 4), round(y / sh, 4),
                            round(w / sw, 4), round(h / sh, 4)],
                    "score": round(float(f[-1]), 3), "name": None, "similarity": 0.0}
            if recognise and self.known:
                name, sim = self._match(self._feature(small, f))
                item["name"], item["similarity"] = name, round(sim, 3)
            out.append(item)
        out.sort(key=lambda d: d["box"][2] * d["box"][3], reverse=True)
        return out
