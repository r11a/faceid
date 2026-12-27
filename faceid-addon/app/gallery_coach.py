"""Explainable reference-gallery audit used by the learning wizard."""
from __future__ import annotations

from copy import deepcopy
import json
import hashlib
import time
from collections import Counter, defaultdict
from contextlib import nullcontext
from pathlib import Path
import threading

import cv2
import numpy as np
from . import FACE_VECTOR_SIZE

from .engine import crop_face
from .gallery import KEEP_PER_CAMERA
from .quality import measure_face_quality
from .subject_association import ANCHOR_PITCH_LIMITS


_cache_init_lock = threading.Lock()


def _file_signature(path: Path) -> tuple | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino


def _report_signature(gallery, people: dict) -> tuple:
    # Stat references on every request so replacements/removals are visible
    # immediately without decoding images or loading embedding arrays again.
    return (str(gallery.persons_dir), tuple(
        (
            slug, person["name"], tuple(person.get("files") or []),
            json.dumps(person.get("sources") or {}, sort_keys=True),
            tuple(_file_signature(gallery.persons_dir / slug / file)
                  for file in (person.get("files") or [])),
            _file_signature(gallery.persons_dir / slug / "embeddings.npy"),
            _file_signature(gallery.persons_dir / slug / "meta.json"),
        )
        for slug, person in people.items()
    ))


def _image_metrics(path: Path) -> tuple[float, float]:
    image = cv2.cvtColor(path, cv2.COLOR_BGR2GRAY) if isinstance(path, np.ndarray) else cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
    if image is None or image.size == 0:
        return 0.0, 0.0
    sharpness = min(1.0, float(cv2.Laplacian(image, cv2.CV_64F).var()) / 220.0)
    illumination = max(0.0, 1.0 - abs(float(image.mean()) - 128.0) / 128.0)
    return sharpness, illumination


def gallery_coach_report(gallery) -> dict:
    """Rank references by measurable clarity, exposure and added diversity."""
    # Keep one report on its owning gallery, not a process-wide identity cache.
    # The separate lock also coalesces concurrent UI polls without holding the
    # gallery's recognition/mutation lock during image processing.
    with _cache_init_lock:
        if not hasattr(gallery, "_coach_report_lock"):
            gallery._coach_report_lock = threading.Lock()
    with gallery._coach_report_lock:
        people = gallery.persons()
        signature = _report_signature(gallery, people)
        cached = getattr(gallery, "_coach_report_cache", None)
        if cached is not None and cached[0] == signature:
            return deepcopy(cached[1])
        gallery._coach_report_cache = None
        report = _build_report(gallery, people)
        # Do not retain a mixed snapshot if the gallery changed during the audit.
        if _report_signature(gallery, gallery.persons()) == signature:
            gallery._coach_report_cache = (signature, deepcopy(report))
        return report


def add_door_coverage(report: dict, gallery, doors) -> dict:
    """7.6.14: how many photos in use each person has from every camera that opens a door in Access1.

    The match score averages a person's three closest photos, and those that look like a camera's
    picture normally come from that camera. `other` are photos of other cameras and uploads."""
    people = gallery.persons()
    for row in report["people"]:
        person = people.get(row["slug"]) or {}
        count = camera_counts(person)
        row["door_coverage"] = [{"camera": camera, "photos": count[camera], "enough": count[camera] >= KEEP_PER_CAMERA}
                                for camera in sorted(doors)]
        row["other_photos"] = len(person.get("files") or []) - sum(item["photos"] for item in row["door_coverage"])
    return report


def camera_counts(person: dict) -> Counter:
    sources = person.get("sources") or {}
    return Counter((sources.get(file) or {}).get("camera") for file in person.get("files") or [])


