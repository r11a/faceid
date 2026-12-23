"""Objective face-quality measurements used before recognition evidence is counted."""
from dataclasses import asdict, dataclass

import cv2
import numpy as np

# Eye-to-nose share of the eye-to-mouth height in the ArcFace alignment
# template (eyes y=51.7, nose 71.7, mouth 92.4 at 112 px).
NEUTRAL_PITCH_RATIO = 0.49


PICTURE_PX = 96    # 7.6.9: every face is compared at this size


@dataclass
class FaceQuality:
    score: float
    face_px: int
    detection: float
    sharpness: float
    illumination: float
    contrast: float
    frontal: float
    usable: bool
    # Signed vertical head pose from the five landmarks: 0 is frontal,
    # positive looks down, negative looks up. None without five landmarks.
    pitch: float | None = None

    def to_dict(self):
        return asdict(self)


def measure_face_quality(
    bgr: np.ndarray,
    face,
    *,
    min_face_px: int = 48,
    min_quality: float = 0.35,
    diagnostics: dict | None = None,
) -> FaceQuality:
    x1, y1, x2, y2 = [int(v) for v in face.bbox]
    h, w = bgr.shape[:2]
    x1, y1, x2, y2 = max(0, x1), max(0, y1), min(w, x2), min(h, y2)
    crop = bgr[y1:y2, x1:x2]
    face_px = min(max(0, x2 - x1), max(0, y2 - y1))
    if crop.size == 0:
        if diagnostics is not None:
            diagnostics.update(size_rejected=True, detection_rejected=False, score_rejected=False)
        return FaceQuality(0.0, face_px, 0.0, 0.0, 0.0, 0.0, 0.0, False)

    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    lap = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    sharpness = min(1.0, lap / 220.0)
    mean = float(gray.mean())
    std = float(gray.std())
    illumination = max(0.0, 1.0 - abs(mean - 128.0) / 128.0)
    contrast = min(1.0, std / 64.0)
    detection = float(face.det_score)

    frontal = 0.5
    pitch = None
    kps = getattr(face, "kps", None)
    if kps is not None and len(kps) >= 3:
        left_eye, right_eye, nose = np.asarray(kps[:3], dtype=np.float32)
        eye_span = max(float(np.linalg.norm(right_eye - left_eye)), 1.0)
        eye_mid = (left_eye + right_eye) / 2.0
        yaw_offset = abs(float(nose[0] - eye_mid[0])) / eye_span
        roll = abs(float(left_eye[1] - right_eye[1])) / eye_span
        frontal = max(0.0, 1.0 - 1.8 * yaw_offset - 0.8 * roll)
        if len(kps) >= 5:
            mouth_y = float(np.asarray(kps[3:5], dtype=np.float32)[:, 1].mean())
            span = mouth_y - float(eye_mid[1])
            if span > 1.0:
                pitch = float(nose[1] - eye_mid[1]) / span - NEUTRAL_PITCH_RATIO

    size_score = min(1.0, face_px / max(float(min_face_px * 2), 1.0))
    score = (
        0.24 * detection
        + 0.24 * sharpness
        + 0.16 * illumination
        + 0.10 * contrast
        + 0.16 * frontal
        + 0.10 * size_score
    )
    size_ok, detection_ok, score_ok = face_px >= min_face_px, detection >= 0.55, score >= min_quality
    usable = size_ok and detection_ok and score_ok
    if diagnostics is not None:
        diagnostics.update(size_rejected=not size_ok, detection_rejected=not detection_ok,
                           score_rejected=not score_ok)
    return FaceQuality(
        round(score, 4), face_px, round(detection, 4), round(sharpness, 4),
        round(illumination, 4), round(contrast, 4), round(frontal, 4), usable,
        None if pitch is None else round(pitch, 4),
    )


def picture_rank(crop, frontal) -> float:
    """7.6.9: how clearly a cut-out (`crop_face`) shows its person, to choose between pictures of
    the same one.

    The fine detail left at one common size, times how frontal the face is; of two that are about
    as clear the larger one wins. A small face and a smeared one both lack detail, while
    `sharpness` is full for nearly every walking face. Never used for recognition."""
    height, width = crop.shape[:2]
    face = crop[height // 5:height - height // 5, width // 5:width - width // 5]     # without the margin
    if face.size == 0:
        return 0.0
    gray = cv2.resize(cv2.cvtColor(face, cv2.COLOR_BGR2GRAY), (PICTURE_PX, PICTURE_PX),
                      interpolation=cv2.INTER_AREA if min(face.shape[:2]) > PICTURE_PX else cv2.INTER_LINEAR)
    # Hard edges around blown highlights and crushed shadows can look sharp
    # even when the face has lost detail. Discount only for display selection.
    detail = float(cv2.Laplacian(gray, cv2.CV_64F).std())
    exposed = cv2.countNonZero(cv2.inRange(gray, 5, 250)) / gray.size
    return detail * exposed * frontal * face.shape[1] ** .5
