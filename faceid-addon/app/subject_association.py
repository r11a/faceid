"""Subject association shared by live snapshots and bounded stream observation.

An event crop supplies only an identity anchor, never liveness or freshness
evidence. Gallery identity scores are deliberately absent from this module.
"""
import time
from dataclasses import replace

import numpy as np

from .face_tracks import FaceTracker
from .quality import measure_face_quality


def _diagnostics(diagnostics, **fields):
    # Passive optional output: a broken consumer cannot alter association.
    try:
        if isinstance(diagnostics, dict):
            diagnostics.update(fields)
    except Exception:
        pass


def usable_faces(image, faces, profile, *, min_face_px, min_quality,
                 apply_roi=True, hour=None, diagnostics=None, local_lighting=False):
    """Return (face, quality) pairs using the existing camera quality policy."""
    profile = profile or {}
    hour = time.localtime().tm_hour if hour is None else hour
    minimum = profile.get('night_min_face_px' if hour >= 19 or hour < 6
                          else 'min_face_px', min_face_px)
    # Only an isolated native trial can use an illuminated night face.
    # All other consumers (including anchors and access) keep their policy.
    lit_floor = max(32, profile.get('min_face_px', min_face_px))
    adaptive = (local_lighting and profile.get('event_source') == 'native'
                and profile.get('liveness_mode') == 'local_only' and not profile.get('native_shadow')
                and len(faces) == 1 and minimum > lit_floor)
    lit = False
    height, width = image.shape[:2]
    result = []
    candidate_count = roi_rejected_count = quality_rejected_count = 0
    size_rejected_count = detection_rejected_count = score_rejected_count = 0
    largest_face_px = 0
    for face in faces:
        candidate_count += 1
        if apply_roi and profile.get('mode') == 'intercom':
            left, top, right, bottom = profile.get('roi', [0, 0, 1, 1])
            x, y = (np.asarray(face.bbox[:2]) + face.bbox[2:]) / 2
            if not (left <= x / max(width, 1) <= right
                    and top <= y / max(height, 1) <= bottom):
                roi_rejected_count += 1
                continue
        gates = {}
        quality = measure_face_quality(image, face, min_face_px=minimum,
                                       min_quality=min_quality, diagnostics=gates)
        largest_face_px = max(largest_face_px, getattr(quality, 'face_px', 0))
        if adaptive and gates.get('size_rejected'):
            # Report only the first blocking condition. Use the same gates
            # for the decision and diagnostics, even with logging disabled.
            low, high = ANCHOR_PITCH_LIMITS
            checks = (
                ('size', quality.face_px >= lit_floor),
                ('detection', not gates.get('detection_rejected') and quality.detection >= .70),
                ('illumination', quality.illumination >= .5),
                ('contrast', quality.contrast >= .25),
                ('sharpness', quality.sharpness >= .35),
                ('frontal', quality.frontal >= ANCHOR_MIN_FRONTAL),
                ('pitch', quality.pitch is not None and low <= quality.pitch <= high),
                ('score', not gates.get('score_rejected') and quality.score >= max(.65, min_quality)),
            )
            blocked = next((key for key, passed in checks if not passed), None)
            _diagnostics(diagnostics, night_gate=blocked or 'accepted')
            if blocked is None:
                # Keep the conservative night score. Only the size gate changes.
                quality = replace(quality, usable=True)
                lit = True
        if quality.usable:
            result.append((face, quality))
        else:
            quality_rejected_count += 1
            size_rejected_count += int(gates.get('size_rejected', False))
            detection_rejected_count += int(gates.get('detection_rejected', False))
            score_rejected_count += int(gates.get('score_rejected', False))
    _diagnostics(diagnostics, candidate_count=candidate_count, usable_count=len(result),
                 roi_rejected_count=roi_rejected_count, quality_rejected_count=quality_rejected_count,
                 size_rejected_count=size_rejected_count, detection_rejected_count=detection_rejected_count,
                 score_rejected_count=score_rejected_count, largest_face_px=largest_face_px,
                 minimum_face_px=lit_floor if lit else minimum, minimum_quality=min_quality,
                 image_width=width, image_height=height)
    if local_lighting:
        _diagnostics(diagnostics, lit_night=lit)
    return result


# A usable anchor below these limits is still used, but it is replaced by a
# better Frigate crop when one arrives (blur or a head turned down to a phone
# makes every later stream face look like a different person).
ANCHOR_MIN_SHARPNESS = 0.25
ANCHOR_MIN_FRONTAL = 0.55
ANCHOR_STRONG_MIN_FACE_PX = 64
# The entrance camera looks down: frontal walk-ups measure about 0.08-0.25 there.
ANCHOR_PITCH_LIMITS = (-0.19, 0.26)


def anchor_grade(details, *, min_face_px=ANCHOR_STRONG_MIN_FACE_PX):
    """Return (strong, rank) for anchor diagnostics from single_anchor()."""
    sharpness = float(details.get('anchor_sharpness') or 0.0)
    frontal = float(details.get('anchor_frontal') or 0.0)
    pitch = details.get('anchor_pitch')
    low, high = ANCHOR_PITCH_LIMITS
    pitch_excess = 0.0 if pitch is None else max(0.0, low - pitch, pitch - high)
    strong = (float(details.get('anchor_face_px') or 0) >= min_face_px
              and sharpness >= ANCHOR_MIN_SHARPNESS and frontal >= ANCHOR_MIN_FRONTAL
              and pitch is not None and pitch_excess == 0.0)
    rank = float(details.get('anchor_quality') or 0.0) - pitch_excess
    return strong, rank


