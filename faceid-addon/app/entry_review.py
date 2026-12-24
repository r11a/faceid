"""On-demand Frigate recording review. No frames enter the recognition pipeline."""
import math
import re
import threading
import time
from bisect import bisect_left
from collections import Counter, OrderedDict
from urllib.parse import quote

import requests
from fastapi import Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from .access1_admin import require_setup_admin

MAX_EVENTS = 500
WINDOW = 30
OUTCOMES = {"correct", "missed", "wrong", "unknown"}


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str
    extra_labels: list[str] = Field(default_factory=list, max_length=9)


def _time(value):
    return type(value) in (float, int) and math.isfinite(value) and value > 0


def _clips(frigate, camera, after, before, recordings):
    params = {"after": after, "before": before}
    path = f"/api/{quote(camera, safe='')}/recordings"
    if not recordings:
        path = "/api/events"
        params.update(camera=camera, label="person", limit=MAX_EVENTS+1, include_thumbnails=0)
    try:
        with frigate.request("GET", path, params=params, timeout=10) as response:
            if response.status_code != 200:
                raise HTTPException(502, f"Frigate HTTP {response.status_code}")
            data = response.json()
        if not isinstance(data, list):
            raise ValueError()
    except (requests.RequestException, ValueError):
        raise HTTPException(502, "Frigate לא החזיר רשימת הקלטות תקינה") from None

    clips, segments = {}, {}
    truncated = not recordings and len(data) > MAX_EVENTS
    for row in data:
        if not isinstance(row, dict) or row.get("camera", camera) != camera:
            continue
        start, end = row.get("start_time"), row.get("end_time")
        if not _time(start) or not _time(end) or end <= start:
            continue
        if recordings:
            # Absolute half-minute slots keep reviews stable across overlapping
            # searches. Gaps in retention do not create empty clips or misses.
            left, right = max(after, start), min(end, before)
            slot = int(left // WINDOW) * WINDOW
            while left < right and slot < right:
                lo, hi = max(slot, after), min(slot + WINDOW, before)
                key = f"window-{int(lo*1000)}-{int(hi*1000)}"
                clips[key] = (lo, hi, True)
                segments.setdefault(key, []).append((max(left, lo), min(right, hi)))
                slot += WINDOW
        else:
            eid = row.get("id")
            if (row.get("camera") != camera or row.get("label") != "person"
                    or row.get("false_positive") or not after <= start < before
                    or end > time.time() or not isinstance(eid, str)
                    or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", eid)):
                continue
            # Use our own namespace, never treat a caller-provided ID as a URL.
            clips["event-" + eid] = (start, end, bool(row.get("has_clip")))
            if len(clips) >= MAX_EVENTS:
                break
    return clips, segments, truncated


def _coverage(ranges):
    """Union of retained recording segments, without double counting overlap."""
    merged = []
    for left, right in sorted(ranges):
        if merged and left <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(right, merged[-1][1]))
        else:
            merged.append((left, right))
    return merged


def register_entry_review(app, processor, stream_clip):
    admin = [Depends(require_setup_admin)]
    # A review page grants only short-lived references to exact server-sourced
    # intervals. Recheck the administrator and enabled camera for every request.
    recent = OrderedDict()
    lock = threading.Lock()

    def check_camera(camera):
        profiles = getattr(processor, "camera_profiles", None)
        if (not camera or camera in (".", "..") or "/" in camera or "\\" in camera or not profiles
                or not profiles.all().get(camera, {}).get("enabled")):
            raise HTTPException(404, "המצלמה אינה פעילה")
        if processor.audit is None or not getattr(processor.frigate, "base", ""):
            raise HTTPException(503, "יומן הזיהוי או Frigate אינם זמינים")

    def listed(camera, clip_id):
        check_camera(camera)
        with lock:
            item = recent.get((camera, clip_id))
        if not item or time.monotonic() >= item[0]:
            raise HTTPException(409, "יש לרענן את רשימת ההקלטות")
        return item[1:]

    @app.get("/api/entry-review", dependencies=admin)
    def entries(response: Response, camera: str, after: float, before: float, recordings: bool = False):
        check_camera(camera)
        response.headers["Cache-Control"] = "private, no-store"
        if not (_time(after) and _time(before) and 0 < before-after <= (1800 if recordings else 86400)):
            raise HTTPException(400, "טווח הזמן אינו תקין")
        before = min(time.time(), before)
        if after >= before:
            raise HTTPException(400, "טווח הזמן בעתיד")
        clips, segments, truncated = _clips(processor.frigate, camera, after, before, recordings)
        rows, counts = [], Counter()
        if clips:
            labels, audit = processor.audit.entry_review_data(
                camera, min(t[0] for t in clips.values()), max(t[1] for t in clips.values()), list(clips))
            times = [a["ts"] for a in audit]
            references = {}
            for key, (start, end, has_clip) in sorted(clips.items(), key=lambda kv: kv[1][0], reverse=True):
                intervals = _coverage(segments[key]) if recordings else [(start, end)]
                hits = [row for a, b in intervals for row in audit[bisect_left(times, a):bisect_left(times, b)]]
                positives = [hit for hit in hits if hit["person"]]
                outcomes = labels.get(key, [])
                counts.update(outcomes)
                counts["reviewed"] += bool(outcomes)
                counts["unmatched"] += not positives
                # Bound crowded-scene replies and keep positive matches visible.
                shown = (positives + [hit for hit in hits if not hit["person"]])[:24]
                rows.append(dict(id=key, start_ts=start, end_ts=end, has_clip=has_clip,
                                 coverage_seconds=round(sum(b-a for a,b in intervals), 2) if recordings else None,
                                 matches=shown, matches_truncated=len(shown) < len(hits),
                                 label=outcomes[0] if outcomes else None, extra_labels=outcomes[1:]))
                references[camera, key] = (time.monotonic()+1800, start, end, bool(positives), has_clip)
            with lock:
                for key, item in references.items():
                    recent[key] = item
                    recent.move_to_end(key)
                while len(recent) > 2048:
                    recent.popitem(last=False)
        summary = {name: counts[name] for name in (*OUTCOMES, "unmatched", "reviewed")}
        summary["entries"] = sum(counts[k] for k in OUTCOMES)
        return dict(events=rows, summary=summary, truncated=truncated)

    @app.get("/api/entry-review/{clip_id}/clip", dependencies=admin)
    def video(clip_id: str, camera: str, request: Request):
        start, end, _, has_clip = listed(camera, clip_id)
        headers = {"Cache-Control": "private, no-store"}
        if clip_id.startswith("event-") and has_clip:
            return stream_clip(request, clip_id[6:], headers)
        path = f"/api/{quote(camera, safe='')}/start/{start:.3f}/end/{end:.3f}/clip.mp4"
        return stream_clip(request, clip_id, headers, recording_path=path)

    @app.post("/api/entry-review/{clip_id}", dependencies=admin)
    def mark(clip_id: str, camera: str, review: Review):
        start, _, positive, _ = listed(camera, clip_id)
        labels = [review.label, *review.extra_labels]
        if (review.label not in OUTCOMES | {"clear", "duplicate", "exit", "unclear"}
                or (review.extra_labels and review.label not in OUTCOMES)
                or not set(review.extra_labels) <= OUTCOMES
                or (not positive and {"correct", "wrong"}.intersection(labels))):
            raise HTTPException(422, "הסיווג אינו מתאים לאירוע")
        processor.audit.save_entry_review(camera, clip_id, start, [] if review.label == "clear" else labels)
        return {"ok": True}