def _build_report(gallery, people: dict) -> dict:
    reports = []
    for slug, person in people.items():
        files = list(person.get("files") or [])
        pdir = gallery.persons_dir / slug
        try:
            embeddings = np.load(pdir / "embeddings.npy")
        except (OSError, ValueError):
            embeddings = np.zeros((len(files), FACE_VECTOR_SIZE), dtype=np.float32)
        rows = []
        for index, file in enumerate(files):
            sharpness, illumination = _image_metrics(pdir / file)
            if len(files) > 1 and index < len(embeddings):
                similarities = embeddings @ embeddings[index]
                similarities[index] = -1.0
                nearest = float(similarities.max())
                novelty = min(1.0, max(0.0, (1.0 - nearest) / 0.35))
            else:
                nearest, novelty = 0.0, 1.0
            score = 0.45 * sharpness + 0.25 * illumination + 0.30 * novelty
            reasons = []
            if sharpness < 0.3:
                reasons.append("מטושטשת")
            if illumination < 0.35:
                reasons.append("תאורה קיצונית")
            if nearest > 0.94:
                reasons.append("דומה מאוד לתמונה אחרת")
            rows.append({
                "file": file, "url": f"media/persons/{slug}/{file}",
                "score": round(score, 3), "sharpness": round(sharpness, 3),
                "illumination": round(illumination, 3), "novelty": round(novelty, 3),
                "recommendation": "לבדיקה" if reasons else "מומלצת",
                "reasons": reasons,
            })
        cameras = sorted({
            source.get("camera") for source in (person.get("sources") or {}).values()
            if source.get("camera")
        })
        advice = []
        if len(files) < 5:
            advice.append("הוסיפו לפחות 5 תמונות ברורות")
        if len(cameras) < 2:
            advice.append("הוסיפו תמונות ממצלמה או זווית נוספת")
        if sum(bool(row["reasons"]) for row in rows) > max(1, len(rows) // 4):
            advice.append("עברו על התמונות שסומנו לבדיקה")
        reports.append({
            "slug": slug, "person": person["name"], "images": rows,
            "cameras": cameras, "advice": advice or ["הכיסוי נראה מאוזן"],
            "review_count": sum(bool(row["reasons"]) for row in rows),
        })
    return {
        "people": reports,
        "summary": {
            "people": len(reports),
            "images": sum(len(report["images"]) for report in reports),
            "review": sum(report["review_count"] for report in reports),
        },
        "method": (
            "הציון מסביר חדות, תאורה וגיוון מול שאר התמונות. הוא מסייע לבחירה "
            "ואינו משנה את הגלריה בעצמו."
        ),
    }


def _view(face):
    # Image-relative direction, corrected for the roll of the eye line.
    points = np.asarray(getattr(face, 'kps', None), dtype=float)
    if points.shape != (5, 2) or not np.isfinite(points).all():
        return None
    eye = points[1] - points[0]
    squared = float(eye @ eye)
    if squared < 25:
        return None
    offset = float((points[2] - points[:2].mean(axis=0)) @ eye) / squared
    return 'left' if offset < -.12 else 'right' if offset > .12 else 'center'


def reference_matches(gallery, processor, slug, vector):
    matches = gallery.match_candidates(vector, limit=2)
    if not matches or matches[0][0] != slug:
        return False
    score = matches[0][2]
    other = matches[1][2] if len(matches) > 1 else 0.
    return (score >= max(.55, getattr(processor, 'match_thr', .5))
            and score - other >= max(.10, getattr(processor, 'match_margin', .08))
            and gallery.match_ignored(vector) < getattr(processor, 'ignore_thr', .5))


def review_references(gallery, processor, engine, slug, person, cache):
    # User-requested, local-only work. Never fetch missed images or run this
    # model pass from the automatic gallery report / dashboard poll.
    audit = processor.audit
    deadline = time.monotonic() + 8
    angles = dict(center=0, left=0, right=0)
    seen = {s.get('event_id') for s in person.get('sources', {}).values()}
    candidates = []
    partial = False

    def infer(image, detect, *args):
        if time.monotonic() >= deadline:
            raise TimeoutError
        work = getattr(engine, 'background_work', None)
        with work(timeout=.35) if work else nullcontext():
            return detect(image, *args)

    try:
        for filename in person['files']:
            path = gallery.persons_dir / slug / filename
            signature = (slug, filename, _file_signature(path))
            if signature not in cache:
                image = cv2.imread(str(path)) if signature[-1] else None
                faces = infer(image, engine.detect_faces) if image is not None else []
                if len(cache) >= 512:
                    cache.pop(next(iter(cache)))
                cache[signature] = _view(faces[0]) if len(faces) == 1 else None
            view = cache[signature]
            if view:
                angles[view] += 1

        with audit._connection() as con:
            rows = con.execute('''SELECT event_id,camera,start_ts FROM events
                WHERE status='recognized' AND person=? AND (ground_truth IS NULL OR ground_truth=person)
                AND confirmations>=2 ORDER BY start_ts DESC LIMIT 200''', (person['name'],)).fetchall()
        # 7.6.14: cameras with fewer than three photos first, taking turns, so that a busy
        # camera does not use up the few pictures one review looks at.
        have, turn = camera_counts(person), defaultdict(int)
        order = []
        for event_id, camera, ts in rows:
            if event_id not in seen:
                order.append((have[camera] >= KEEP_PER_CAMERA, turn[camera], event_id, camera, ts))
                turn[camera] += 1
        order.sort(key=lambda row: row[:2])     # stable: the latest event first within a turn
        checked = 0
        for _, _, event_id, camera, ts in order:
            try:
                data = audit.evidence_path(event_id).read_bytes()
            except OSError:
                continue
            image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR) if data else None
            if image is None or min(image.shape[:2]) < 60:
                continue
            if checked >= 12:
                break
            checked += 1
            faces = infer(image, engine.detect_faces)
            if len(faces) != 1:
                continue
            face = faces[0]
            view = _view(face)
            q = measure_face_quality(image, face, min_face_px=60,
                                     min_quality=max(.60, getattr(processor,'min_face_quality',.35)))
            low, high = ANCHOR_PITCH_LIMITS
            if (not view or not q.usable or q.sharpness < .30 or q.frontal < .38
                    or q.pitch is None or not low <= q.pitch <= high):
                continue
            # Yield the GPU between detection and a single approved-quality
            # embedding. Never recognize bystanders from a group photograph.
            if getattr(face, 'normed_embedding', None) is None:
                infer(image, engine.embed_face, face)
            crop = crop_face(image, face.bbox)
            candidate, _ = gallery.prepare_reference(crop, face.normed_embedding)
            if (not candidate or not reference_matches(gallery, processor, slug, candidate['embedding'])
                    or gallery.reference_duplicate(slug, candidate)):
                continue
            candidates.append(dict(angle=view, camera=camera, event_ts=ts, event_id=event_id,
                                   score=q.score, digest=hashlib.sha256(data).digest(), **candidate))
    except TimeoutError:
        partial = True

    suggestions = []
    for row in sorted(candidates, key=lambda r: (not angles[r['angle']], r['score']), reverse=True):
        if (sum(row['camera'] == s['camera'] for s in suggestions) < KEEP_PER_CAMERA
                and all(row['embedding'] @ s['embedding'] < .90 for s in suggestions)):
            suggestions.append(row)
    return dict(angles=angles, missing=[k for k,v in angles.items() if not v],
                unmeasured=len(person['files'])-sum(angles.values()), partial=partial), suggestions
