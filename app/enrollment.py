"""Safe face selection for photo enrollment.

An uploaded family photo must never silently enroll the largest bystander. This
module keeps that selection policy small and independently testable.
"""
from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO

import numpy as np
from . import FACE_VECTOR_SIZE


@dataclass(frozen=True)
class EnrollmentSelection:
    face: object | None
    index: int | None
    reason: str
    candidates: list[dict]


def choose_enrollment_face(
    faces, reference_embeddings=None, *, requested_index: int | None = None,
    min_face_px: int = 60, auto_threshold: float = 0.45,
    auto_margin: float = 0.08,
) -> EnrollmentSelection:
    """Select one safe face or ask the UI for an explicit choice."""
    eligible = []
    for index, face in enumerate(faces or []):
        width = int(face.bbox[2] - face.bbox[0])
        height = int(face.bbox[3] - face.bbox[1])
        face_px = min(width, height)
        if face_px >= int(min_face_px):
            eligible.append((index, face, face_px))

    if requested_index is not None:
        selected = next((row for row in eligible if row[0] == requested_index), None)
        if selected is None:
            return EnrollmentSelection(None, None, "invalid_selection", [])
        return EnrollmentSelection(selected[1], selected[0], "user_selected", [])

    if not eligible:
        return EnrollmentSelection(None, None, "no_usable_face", [])
    if len(eligible) == 1:
        return EnrollmentSelection(eligible[0][1], eligible[0][0], "single_face", [])

    references = np.asarray(reference_embeddings) if reference_embeddings is not None else None
    scores = []
    if references is not None and references.ndim == 2 and len(references):
        for _, face, _ in eligible:
            scores.append(float(np.max(references @ face.normed_embedding)))
        order = np.argsort(scores)[::-1]
        best = int(order[0])
        runner_up = float(scores[int(order[1])]) if len(order) > 1 else 0.0
        if scores[best] >= auto_threshold and scores[best] - runner_up >= auto_margin:
            index, face, _ = eligible[best]
            return EnrollmentSelection(face, index, "clear_gallery_match", [])

    candidates = []
    for position, (index, face, face_px) in enumerate(eligible):
        candidates.append({
            "index": index,
            "bbox": [float(value) for value in face.bbox[:4]],
            "face_px": face_px,
            "match_score": round(scores[position], 3) if scores else None,
        })
    return EnrollmentSelection(None, None, "needs_selection", candidates)


def registration_photo(raw, engine, *, min_face_px=100, min_quality=.4):
    """A registrar upload must contain exactly one face, before quality filtering."""
    import cv2
    from PIL import Image
    from .engine import crop_face
    from .quality import measure_face_quality
    if not isinstance(raw, bytes) or not raw or len(raw) > 10 * 1024 * 1024:
        raise ValueError('נדרשת תמונה תקינה עד 10 מגה־בייט')
    try:
        with Image.open(BytesIO(raw)) as picture:
            if picture.format not in ('JPEG', 'PNG') or picture.width * picture.height > 20_000_000:
                raise ValueError
            picture.verify()
        image = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise ValueError
    except Exception:
        raise ValueError('נדרשת תמונה תקינה בפורמט JPEG או PNG, עד 20 מגה־פיקסל') from None
    if max(image.shape[:2]) > 2000:
        scale = 2000 / max(image.shape[:2])
        image = cv2.resize(image, None, fx=scale, fy=scale)
    faces = list(engine.faces(image))
    if len(faces) != 1:
        raise ValueError('יש לשלוח תמונה ברורה של אדם אחד בלבד')
    selection = choose_enrollment_face(faces, min_face_px=min_face_px)
    if selection.face is None:
        raise ValueError('הפנים קטנות מדי; שלח תמונה קרובה יותר')
    quality = measure_face_quality(image, selection.face, min_face_px=min_face_px, min_quality=min_quality)
    if not quality.usable:
        raise ValueError('התמונה מטושטשת, חשוכה או בזווית קשה; שלח תמונה ברורה יותר')
    embedding = np.asarray(selection.face.normed_embedding, dtype=np.float32)
    if embedding.shape != (FACE_VECTOR_SIZE,) or not np.isfinite(embedding).all():
        raise ValueError('לא ניתן לחשב פנים מהתמונה; נסה תמונה אחרת')
    return crop_face(image, selection.face.bbox), embedding, quality.to_dict()