def _anchor_details(quality):
    return {'anchor_' + name: getattr(quality, attribute)
            for name, attribute in (('face_px', 'face_px'), ('sharpness', 'sharpness'),
                                    ('frontal', 'frontal'), ('quality', 'score'), ('pitch', 'pitch'))
            if getattr(quality, attribute, None) is not None}


def local_frame_grade(quality, *, min_face_px=ANCHOR_STRONG_MIN_FACE_PX):
    """Scheduling hint only. Never change eligibility or consult an identity score."""
    details = _anchor_details(quality)
    if len(details) != 5 or not all(np.isfinite(value) for value in details.values()):
        return None
    if not quality.usable:
        return 'weak'
    if quality.face_px < min_face_px:
        return 'distant'
    strong, _ = anchor_grade(details, min_face_px=min_face_px)
    return 'ready' if strong and quality.score >= .60 else 'weak'


def single_anchor(engine, image, profile, *, min_face_px, min_quality, diagnostics=None):
    """Extract exactly one usable subject; crop-local coordinates have no ROI."""
    found = (engine.detect_faces(image) if hasattr(engine, 'detect_faces')
             else engine.faces(image))
    usable = usable_faces(image, found, profile, min_face_px=min_face_px,
                          min_quality=min_quality, apply_roi=False, diagnostics=diagnostics)
    if len(found) != 1 or len(usable) != 1:
        _diagnostics(diagnostics, reason='anchor_face_ambiguous_or_low_quality')
        return None, 'anchor_face_ambiguous_or_low_quality'
    face, quality = usable[0]
    _diagnostics(diagnostics, **_anchor_details(quality))
    if hasattr(engine, 'embed_face'):
        engine.embed_face(image, face)
    observation = FaceTracker._observation(face)
    if observation is None:
        _diagnostics(diagnostics, reason='anchor_embedding_invalid')
        return None, 'anchor_embedding_invalid'
    _diagnostics(diagnostics, reason='association_anchor_ready')
    return observation[1].copy(), 'association_anchor_ready'


def mutual_assignments(anchors, faces, *, diagnostics=None):
    """One-to-one anchor/face matches at cosine .65 and margin .08 both ways.

    Invalid dimensions or nonfinite vectors cannot contribute an assignment;
    input order never resolves a tie. The caller owns motion and history resets.
    """
    observations = [FaceTracker._observation(face) for face in faces]
    scores = np.full((len(anchors), len(faces)), -np.inf)
    for row, anchor in enumerate(anchors):
        try:
            anchor = np.asarray(anchor, dtype=float)
            norm = float(np.linalg.norm(anchor))
            if (anchor.ndim != 1 or not np.isfinite(anchor).all()
                    or not np.isfinite(norm) or norm <= 1e-12):
                continue
            anchor = anchor / norm
        except (TypeError, ValueError):
            continue
        for col, observation in enumerate(observations):
            if observation is not None and anchor.shape == observation[1].shape:
                scores[row, col] = float(np.dot(anchor, observation[1]))
    best = [FaceTracker._unique_best(row) for row in scores]
    reverse = [FaceTracker._unique_best(col) for col in scores.T]
    assignments = [col if col is not None and reverse[col] == row else None
                   for row, col in enumerate(best)]
    if diagnostics is not None:
        try:
            details = []
            for row, values in enumerate(scores):
                finite = sorted((float(value) for value in values if np.isfinite(value)), reverse=True)
                score = finite[0] if finite else None
                alternative = finite[1] if len(finite) > 1 else None
                col = int(np.argmax(values)) if score is not None else None
                other = ([float(value) for index, value in enumerate(scores[:, col])
                          if index != row and np.isfinite(value)] if col is not None else [])
                reason = ('associated' if assignments[row] is not None else
                          'no_usable_candidate' if not len(faces) else
                          'invalid_embedding' if score is None else
                          'anchor_similarity_below_threshold' if score < .65 else
                          'anchor_alternative_ambiguous' if best[row] is None else
                          'anchor_competition_ambiguous')
                details.append({'association_score': score, 'alternative_score': alternative,
                                'association_margin': score-alternative if alternative is not None else None,
                                'reverse_margin': score-max(other) if other and score is not None else None,
                                'reason': reason})
            _diagnostics(diagnostics, candidate_count=len(faces), anchor_count=len(anchors), assignments=details)
        except Exception:
            pass
    return assignments


def overlapping_indices(faces):
    """Return every face index involved in a positive-area box overlap."""
    affected = set()
    for index, face in enumerate(faces):
        a = np.asarray(face.bbox)
        for other_index in range(index + 1, len(faces)):
            b = np.asarray(faces[other_index].bbox)
            if np.all(np.minimum(a[2:], b[2:]) > np.maximum(a[:2], b[:2])):
                affected.update((index, other_index))
    return affected
