"""6.10.0 (ported from standalone S4): FaceID's own wake-up (the "native" event source).

For each camera set to `event_source: native` (or `native_shadow`), one reader stays open on
the camera's recognition stream (its main stream, or Frigate's restream). The face detector
looks at it a few times per second. A face inside the door area (the camera's `roi`) opens a
Sighting on the first check that sees it.

7.6.7: one loop. The pictures of these checks are also the samples: each one goes straight to the
stream observer, which runs the normal pipeline on it (quality, liveness, decision, walk test,
history). The checks follow each other quickly until the person is recognized.

- The sighting box is the face box, widened, in the reader's own pixels (`space: stream`).
- Up to three door faces receive separate sightings. Ambiguous crossings end affected
  sightings; even a lone face must pass spatial continuity checks. They decide which face
  continues a sighting, never whose face it is: every sample still proves that itself.
- Access1 is asked once per person until that person has left: the door area showed no face for
  2 s, or no face that can be this person was in valid frames for 10 s while others stay (7.6.8).
  Claims survive stream failures; time without video proves nothing.
- 2 s of valid frames without a face end it. No fresh frame for 1 s ends it at once and the
  camera shows as unavailable.
- Shadow cameras (Frigate keeps waking FaceID) only log when the native trigger would have
  woken FaceID; the observer skips their sightings as `other_event_source`.

Recognition, liveness, thresholds, decision and the Access1 request are not touched here.
"""
import hashlib
import logging
import math
import re
import threading
import time
from collections import deque
from contextlib import nullcontext
from statistics import median

import cv2
import numpy as np

from . import ENTRY8, access1_sightings, event_sources, live_frames
from .face_tracks import FaceTracker
from .camera_profiles import MAX_NATIVE_CAMERAS, TRIGGER_FPS
from .quality import picture_rank
from .presence import HOLD_SECONDS, STALE_SECONDS, LOCAL_VISIT_GAP
from .resources import camera_tag as resource_camera_tag
from .subject_association import ANCHOR_STRONG_MIN_FACE_PX
from .vaapi_source import VaapiCapture

log = logging.getLogger(__name__)

AWAY_SECONDS = 10.0    # valid frames without this person, beside others, before a new door request;
                       # Access1 refuses a repeated one within 10 s of the last
VISIT_MAX_GAP = 300.0  # 7.6.10: after this long without valid video a Camera Path visit starts anew
RESTORED_CLAIM = "restored-after-restart"   # 7.6.11: a claim taken from the request journal
ABSENCE_MAX_GAP = 1.5  # allow scheduling jitter at the one-Hz active rate
UPDATE_SECONDS = 0.5   # box refresh while the face stays
BOX_WIDEN = 0.5        # face box grows by half its size on each side
CPU_FPS = 2.0          # checks per second at most without a GPU (S4.2)
IDLE_FPS = 1.0         # only after continuous trusted absence
SAMPLE_SECONDS = 10.0  # quick checks of a person who is not recognized; then the normal rate again
COMPARE_SECONDS = 1.0  # between two looks whether a recognized person's place was taken
PICTURE_LOOKS = 10     # 7.6.9: so many of these looks may also give the event a clearer picture
LEFT = ('face_left', 'face_track_changed')  # 7.6.15: valid video showed the place empty or somebody else in it;
                       # after lost video, crossing faces or a stopped camera nobody knows
MAX_CAMERAS = MAX_NATIVE_CAMERAS
SYNC_SECONDS = 5.0
MAX_PEOPLE = 3
NEAR_WIDTHS = 1.0
# Trigger FPS governs an empty door area. A person who is not recognized yet is checked at
# CONFIRM_FPS, about as often as the sampler did before 7.6.7. A local-only camera takes three
# initial checks within 1.25 s instead; a first qualifying vote can request a single priority
# follow-up while its frame remains current.
CONFIRM_FPS = 6.0
CONFIRM_WINDOW = 1.25
CONFIRM_CHECKS = 3
DOOR_BURST_FPS = 8.0


def native_capture(url, decode):
    """GPU decode when available (the tested path); otherwise FFmpeg on the processor,
    handing over only every step-th frame."""
    def software(address, width, step):
        return VaapiCapture(address, width=width, step=step, device=None, checksum_option=False)

    return live_frames.open_capture(url, decode, software_factory=software)


def _picture(image, box):
    """The wake-up picture: the widened face box cut from the frame (history card of the event)."""
    if image is None or not box:
        return None
    x1, y1, x2, y2 = (int(v) for v in box['box'])
    crop = image[max(0, y1):y2, max(0, x1):x2]
    return crop.copy() if crop.size else None


def _slug(camera):
    slug = re.sub(r'[^A-Za-z0-9_.-]', '_', camera)
    if len(slug) <= 80:
        return slug
    # Camera names may have up to 128 characters: two long names sharing their first
    # 80 must not share event IDs. Shorter names keep their existing IDs.
    return f"{slug[:71]}-{hashlib.sha256(camera.encode('utf-8')).hexdigest()[:8]}"


def _bbox(face):
    return tuple(float(v) for v in face.bbox)


def _near(previous, current):
    """7.3.0: plausible motion of one face between two checks (boxes x1, y1, x2, y2)."""
    old_w, new_w = previous[2] - previous[0], current[2] - current[0]
    if old_w <= 0 or new_w <= 0 or not 0.5 <= new_w / old_w <= 2.0:
        return False
    dx = (current[0] + current[2] - previous[0] - previous[2]) / 2
    dy = (current[1] + current[3] - previous[1] - previous[3]) / 2
    return (dx * dx + dy * dy) ** 0.5 <= NEAR_WIDTHS * min(old_w, new_w)


def _continuous_motion(path, old, new, shape):
    """Check a single moving patch across decoded frames, never infer identity."""
    if len(path) < 4:
        return 'missing_path'
    h, w = path[0][1].shape
    scale = np.array([w / shape[1], h / shape[0]])
    a, b = (np.asarray(box).reshape(2, 2) * scale for box in (old, new))
    size, target_size = a[1] - a[0], b[1] - b[0]
    if np.any(size < 16) or np.any(size > 128) or np.any(np.abs(target_size / size - 1) > .35):
        return 'scale'
    center = a.mean(axis=0)
    target = b.mean(axis=0)
    if np.linalg.norm((target-center) / size) > 8:
        return 'jump'
    half = np.floor(size * .4).astype(int)
    at, gray = path[0]
    origin = None
    for tick, image in path[1:]:
        if image.shape != (h, w) or not 0 < tick - at <= .27:
            return 'gap'
        x, y = np.rint(center).astype(int)
        dx, dy = half
        if x < dx or y < dy or x+dx > w or y+dy > h:
            return 'edge'
        patch = gray[y-dy:y+dy, x-dx:x+dx]
        if patch.std() < 10:
            return 'low_detail'
        if origin is None:
            origin = patch
        left, top = max(0, x-4*dx), max(0, y-4*dy)
        area = image[top:y+4*dy, left:x+4*dx]
        scores = cv2.matchTemplate(area, patch, cv2.TM_CCOEFF_NORMED)
        _, best, _, (u, v) = cv2.minMaxLoc(scores)
        if not best >= .72:
            return 'weak'
        scores[max(0, v-dy):v+dy+1, max(0, u-dx):u+dx+1] = -1
        if best - scores.max() < .08:
            return 'ambiguous'
        center = np.array([left+u+dx, top+v+dy])
        at, gray = tick, image
    if np.any(np.abs(center - target) > .28 * target_size):
        return 'destination'
    # Compare the two actual detector crops. Following rounded deltas
    # across many previews can drift several pixels even on a straight walk.
    x, y = np.rint(target).astype(int)
    dx, dy = np.floor(target_size * .4).astype(int)
    if x < dx or y < dy or x+dx > w or y+dy > h:
        return 'edge'
    last = cv2.resize(gray[y-dy:y+dy, x-dx:x+dx], origin.shape[::-1])
    if last.std() < 10 or not cv2.matchTemplate(last, origin, cv2.TM_CCOEFF_NORMED)[0, 0] >= .6:
        return 'appearance'
    return 'continuous'


def _growing_approach(path, old, new, shape, *, diagnostics=None):
    """Check motion on a common scale, for the visit clock only.

    Never feed these crops to recognition. Even a similar-looking replacement
    can follow the same path, so a successful bridge restarts identity votes.
    """
    h, w = path[0][1].shape
    scale = np.array([w / shape[1], h / shape[0]])
    a, b = (np.asarray(box).reshape(2, 2) * scale for box in (old, new))
    size, end_size = a[1] - a[0], b[1] - b[0]
    def reject(reason):
        if diagnostics is not None:
            diagnostics['reason'] = reason
        return False

    if np.any(size < 10) or np.any(end_size > 128):
        return reject('size')
    growth = end_size / size
    delta = b.mean(axis=0) - a.mean(axis=0)
    # A large but gradual approach is still eligible for the clock only.
    # Require two independently checked legs, each within the original limits.
    def plausible(ratio):
        return (1.1 <= ratio[0] <= 1.65 and 1 <= ratio[1] <= 1.65
                and abs(ratio[0] - ratio[1]) <= .25)

    split = not plausible(growth)
    middle = len(path) // 2
    if split:
        if len(path) < 7 or np.any(growth > 2) or path[-1][0] <= path[0][0]:
            return reject('ratio')
        fraction = (path[middle][0] - path[0][0]) / (path[-1][0] - path[0][0])
        first = 1 + (growth - 1) * fraction
        if not plausible(first) or not plausible(growth / first):
            return reject('ratio')
    distance = np.linalg.norm(delta / size)
    if distance > 8:
        return reject('jump')

    # Interpolate the expected crop by time, not frame number. Verify the
    # texture and competing matches at each step using the ordinary path test.
    start = path[0][0]
    duration = path[-1][0] - start
    normalized = []
    previous = start
    for tick, image in path:
        dt = tick - previous
        if (image.shape != (h, w) or not duration > 0 or not start <= tick <= start+duration
                or (normalized and not 0 < dt <= .27)
                or distance * dt / duration > 1.5):
            return reject('gap')
        box = a + (b-a) * ((tick-start) / duration)
        if np.any(box[0] < 1) or np.any(box[1] >= (w-1, h-1)):
            return reject('edge')
        x, y = box.mean(axis=0)
        sx, sy = (32, 38) / (box[1]-box[0])
        matrix = np.float32([[sx, 0, 96-sx*x], [0, sy, 96-sy*y]])
        normalized.append((tick, cv2.warpAffine(image, matrix, (192, 192))))
        previous = tick
    fixed = (80, 77, 112, 115)
    result = _continuous_motion(normalized, fixed, fixed, (192, 192))
    if (result == 'appearance' or (split and result == 'continuous')) and len(normalized) >= 7:
        # A gradual turn can change the endpoint crop despite a complete
        # path. Require two complete overlapping checks around the midpoint.
        # This route can keep time only and always starts identity over.
        for segment in (normalized[:middle+1], normalized[middle:]):
            result = _continuous_motion(segment, fixed, fixed, (192, 192))
            if result != 'continuous':
                return reject('turn_' + result)
    return result == 'continuous' or reject(result)


class _Restarted:
    """7.6.13: one camera after a start. A face seen during its first AWAY_SECONDS of valid video was
    there before: when it is recognized later, also much later, its request of before the restart
    still counts. A face that looks down is nobody yet; that does not make it somebody new."""
    __slots__ = ('slugs', 'spent', 'seconds', 'marked', 'events', 'gone')

    def __init__(self, slugs):
        self.slugs = slugs          # who had asked; None after a lost journal: anybody
        self.spent = set()          # who was refused once; they ask as usual after leaving
        self.seconds = 0.0
        self.marked = []            # faces from before, not recognized yet
        self.events = deque(maxlen=64)
        self.gone = None            # valid video since one of them was lost unrecognized

    def covers(self, slug):
        return slug not in self.spent and (self.slugs is None or slug in self.slugs)

    def watch(self, people, seconds):
        """One valid check. False once nobody from before can be there any more."""
        self.seconds += seconds
        if self.gone is not None:
            self.gone += seconds
            if self.gone >= AWAY_SECONDS:
                self.gone = None
        here = [person for person in people if person.streak]
        for person in self.marked:
            # Recognized people have their claim; only a face without a name can come back unnoticed.
            if not any(person is other for other in here) and not person.settled:
                self.gone = 0.0
        early = self.seconds < AWAY_SECONDS
        for person in here:
            if person.before is None:
                person.before = early or self.gone is not None
            if person.before and person.event and person.event not in self.events:
                self.events.append(person.event)
        self.marked = [person for person in here if person.before]
        return early or bool(self.marked) or self.gone is not None


class _Person:
    """7.3.0: one door face followed from check to check; `event` is its sighting id."""
    __slots__ = ('bbox', 'streak', 'last_face', 'last_update', 'event', 'opened', 'checks', 'priority_used', 'reacquired',
                 'settled', 'slug', 'compared', 'strange', 'looks', 'rank', 'picture', 'before', 'seen_us', 'replaced')

    def __init__(self, bbox, now):
        self.bbox, self.streak, self.last_face, self.last_update, self.event = bbox, 0, now, 0.0, None
        self.opened, self.checks = now, 0
        self.priority_used = self.settled = False
        self.reacquired = None
        self.before = None  # 7.6.13: in view since before FaceID started (see _Restarted)
        self.slug = None    # whom the pipeline recognized, or sees in the latest picture
        self.compared, self.strange = now, 0
        self.looks, self.rank, self.picture = 0, None, None     # the clearest picture since then
        self.replaced = False   # 7.6.17: somebody else stands here now; no delay of another person holds them up
        self.seen_us = 0    # 7.6.15: the last picture after the recognition that clearly matched them


class Watcher:
    """One camera's trigger: decides from detected faces; the loop feeds it frames."""

    def __init__(self, source, camera, url, profile):
        self.source, self.camera, self.url = source, camera, url
        self.shadow = event_sources.camera_source(profile) != event_sources.NATIVE
        self.local_only = profile.get("liveness_mode") == "local_only"
        self.pad_required = profile.get("liveness_mode") == "required"
        self.fast_recognition = bool(profile.get('fast_recognition'))
        # Opt-in for the isolated 8.0.0 experiment. Never enabled by a camera
        # profile or by the running service.
        self.entry_sample_wake = False
        self._entry_waited = None
        self._pad_finish_event = None
        self._approach_turn_event = None
        self.fps = float(profile.get('trigger_fps') or TRIGGER_FPS)
        self.rewake_seconds = float(profile.get('rewake_seconds') or 0)
        self.roi = profile.get('roi') or [0.0, 0.0, 1.0, 1.0]
        self.min_face_px = int(profile.get('min_face_px') or 0)
        self.reader = None
        self.stop_event = threading.Event()
        self.thread = None
        self._idle_view = None
        self._early_probe_after = 0.0
        self._motion_wake = False
        self._single_frame = False
        self._vote_sizes = deque(maxlen=16)
        self._vote_shape = None
        self._approach_frame = None  # one borrowed decoded frame, consumed by the next detection only
        self._approach = None  # Only a clock + box, never identity evidence.
        self.people = []
        self.empty_since = None     # no face and no missing picture since then: the slow idle rate
        self.empty_seconds = None   # 7.6.8: video without a face since the last one; a hiccup does not start over
        self.skipped = 0
        self.missing_frame = False
        self.last_frame = None      # (generation, sequence)
        self._woken_by = None       # 7.10.2: the decode that last ended a wait without a last_frame
        self.last_pts = None
        self.last_backend_generation = None
        self.last_frame_at = None
        self.started_at = None
        self.state = 'connecting'
        self.wakes = 0
        self.last_wake = None
        self.quiet_until = 0.0      # 6.10.2: no new wake before this (after a recognized event)
        self.detect_ms = None
        self.looked_at, self.looked = -math.inf, 0      # 7.6.20: see `_still_here`
        self.searched_at = -math.inf    # 7.6.7: the last picture that was searched as a whole
        self._full_due = None           # a local crop may not postpone the next normal whole scan
        self.focus_checks = 0
        self.dispatch_lock = threading.RLock()

    # ---- decisions (no I/O except the source callbacks) ----

    def _door_faces(self, faces, shape, min_px=None):
        height, width = shape[:2]
        left, top, right, bottom = self.roi
        min_px = self.min_face_px if min_px is None else min_px
        inside = []
        for face in faces:
            x1, y1, x2, y2 = (float(v) for v in face.bbox)
            cx, cy = (x1 + x2) / 2 / width, (y1 + y2) / 2 / height
            if x2 - x1 >= min_px and left <= cx <= right and top <= cy <= bottom:
                inside.append(face)
        return inside

    @staticmethod
    def _box(face, shape, frame_time):
        height, width = shape[:2]
        x1, y1, x2, y2 = (float(v) for v in face.bbox)
        dx, dy = (x2 - x1) * BOX_WIDEN, (y2 - y1) * BOX_WIDEN
        return {'box': [max(0.0, x1 - dx), max(0.0, y1 - dy), min(float(width), x2 + dx), min(float(height), y2 + dy)],
                'frame_time': frame_time, 'space': 'stream'}

    @property
    def active(self):
        """The first open sighting id (None when no sighting is open)."""
        return next((person.event for person in self.people if person.event is not None), None)

    def _match(self, door):
        """7.3.0: pair each followed person with this check's door faces.

        Returns (pairs, crossed, new): a pair needs exactly one plausible face for the person
        and exactly one plausible person for the face; persons with more than one candidate
        either way are `crossed`; faces in no pair are `new`. Every pair needs plausible spatial motion."""
        boxes = [_bbox(face) for face in door]
        near = [[_near(person.bbox, box) for box in boxes] for person in self.people]
        # 7.6.7: a walking face moves further than its own width between two checks. What the near
        # places leave over is paired over a wider distance when it is unambiguous both ways. A
        # held sighting survives a short absence; it competes, but only a lone one is continued.
        far = [(i, j) for i, person in enumerate(self.people) if not any(near[i])
               for j, box in enumerate(boxes) if not any(row[j] for row in near)
               and FaceTracker._plausible_motion(np.asarray(person.bbox), np.asarray(box))]
        lone = len(self.people) == len(boxes) == 1
        for i, j in far:
            if sum(i == other for other, _ in far) == sum(j == other for _, other in far) == 1:
                near[i][j] = bool(lone or self.people[i].streak)
        per_face = [sum(row[j] for row in near) for j in range(len(door))]
        pairs, crossed = [], []
        for i, person in enumerate(self.people):
            candidates = [j for j, ok in enumerate(near[i]) if ok]
            if len(candidates) == 1 and per_face[candidates[0]] == 1:
                pairs.append((person, door[candidates[0]]))
            elif len(candidates) > 1 or any(per_face[j] > 1 for j in candidates):
                crossed.append(person)
        used = {id(face) for _, face in pairs}
        return pairs, crossed, [face for face in door if id(face) not in used]

    def _observe_approach(self, faces, shape, arrival):
        """Time an unambiguous small face in the ROI before a wake-up (diagnostics only)."""
        old, self._approach = self._approach, None
        if self.shadow or self.people or len(faces) != 1 or not self._door_faces(faces, shape, 0):
            return
        box = _bbox(faces[0])
        start = arrival
        if (old and not self.missing_frame and old[2] == shape[:2]
                and self.last_frame_at is not None and 0 < arrival-self.last_frame_at <= ABSENCE_MAX_GAP
                and _near(old[1], box)):
            start = old[0]
        self._approach = (start, box, shape[:2])

    def _settled(self, person):
        """The pipeline is done with this person's sighting (recognized or ignored). It stays true
        while the person is there, also after the finished event has left the memory."""
        if not person.settled and person.event:
            person.settled, person.slug = self.source.recognized(person.event), self.source.identity(person.event)
        return person.settled

    def _event_state(self, person):
        events = getattr(getattr(self.source, 'processor', None), 'events', None)
        return (events.get(person.event) or {}) if isinstance(events, dict) else {}

    def _pending(self, person):
        if not person.event or not person.streak or self.missing_frame:
            return False
        state = self._event_state(person)
        if not state or state.get('done') or not state.get('direct_local') or not state.get('local_only'):
            return False
        votes = getattr(state.get('decision'), 'observations', None)
        return bool(votes and votes[-1]['status'] == 'recognized_candidate'
                    and state.get('local_sample_at') == self.last_frame_at)

    def _motion(self, person, face, shape, previous, arrival):
        # A lone approach can start below the quality floor. Never carry
        # identity across such a gap, even if the motion is continuous.
        state = self._event_state(person)
        if (not self._gpu_trial() or not self._single_frame or not person.streak
                or self.missing_frame or state.get('done') or not state.get('direct_local')
                or not state.get('local_only') or self._vote_shape != shape[:2]):
            return 'ineligible'
        if previous is None or not .35 <= arrival - previous <= ABSENCE_MAX_GAP:
            return 'interval'
        path_fn = getattr(type(self.reader), 'motion_path', None)
        if path_fn is None:
            return 'missing_path'
        path = path_fn(self.reader, previous, arrival, self.reader.generation)
        if not path or path[0][0] != previous or path[-1][0] != arrival:
            return 'missing_path'
        box = _bbox(face)
        result = _continuous_motion(path, person.bbox, box, shape)
        if result == 'continuous' and state.get('local_sample_at') != previous:
            return 'approach_restart'
        if result == 'scale':
            details = {}
            if _growing_approach(path, person.bbox, box, shape, diagnostics=details):
                return 'approach_restart'
            return 'scale_' + details['reason']
        return result

    def frame(self, faces, shape, now, frame_time, image=None, arrived=None):
        """One distinct frame's detections (`image`: the frame, for the wake-up picture)."""
        try:
            valid_faces = all(len(face.bbox) == 4 and all(math.isfinite(float(v)) for v in face.bbox)
                              and face.bbox[2] > face.bbox[0] and face.bbox[3] > face.bbox[1]
                              for face in faces)
        except (AttributeError, TypeError, ValueError):
            valid_faces = False
        if not valid_faces:
            self.state = 'error'
            self.end('invalid_detections', now)
            return
        arrival = now if arrived is None else arrived
        if self.last_frame_at is not None and not 0 <= arrival - self.last_frame_at <= ABSENCE_MAX_GAP:
            # A fresh frame after a scheduler stall cannot confirm a prior face or absence.
            self.end('stream_unavailable', now)
        previous = self.last_frame_at
        for person in self.people:
            self._settled(person)
        door = self._door_faces(faces, shape)
        self._observe_approach(faces, shape, arrival)
        pairs, crossed, new = self._match(door)
        # A different walker can occupy a settled box after a gap. Only
        # reopen a matched box; unrelated held sightings stay intact.
        # Same-person confirmations still collapse into one visit, and the
        # door claim keeps that person at one Access1 request.
        for person, face in list(pairs):
            if not person.streak and self._settled(person):
                self._end(person, 'face_left', now)
                self.people.remove(person)
                pairs.remove((person, face))
                new.append(face)
        motion_event = restart_event = None
        if self.local_only and not self.shadow and new and self.people:
            reason = 'multiple_faces_or_tracks'
            if len(faces) == len(self.people) == 1 and not crossed:
                person = self.people[0]
                reason = self._motion(person, new[0], shape, previous, arrival)
                if reason in ('continuous', 'approach_restart'):
                    pairs, new = [(person, new[0])], []
                    if reason == 'continuous':
                        motion_event = person.event
                    else:
                        # Keep one visit and its start time, never override the
                        # tracker's spatial gate or count a pre-bridge vote.
                        restart_event = person.event
                        person.priority_used = False
            if getattr(getattr(self.source, 'processor', None), 'timing_diagnostics', False) is True:
                log.info('Local motion camera=%s result=%s gap_ms=%.1f tracks=%d faces=%d',
                         self.camera, reason, (arrival-previous)*1000 if previous is not None else 0,
                         len(self.people), len(faces))
        self._single_frame = len(faces) == len(door) == 1
        self.missing_frame = False
        self.last_frame_at = arrival
        for person in crossed:
            self._end(person, 'faces_crossed', now)
            self.people.remove(person)
        seen = set()
        for person, face in pairs:
            seen.add(id(person))
            person.bbox, person.last_face = _bbox(face), now
            person.streak += 1
            if person.event is not None:
                person.checks += 1
            box = self._box(face, shape, frame_time)
            if person.event is None:
                if person.replaced or now >= self.quiet_until:
                    self._start(person, box, frame_time, now, image)
            elif not self.shadow or now - person.last_update >= UPDATE_SECONDS:
                person.last_update = now
                extra = {'restart_evidence': True} if person.event == restart_event else {}
                self.source.emit(self, 'update', box=box, event_id=person.event, **extra)
        for person in [p for p in self.people if id(p) not in seen and p not in crossed]:
            person.streak = 0
            if person.event is None:
                self.people.remove(person)
            elif now - person.last_face >= HOLD_SECONDS:
                self._end(person, 'face_left', now)
                self.people.remove(person)
        for face in new:
            if len(self.people) >= MAX_PEOPLE:
                break
            person = _Person(_bbox(face), now)
            person.streak = 1
            self.people.append(person)
            # 7.6.7: the first picture opens the sighting and is its first sample.
            # Identity and liveness still require fresh, distinct pictures.
            if now >= self.quiet_until:
                self._start(person, self._box(face, shape, frame_time), frame_time, now, image)
        if door:
            self._approach = None
        self.state = 'no_face' if not door else 'face' if len(door) == 1 else 'faces'
        elapsed = arrival - previous if previous is not None and arrival - previous <= ABSENCE_MAX_GAP else 0.0
        after_restart = None if self.shadow else getattr(self.source, 'after_restart', None)
        if after_restart is not None:
            after_restart(self.camera, self.people, elapsed)
        self.source.present(self.camera, [(person.slug, None if person.settled else person.opened) for person in self.people
                                          if person.streak and person.slug and not person.strange], elapsed)
        # 7.3.1: the door area is empty only without any face in it (also a small one).
        if door or self._door_faces(faces, shape, 0):
            self.empty_since = self.empty_seconds = None
        else:
            self.empty_since = now if self.empty_since is None else self.empty_since
            self.empty_seconds = 0.0 if self.empty_seconds is None else self.empty_seconds + elapsed
            if self.empty_seconds >= HOLD_SECONDS:
                self.source.release(self.camera)
                self._idle_view = self._preview(image) if image is not None else None
        return motion_event

    def _compare(self, image, faces, now):
        """7.6.8: who stood right behind a recognized person can take their place between two checks,
        without a picture that shows both or nobody. Look now and then whether the face still is that
        person; another known person gets a sighting of their own at once (7.6.19). A stranger must show
        twice, with no picture of the person in between: in poor light the same face scored like a
        stranger's in 9 of 414 clear pictures.

        7.6.9: a person comes closer after the door request. The clearest of the first looks that
        surely show them is kept beside the picture of the recognition.

        7.6.16: a local-only camera looks too, so the next person there gets an event of their own.
        It needs neither the clearer picture nor the time for Access1."""
        replaced = False
        if self.shadow:
            return replaced
        for person in self.people:
            if not (person.event and person.streak and person.settled) or now - person.compared < COMPARE_SECONDS:
                continue
            face = next((face for face in faces if _bbox(face) == person.bbox), None)
            if face is not None:
                person.compared = now
                seen = self.source.observations.compare(self.camera, image, face, person.slug)
                person.strange = 0 if seen in ('match', 'same') else person.strange + (seen == 'stranger')
                if person.slug and person.looks < PICTURE_LOOKS and not self.local_only:
                    self._look(person, image, face, seen)
                if seen == 'other' or person.strange >= 2:
                    self._end(person, 'face_track_changed', now)
                    if seen == 'other':
                        # 7.6.19: this picture clearly shows another known person, so their sighting
                        # opens with it. It proves nothing by itself: all evidence starts from zero.
                        frame_time, replaced = self._frame_wall(), True
                        self._start(person, self._box(face, image.shape, frame_time), frame_time, now, image)
                elif seen == 'match' and not self.local_only:
                    person.seen_us = round(self._frame_wall() * 1_000_000)
        return replaced

    def _still_here(self, image, faces, now):
        """7.6.20: somebody who asked for the door is not recognized any more, but a face without a
        name is in view. Two people close together get no name, and a fourth one is not followed.
        Such a face is looked at before the first person counts as gone: one face a second, after
        the recognition has had its picture. It only holds back a second request."""
        if self.shadow or now - self.looked_at < COMPARE_SECONDS:
            return
        missing = self.source.missing(self.camera)
        if not missing:
            return
        unnamed = []
        for face in self._door_faces(faces, image.shape):
            person = next((person for person in self.people if person.streak and person.bbox == _bbox(face)), None)
            if person is None:
                if len(self.people) >= MAX_PEOPLE:
                    unnamed.append((face, math.inf))
            elif not (person.settled or person.slug) and now - person.opened >= COMPARE_SECONDS \
                    and not getattr(self._event_state(person).get('decision'), 'observations', None):
                unnamed.append((face, person.opened))
        if unnamed:
            face, since = unnamed[self.looked % len(unnamed)]
            self.looked_at, self.looked = now, self.looked + 1
            slug = self.source.observations.resembles(self.camera, image, face)
            # A face from before the request may be their portrait on the wall (see `present`).
            if slug in missing and since >= missing[slug]:
                self.source.still_here(self.camera, slug)

    def _look(self, person, image, face, seen):
        if not person.looks:
            person.rank = self.source.picture_rank(person.event, person.slug)
        person.looks += 1
        found = self.source.observations.picture(self.camera, image, face) if seen == 'match' and person.rank is not None else None
        if found and found[0] > person.rank:
            person.rank, person.picture = found[0], (found[1], self._frame_wall())
        if person.looks == PICTURE_LOOKS:
            self._hand_over(person)

    def _frame_wall(self):
        """When the present picture was taken."""
        return self.source.wall() - (self.source.clock() - self.last_frame_at)

    def _hand_over(self, person):
        picture, person.picture = person.picture, None
        if picture is not None:
            self.source.processor.add_better_picture(person.event, *picture)

    def no_frame(self, now):
        """No new frame this turn: after STALE_SECONDS the stream counts as unavailable."""
        self.empty_since = None
        self.missing_frame = True
        self._approach_frame = None
        self._approach = None
        reference = self.last_frame_at if self.last_frame_at is not None else self.started_at
        if reference is None:
            self.started_at = reference = now
        if now - reference >= STALE_SECONDS:
            self.state = 'unavailable'
            self.end('stream_unavailable', now)

    def _start(self, person, box, frame_time, now, image=None):
        self.wakes += 1
        person.opened, person.settled, person.slug, person.replaced = now, False, None, False
        if self.local_only:
            # A different walker can open a fresh event on the same box.
            person.checks, person.priority_used, person.reacquired = 0, False, None
        person.compared, person.strange = now, 0
        person.looks, person.rank, person.picture, person.seen_us = 0, None, None, 0
        self.last_wake = frame_time
        person.last_update = now
        event_id = base = f'native-{_slug(self.camera)}-{int(frame_time * 1000)}'
        number = 2
        while any(other.event == event_id for other in self.people):
            event_id, number = f'{base}-{number}', number + 1   # 7.3.0: two wakes on one frame
        person.event = event_id
        if self.shadow:
            log.info('Native trigger (shadow) on %s: face in the door area', self.camera)
            self.source.emit(self, 'new', box=box, start_time=frame_time, event_id=event_id)
            return
        log.info('Native trigger on %s: face in the door area (event %s)', self.camera, event_id)
        self.source.emit(self, 'new', box=box, start_time=frame_time, event_id=event_id,
                         image=_picture(image, box))

    def _end(self, person, reason, now=None):
        if person.event is None:
            return
        self._hand_over(person)
        if reason in LEFT and self._settled(person) and person.slug:
            self.source.left(person.event, person.seen_us)
        if not self.shadow:
            # 6.10.2: a person who was just recognized does not open a new event at once
            # (looking away and back); anyone else waits at most REWAKE_SECONDS.
            # 7.6.16: nor does somebody else in their place wait.
            if self.rewake_seconds and self._settled(person) and reason != 'face_track_changed':
                self.quiet_until = (self.source.clock() if now is None else now) + self.rewake_seconds
            self.source.emit(self, 'end', reason=reason, event_id=person.event, seen_once=not person.checks)
        person.event, person.replaced = None, reason == 'face_track_changed'

    def end(self, reason, now=None):
        """End every open sighting on this camera (stream lost, camera changed, error)."""
        self._approach_frame = None
        self.empty_since = self.empty_seconds = None
        self._approach = None
        for person in self.people:
            self._end(person, reason, now)
        self.people = []

    # ---- loop ----

    def _on_gpu(self):
        if not getattr(self.reader, 'gpu_decoding', False):
            return False
        processor = getattr(self.source, 'processor', None)
        return str(getattr(getattr(processor, 'engine', None), 'native_device', '')).startswith('GPU')

    def _gpu_trial(self):
        return self.local_only and not self.shadow and self._on_gpu()

    def _priority_candidates(self):
        # One priority turn per sighting, even when the first qualifying
        # sample arrives after the ordinary short acquisition burst.
        if not self._gpu_trial() or self.last_frame_at is None:
            return []
        age = self.source.clock() - self.last_frame_at
        if not 0 <= age < ABSENCE_MAX_GAP:
            return []
        return [p for p in self.people if not p.priority_used and self._pending(p)]

    def _retry_due(self):
        if (self.missing_frame or self.last_frame_at is None or not self._gpu_trial()
                or not 0 <= self.source.clock() - self.last_frame_at <= .5):
            return False
        # A fresh candidate after a split can need a full scan even with
        # another walker in view. Never reuse that candidate on another frame.
        if self.last_frame and any(p.reacquired == self.last_frame and self._pending(p) for p in self.people):
            return True
        if not self._single_frame or len(self.people) != 1:
            return False
        state = self._event_state(self.people[0])
        return not state.get('done') and state.get('retry_at') == self.last_frame_at

    @staticmethod
    def _opening_burst(person, now):
        return person.checks < CONFIRM_CHECKS and 0 <= now - person.opened <= CONFIRM_WINDOW

    def _confirming(self, candidates=None):
        now = self.source.clock()
        if not self.local_only:
            # 7.6.7: until everybody with an open sighting is recognized, every check is a sample.
            return not self.shadow and any(
                person.event and not self._settled(person) and now - person.opened <= SAMPLE_SECONDS
                for person in self.people)
        if self.missing_frame or self.state not in ('face', 'faces') or not self._gpu_trial():
            return False
        if candidates is None:
            candidates = self._priority_candidates()
        if candidates or self._retry_due():
            return True
        for person in self.people:
            if not person.event or not person.streak or self._settled(person):
                continue
            state = self._event_state(person)
            if state.get('done'):
                continue
            # Only tune the extra burst for a lone local face. Ordinary
            # sampling and every usable sample remain available at any size.
            if len(self.people) == 1 and self._single_frame and state.get('direct_local'):
                # A lone approaching face may outlast the initial burst before
                # reaching the night minimum. No priority, crop or vote credit.
                if (self.last_frame_at is not None and state.get('night_probe_at') == self.last_frame_at
                        and person.checks < 3 * CONFIRM_CHECKS and 0 <= now - person.opened <= 2 * CONFIRM_WINDOW
                        and 0 <= now - self.last_frame_at < ABSENCE_MAX_GAP):
                    return True
                if (self.last_frame_at is not None
                        and self.last_frame_at in (state.get('quality_burst_at'), state.get('approach_burst_at'))
                        and state.get('local_sample_at') == self.last_frame_at
                        and 0 <= now - self.last_frame_at < ABSENCE_MAX_GAP):
                    return True
                if state.get('distant_streak', 0) >= 2 and not self._pending(person):
                    continue
            if self._opening_burst(person, now):
                return True
        return False

    def _selection(self, confirming):
        """7.6.7: where this check looks. A followed face is also searched around its last place.
        While one person is being recognized that square is enough between two searches of the
        whole picture, which keep their normal rate: a second person is noticed as soon as before."""
        if self.local_only or self.shadow or not self.people:
            return {}
        square = (confirming and len(self.people) == 1 and self.people[0].streak and not self.missing_frame
                  and self.source.clock() - self.searched_at < 1 / self._ceiling())
        return {'around': [person.bbox for person in self.people], 'whole': not square}

    def _newer_pts(self, record):
        pts = record.get('pts_ms')
        return (type(pts) in (int, float) and type(self.last_pts) in (int, float)
                and math.isfinite(pts) and 0 < self.last_pts < pts)

    def _follows_last(self, record):
        return (record['generation'] == self.last_frame[0] and record['sequence'] > self.last_frame[1]
                and 0 < record['arrived'] - self.last_frame_at <= .70 and self._newer_pts(record))

    def _approach_successor(self, record):
        """Borrow one decoded frame before a slow embed can skip a distant walker's turn."""
        if (not self._single_frame or len(self.people) != 1 or not record.get('whole_picture', True)
                or not hasattr(type(self.reader), 'record_is_current') or not hasattr(type(self.reader), 'frame_key')):
            return None
        person = self.people[0]
        if (person.priority_used or person.settled or not person.event
                or person.bbox[2] - person.bbox[0] >= ANCHOR_STRONG_MIN_FACE_PX
                or self.reader.frame_key() in (None, self.last_frame)):
            return None
        successor = self.reader.frame_record()
        if successor and successor['image'].shape == record['image'].shape and self._follows_last(successor):
            return successor
        return None

    def _local_region(self, record):
        """One focused look between whole scans, after waiting for the detector.

        Use the 320 detector on original pixels only for one unambiguous,
        unconfirmed local approach. Never crop two consecutive pictures, a
        pending vote, or a new generation. The engine falls back to the full
        frame on a miss, clipping or ambiguity in the square.
        """
        full = (), True
        if (not self._gpu_trial() or self.missing_frame or not self._single_frame
                or len(self.people) != 1 or not self.last_frame or self.last_frame_at is None
                or self.last_frame_at != self.searched_at
                or not 0 <= self.source.clock() - self.searched_at < 1 / self._ceiling()
                or record['generation'] != self.last_frame[0] or record['sequence'] <= self.last_frame[1]
                or self.last_backend_generation != getattr(self.source.processor.engine, 'backend_generation', 0)
                or self._vote_shape != record['image'].shape[:2]
                or not 0 < record['arrived'] - self.last_frame_at <= .70
                or not self._newer_pts(record)):
            return full
        person = self.people[0]
        state = self._event_state(person)
        if (not person.event or not person.streak or person.settled or state.get('done')
                or not state.get('local_only') or not state.get('direct_local')
                or state.get('local_sample_at') != self.last_frame_at
                or state.get('last_grade') not in ('distant', 'weak')
                or state.get('candidate_starts') or self._pending(person)):
            return full
        return (person.bbox,), False

    def _entry_region(self, record):
        # Select the native-pixel square *after* the GPU wait. Never use a
        # stale box as the only view of the scene, even after a queue stall.
        if (not self.last_frame or self.last_frame_at is None
                or self.last_backend_generation != getattr(self.source.processor.engine, 'backend_generation', 0)
                or record['generation'] != self.last_frame[0]
                or self._vote_shape != record['image'].shape[:2]):
            return (), True
        selection = self._selection(True)
        return selection.get('around', ()), selection.get('whole', True) or not self._follows_last(record)

    def _detect(self, engine, *, confirming=False):
        backend_generation = None
        held, self._approach_frame = self._approach_frame, None

        def admit(record):
            nonlocal backend_generation
            backend_generation = getattr(engine, 'backend_generation', 0)
            return (not self.stop_event.is_set()
                    and (record['generation'], record['sequence']) != self.last_frame)

        # Hold one reference for a real, single local vote only. Keep draining
        # the decoder. Ordinary scans still select the latest image after waiting.
        preferred = None
        if (confirming and self.last_frame and self.last_pts is not None and self._single_frame
                and len(self.people) == 1 and self._priority_candidates()
                and hasattr(type(self.reader), 'record_is_current')):
            candidate = None
            if (held and held[0] == self.people[0].event and held[1] == self.last_frame
                    and 0 <= self.source.clock() - held[2]['arrived'] <= .50
                    and self.reader.record_is_current(held[2])):
                candidate = held[2]
            if candidate is None:
                candidate = self.reader.frame_record()
            if candidate and self._follows_last(candidate):
                preferred = candidate
        queued = time.perf_counter()
        live_work = getattr(engine, 'live_work', None)
        wakeup_work = getattr(engine, "wakeup_work", None)
        # Only a follow-up uses the outer confirmation priority for detection.
        if confirming:
            scheduled = nullcontext()
        else:
            scheduled = wakeup_work(shadow=self.shadow) if wakeup_work else live_work() if live_work else nullcontext()
        with resource_camera_tag(self.camera), scheduled:
            detect_record = getattr(engine, 'detect_frame_record', None)
            if detect_record is not None:
                selection = {'preferred': preferred} if preferred is not None else self._selection(confirming)
                if (confirming and not selection and getattr(engine, 'supports_region_selection', False) is True
                        and self._gpu_trial()):
                    selection = {'select_region': self._local_region}
                elif (confirming and self.pad_required and self.fast_recognition and not self.shadow
                      and not self.local_only and self._on_gpu() and selection.get('whole') is False
                      and getattr(engine, 'supports_region_selection', False) is True):
                    selection = {'select_region': self._entry_region}
                record, faces = detect_record(self.reader, admit=admit, **selection)
            else:
                record = self.reader.frame_record()
                faces = []
                if record is not None and admit(record):
                    faces = engine.detect_faces(record['image'])
                else:
                    record = None
        if record is not None and record.get('processing_rejected'):
            record = None
        if record is not None:
            self.detect_ms = round((time.perf_counter() - queued) * 1000, 1)
            if record.get('whole_picture', True):
                self.searched_at = record['arrived']
                self._full_due = None
            elif self._gpu_trial():
                self.focus_checks += 1
                self._full_due = self.searched_at + 1 / self._ceiling()
        return record, faces, backend_generation

    def _dispatch_detection(self, record, faces, backend_generation, engine, now):
        self._approach_frame = None
        generation = getattr(self.reader, 'generation', record['generation'] if record else None)
        current_backend = getattr(engine, 'backend_generation', 0)
        if self.last_frame is not None and self.last_frame[0] != generation:
            reason = 'stream_generation_changed'
        elif self.last_backend_generation is not None and self.last_backend_generation != current_backend:
            reason = 'backend_changed'
        else:
            reason = None
        if reason is not None:
            if reason == 'stream_generation_changed' and not self.local_only:
                # 7.6.6: a short video restart is not a new visit. The observer starts its
                # evidence over; a gap the next frame cannot bridge still ends the event.
                self.empty_since = None
                self._single_frame = False
                for person in self.people:
                    person.priority_used = False
            else:
                self.end(reason, now)
                self.last_frame_at, self.started_at = None, now
            self.state, self.last_frame = 'connecting', None
            self.last_backend_generation = None

        current_record = getattr(self.reader, 'record_is_current', None)
        if (record is None or record['generation'] != generation or backend_generation != current_backend
                or not 0 <= now - record['arrived'] <= STALE_SECONDS
                or (current_record is not None and not current_record(record))):
            self.no_frame(now)
            return
        # Only two consecutive, current observations of one visible walker
        # may use a short-lived reference. Any miss or change breaks the link.
        predecessor = None
        if (record.get('whole_picture', True) and self._gpu_trial()
                and self._single_frame and len(self.people) == len(faces) == 1
                and not self.missing_frame and self.last_frame and self.last_frame_at is not None
                and self._vote_shape == record['image'].shape[:2] and self._follows_last(record)):
            predecessor = self.last_frame[1]
        self.last_frame = (record['generation'], record['sequence'])
        self.last_pts = record.get('pts_ms')
        self.last_backend_generation = current_backend
        motion_event = self.frame(faces, record['image'].shape, now, self.source.wall() - (now - record['arrived']),
                                  record['image'], record['arrived'])
        if motion_event:
            record = dict(record, motion_event=motion_event)
        if self._compare(record['image'], faces, now):
            predecessor = None      # the picture before shows the person who stood here until now
        if not self.shadow and self.active is not None:
            # Calibration is per watcher and image geometry. Only a primary
            # confirmed visit contributes a size. No pictures or identities.
            shape = record['image'].shape[:2]
            if self._vote_shape != shape:
                self._vote_sizes.clear()
                self._vote_shape = shape
            successor = None
            if self._gpu_trial():
                record = dict(record, focus_px=self._focus_px(),
                              local_predecessor=predecessor if self._single_frame and len(self.people) == 1 else None)
                successor = self._approach_successor(record)
            with resource_camera_tag(self.camera):
                self.source.observations.local_frame(self.camera, self.reader, record, faces)
            if self._gpu_trial() and record.get('whole_picture', True):
                for person in self.people:
                    if person.priority_used and person.reacquired is None and self._pending(person):
                        # The opening burst already schedules a full scan. Save
                        # the single recovery turn for a later interruption.
                        if self._opening_burst(person, self.source.clock()):
                            continue
                        state = self._event_state(person)
                        # Priority was already spent on a previous candidate.
                        # If this is the first vote since a reset, shorten one
                        # interval only. No GPU priority, anchor or vote transfer.
                        if (state.get('frame_key') == self.last_frame and state.get('retry_at') != record['arrived']
                                and all(o['status'] in ('unknown', 'ambiguous')
                                        for o in state['decision'].observations[:-1])):
                            person.reacquired = self.last_frame
            if self._gpu_trial() and len(self.people) == 1 and self._single_frame:
                if successor and self._pending(self.people[0]):
                    self._approach_frame = self.people[0].event, self.last_frame, successor
                st = self._event_state(self.people[0])
                if st.get('retry_at') == record['arrived']:
                    # One replacement burst, with priority only if the new
                    # image earns a fresh vote after the reset.
                    self.people[0].priority_used = False
                px = st.get('first_candidate_px')
                if (st.get('done') and st.get('recognition_occurrence') == 'arrival'
                        and st.get('local_sample_at') == record['arrived'] and px and px > 0
                        and not st.get('size_recorded')):
                    self._vote_sizes.append(int(px))
                    st['size_recorded'] = True
        self._still_here(record['image'], faces, now)

    def _focus_px(self):
        # Anticipate the typical first vote by about one small growth step.
        samples = self._vote_sizes.copy()
        target = round(.90 * median(samples)) if len(samples) >= 3 else 2 * self.min_face_px
        return min(ANCHOR_STRONG_MIN_FACE_PX, max(32, self.min_face_px, target))

    def _pad_followup(self, *, approaching=False):
        """Prioritize fresh, subject-bound live samples for bounded follow-ups.

        Scheduling hint only. Never retain an image, change the required
        number of frames or reuse evidence after an observation reset.
        """
        if (self.missing_frame or not self._single_frame or len(self.people) != 1
                or not self.last_frame or self.last_frame_at is None
                or self.last_frame[0] != getattr(self.reader, 'generation', None)
                or self.last_backend_generation != getattr(self.source.processor.engine, 'backend_generation', 0)
                or not 0 <= self.source.clock() - self.last_frame_at <= STALE_SECONDS):
            return []
        person = self.people[0]
        if not person.event or not person.streak or person.settled:
            return []
        state = self._event_state(person)
        pad = state.get('liveness') or {}
        if (not state.get('direct_local') or state.get('done') or state.get('local_only')
                or state.get('local_sample_at') != self.last_frame_at
                or pad.get('mode') != 'required' or state.get('access_submitted')):
            return []
        if approaching:
            # One scheduling hint for a distant face. Never treat an
            # insufficient image as live or consume a real proof turn.
            history = state.get('liveness_history') or ()
            if (self.fast_recognition and self._approach_turn_event != person.event
                    and not person.priority_used and not state.get('stream_samples')
                    and 0 <= self.source.clock() - person.opened <= CONFIRM_WINDOW
                    and history and history[-1].get('state') == 'insufficient'
                    and all(sample.get('live') is None for sample in history)):
                return [person]
            return []
        # At most one extra turn for the last independent sample. A generic
        # two-frame PAD verdict is not the entry camera's proof.
        proof = state.get('stream_liveness') or {}
        if person.priority_used:
            if not (self.fast_recognition and self._pad_finish_event != person.event
                    and state.get('stream_samples') == proof.get('live_frames') == 2
                    and proof.get('required_frames') == 3 and proof.get('state') == 'pending'):
                return []
        elif pad.get('state') != 'pending':
            return []
        if state.get('liveness_subject') and state.get('stream_samples'):
            return [person]
        return []

    def run(self):
        clock = self.source.clock
        self.started_at = clock()
        engine = self.source.processor.engine
        while not self.stop_event.is_set():
            began = clock()
            try:
                if self.reader is None:
                    with self.dispatch_lock:
                        if self.stop_event.is_set():
                            break
                        self.reader = self.source.pool.acquire_observation(self.camera, self.url)
                    if self.reader is None:
                        self.state = 'capacity'
                        self.stop_event.wait(SYNC_SECONDS)
                        continue
                if hasattr(type(self.reader), 'frame_key'):
                    key = self.reader.frame_key()
                else:
                    record = self.reader.frame_record()
                    key = (record['generation'], record['sequence']) if record else None
                # Only a readiness check; the scheduler selects the frame after waiting.
                record, faces, backend_generation = None, (), None
                trial = getattr(engine, 'local_gpu_work', None) if self._gpu_trial() else None
                if isinstance(self.reader, live_frames.LiveFrameReader):
                    self.reader.motion_enabled = bool(trial)
                candidates = self._priority_candidates() if trial else []
                confirming = self._confirming(candidates)
                # Leave room for one non-preemptible call and frame jitter.
                continuity_in = None
                if confirming and self.last_frame_at is not None:
                    age = clock() - self.last_frame_at
                    if 0 <= age < ABSENCE_MAX_GAP:
                        continuity_in = max(0.0, ABSENCE_MAX_GAP - age - 0.55)
                live_work = getattr(engine, 'live_work', None)
                pad_turn = nullcontext()
                approach = []
                if trial:
                    work = trial(continuity_in=continuity_in, pending=bool(candidates), motion=self._motion_wake)
                else:
                    work = live_work() if confirming and live_work else nullcontext()
                    # 7.8.1: a required-PAD camera used to return to the back
                    # of the queue between detection and embedding. Share the
                    # existing bounded GPU handoff, keeping the live reservation
                    # and latest-frame admission. The first scan stays WAKEUP.
                    if (self.pad_required and not self.shadow and self._on_gpu()
                            and (not self.people or confirming)):
                        schedule = getattr(engine, 'local_gpu_work', None)
                        if schedule:
                            candidates = self._pad_followup() if confirming else []
                            if confirming and self.fast_recognition and not candidates:
                                approach = self._pad_followup(approaching=True)
                            options = {'continuity_in':continuity_in} if self.fast_recognition else {}
                            if self.fast_recognition and candidates:
                                options['entry'] = True
                            pad_turn = schedule(pending=bool(candidates or approach), motion=self._motion_wake,
                                                **options)
                with work, pad_turn:
                    if key is not None and key != self.last_frame:
                        try:
                            record, faces, backend_generation = self._detect(engine, confirming=confirming)
                            if record is not None:
                                if approach:
                                    self._approach_turn_event = approach[0].event
                                for person in candidates:
                                    if self.pad_required and person.priority_used:
                                        self._pad_finish_event = person.event
                                    person.priority_used = True
                            if candidates and record is not None and getattr(self.source.processor, 'timing_diagnostics', False) is True:
                                log.info('Local followup camera=%s sequence=%s pending=%d wait_ms=%.1f',
                                         self.camera, record['sequence'], len(candidates),
                                         record.get('detection_scheduler_wait_ms', 0.0))
                        except TimeoutError:
                            if not self.shadow:
                                raise
                            self.skipped += 1
                            self.empty_since = None
                            self.stop_event.wait(max(0.0, 1.0 / self.rate() - (clock() - began)))
                            continue
                    with self.dispatch_lock:
                        if not self.stop_event.is_set():
                            self._dispatch_detection(record, faces, backend_generation, engine, clock())
            except Exception:
                log.exception('Native trigger on %s failed; retrying', self.camera)
                self.state = 'error'
                with self.dispatch_lock:
                    if not self.stop_event.is_set():
                        self.end('trigger_error')
                self.stop_event.wait(1.0)
            self._wait_next(began, clock)

    @staticmethod
    def _preview(image):
        # Sparse green samples, copied so an idle camera never pins a full HD frame.
        h, w = image.shape[:2]
        return image[::max(1, h // 72), ::max(1, w // 128), 1].astype(np.int16)

    def _motion_hint(self, image):
        previous = self._idle_view
        if previous is None or image is None:
            return True
        current = self._preview(image)
        return (current.shape != previous.shape or
                np.count_nonzero(np.abs(current - previous) >= 20) >= 12)

    def _door_burst(self, now):
        """Sample the next distinct image promptly during a single live approach.

        A scheduling hint only. No retained image, additional queue priority or
        credit for the most recent sample. Stop after the short opening burst.
        """
        if (not self.pad_required or self.shadow or self.missing_frame or not self._single_frame
                or len(self.people) != 1 or not self._on_gpu()):
            return False
        person = self.people[0]
        # Early, distant detections can use up the local-only three checks
        # before the first live sample. Bound this burst by elapsed time.
        if now - person.opened > CONFIRM_WINDOW:
            state = self._event_state(person)
            if not (self.fast_recognition and state.get('liveness_subject')
                    and state.get('stream_samples') and not state.get('access_submitted')
                    and (state.get('stream_liveness') or {}).get('state') == 'pending'):
                return False
        return bool(person.event and person.streak and not self._settled(person)
                    and 0 <= now - person.opened <= (3.0 if self.fast_recognition else CONFIRM_WINDOW)
                    and self.last_frame_at is not None and 0 <= now - self.last_frame_at <= STALE_SECONDS)

    def _wait_next(self, began, clock):
        # Motion can only request an earlier normal inference. No sampled
        # pixels are used for identity, presence, absence or liveness.
        self._motion_wake = False
        rate = self.rate()
        ceiling = self._ceiling()
        deadline = began + 1.0 / rate
        if (self.fast_recognition and self.pad_required and not self.shadow and self.people
                and self.last_frame is None and hasattr(type(self.reader), 'wait_for_change')):
            # After an invalidated decoder clock wake on the first new decode.
            # The observer still starts over and validates the new generation.
            # 7.10.2: once for each decode. A picture that cannot be used (stale, damaged)
            # would otherwise end every wait at once and keep a CPU core busy.
            self._woken_by = self.reader.wait_for_change(self._woken_by, max(0.0, deadline - clock()))
            return
        if self._full_due is not None:
            deadline = min(deadline, self._full_due)
            self._full_due = None
        if (self.entry_sample_wake and self.fast_recognition and self.last_frame is not None
                and self._entry_waited != self.last_frame and not self.stop_event.is_set()
                and hasattr(type(self.reader), 'wait_for_change')
                and self._door_burst(clock()) and self._pad_followup()):
            # A 10 Hz decode can arrive before the normal 125 ms check. Only
            # wake early on a pending, subject-bound proof turn. A damaged
            # decode may wake us once per accepted frame, never in a loop.
            # The scheduler still selects and validates the latest image.
            self._entry_waited = self.last_frame
            key = self.reader.wait_for_change(self.last_frame, max(0.0, deadline - clock()))
            if key is not None and key != self.last_frame:
                return
        # An isolated failed follow-up gets one quick replacement as well.
        # Probe metadata without copying or decoding; normal admission still
        # checks generation, freshness, sequence, PTS and the pixel digest.
        if (self.last_frame is not None and hasattr(type(self.reader), 'frame_key')
                and (self._priority_candidates() or self._retry_due())):
            for _ in range(12):
                left = deadline - clock()
                if left <= 0:
                    return
                key = self.reader.frame_key()
                if key is not None and key[0] == self.last_frame[0] and key != self.last_frame:
                    return
                if self.stop_event.wait(min(.015, left)):
                    return
            return
        if (self.empty_since is not None and self._idle_view is not None
                and rate < ceiling and not self.people and self.reader is not None):
            probe_at = began + max(0.25, 1.0 / ceiling)
            preview = getattr(type(self.reader), 'motion_image', None) if self._on_gpu() else None
            probes = 4 if preview else 1
            if preview and self.pad_required and not self.shadow and began >= self._early_probe_after:
                # A hallway light can briefly wash out the full picture. Detect
                # its recovery on a tiny preview instead of waiting an idle tick.
                # Never discard a frame or adjust pixels used for recognition.
                probe_at = began + 0.125
                probes = 7
            # At 2 Hz a person can enter just after the 500 ms probe. Check
            # the latest decoded image until the ordinary idle tick, never
            # borrowing GPU time or postponing that tick for another preview.
            for _ in range(probes):
                if probe_at >= deadline:
                    break
                if self.stop_event.wait(max(0.0, probe_at - clock())) or clock() >= deadline:
                    return
                try:
                    if preview:
                        if (self.pad_required and hasattr(type(self.reader), 'frame_key')
                                and self.reader.frame_key() in (None, self.last_frame)):
                            probe_at = max(clock(), probe_at) + 0.125
                            continue
                        image = preview(self.reader)
                    else:
                        record = self.reader.frame_record()
                        image = record.get('image') if record else None
                    if self.pad_required and preview and image is None:
                        probe_at = max(clock(), probe_at) + 0.125
                        continue
                    if self._motion_hint(image):
                        if self.pad_required and preview:
                            # Continuous background motion must not run the
                            # empty entrance at the confirmation rate.
                            self._early_probe_after = clock() + 1.0
                        self._motion_wake = bool(preview and image is not None)
                        return
                except Exception:
                    log.debug('Motion preview unavailable for %s', self.camera, exc_info=True)
                    return
                probe_at = max(clock(), probe_at) + 0.125
        self.stop_event.wait(max(0.0, deadline - clock()))
        if self.local_only or self.last_frame is None or not hasattr(type(self.reader), 'frame_key'):
            return
        if (self.pad_required and not self.stop_event.is_set() and self._door_burst(clock())
                and hasattr(type(self.reader), 'wait_for_change')
                and self.reader.frame_key() == self.last_frame):
            # Avoid polling an unchanged frame. Admission and subject checks
            # run as usual after wakeup, even if the reader reconnected.
            self.reader.wait_for_change(self.last_frame, 1.0 / rate)
            return
        # 7.6.7: a camera can send fewer pictures than there are checks. While somebody is being
        # recognized its next picture is used when it arrives, not one whole check later.
        deadline = clock() + 1.0 / rate
        while (clock() < deadline and self._confirming() and self.reader.frame_key() in (None, self.last_frame)
               and not self.stop_event.wait(.015)):
            pass

    def _ceiling(self):
        return self.fps if getattr(self.reader, "gpu_decoding", False) else min(self.fps, CPU_FPS)

    def rate(self):
        """The trigger rate, faster while somebody is being recognized and slower in an empty door area."""
        fps = self._ceiling()
        if self._confirming():
            if self.pad_required and self._door_burst(self.source.clock()):
                return max(fps, DOOR_BURST_FPS)
            return max(fps, CONFIRM_FPS)
        empty_since, arrived = self.empty_since, self.last_frame_at
        if empty_since is not None and arrived is not None and arrived - empty_since >= HOLD_SECONDS:
            fps = min(fps, IDLE_FPS)
        return fps

    def report(self):
        return {'camera': self.camera, 'mode': 'shadow' if self.shadow else 'native', 'state': self.state,
                'fps': self.rate(), 'wakes': self.wakes, 'last_wake': self.last_wake,
                'focus_px': self._focus_px() if self._gpu_trial() else None,
                'focus_checks': self.focus_checks,
                'focus_samples': len(self._vote_sizes),
                'detect_ms': self.detect_ms, 'event_open': self.active is not None and not self.shadow,
                'people': sum(person.event is not None for person in self.people), 'skipped': self.skipped}


class NativeSource:
    """Keeps one Watcher per native or shadow camera, in line with the camera profiles."""
    name = event_sources.NATIVE

    def __init__(self, observations, processor, *, pool=None, clock=time.monotonic, wall=time.time):
        self.observations, self.processor = observations, processor
        self.pool = pool if pool is not None else live_frames.LiveFramePool(
            max_readers=4, capture_factory=native_capture, max_observations=MAX_CAMERAS)
        self.clock, self.wall = clock, wall
        self.started_wall = wall()      # 7.6.11: pictures after this belong to this run
        self.lock = threading.RLock()
        self.sync_lock = threading.Lock()
        self.claims = {}         # camera -> person -> [event, seconds away, since]: who has asked for the door
        self.visits = {}         # the same for Camera Path: who is on a visit, with or without a door
        self.freed = {}          # (camera, person) -> why the last claim ended, and since when it was held
        self.on_release = None   # 7.6.12: (camera, person) -> None; the request journal's departures
        self.restarted = {}      # 7.6.13: camera -> _Restarted, while somebody from before may be there
        self.lost = None         # after a lost journal: the cameras whose first look is over
        self.on_recovered = None # (camera) -> None: that look is over
        self.local_visits = {}   # reporting only, never access claims or identity evidence
        self.claim_lock = threading.Lock()
        self.watchers = {}
        self.waiting = {}
        self.running = threading.Event()
        self.stopped = threading.Event()

    def wanted(self):
        """camera -> (url, profile) for cameras that FaceID's detector watches."""
        profiles = getattr(self.processor, 'camera_profiles', None)
        if profiles is None:
            return {}
        frigate = getattr(self.processor, 'frigate', None)
        if frigate is not None:
            try:
                profiles.confirm_door_streams(frigate)      # 7.6.18: also for cameras Frigate wakes
            except Exception:
                log.warning('The Frigate stream of a door camera could not be confirmed yet')
        result = {}
        for camera in sorted(profiles.all()):
            profile, direct, _ = profiles.observation_config(camera)
            native = event_sources.camera_source(profile) == event_sources.NATIVE
            if not (native or profile.get('native_shadow')):
                continue
            if not profile.get('enabled') or not profile.get('trust_local_video_network'):
                continue
            source = profile.get('observation_source', 'snapshots')
            if source == 'direct_rtsp':
                url = direct
            elif source == 'frigate_restream' and getattr(self.processor, 'frigate', None) is not None:
                try:
                    url = self.processor.frigate._live_url(camera)
                except Exception:
                    url = None
            else:
                url = None
            if url:
                result[camera] = (url, profile)
        return result

    def sync(self):
        # Serialize concurrent setup and periodic refreshes, keeping URL lookups
        # outside the lock used to serve live recognition frames.
        with self.sync_lock:
            if not self.stopped.is_set():
                self._sync_watchers(self.wanted())

    def _sync_watchers(self, wanted):
        with self.lock:
            # For configurations restored from older versions, preserve active readers.
            ordered = sorted(wanted, key=lambda camera: camera not in self.watchers)
            self.waiting = {camera: {"camera": camera, "state": "capacity",
                                     "mode": "shadow" if wanted[camera][1].get("native_shadow") else "native"}
                            for camera in ordered[MAX_CAMERAS:]}
            wanted = {camera: wanted[camera] for camera in ordered[:MAX_CAMERAS]}
        for camera, watcher in list(self.watchers.items()):
            url, profile = wanted.get(camera, (None, None))
            if (url != watcher.url or profile is None
                    or (event_sources.camera_source(profile) != event_sources.NATIVE) != watcher.shadow
                    or (profile.get("liveness_mode") == "local_only") != watcher.local_only
                    or float(profile.get('trigger_fps') or TRIGGER_FPS) != watcher.fps
                    or float(profile.get('rewake_seconds') or 0) != watcher.rewake_seconds
                    or (profile.get('roi') or [0.0, 0.0, 1.0, 1.0]) != watcher.roi
                    or int(profile.get('min_face_px') or 0) != watcher.min_face_px):
                self._stop(camera)
            elif live_frames.ended(watcher.thread) or live_frames.ended(getattr(watcher.reader, 'thread', None)):
                # 7.10.1: its loop or its video reader died; a new pair starts below.
                log.error('Native trigger on %s stopped working; starting it again', camera)
                self._stop(camera)
        for camera, (url, profile) in wanted.items():
            watcher = self.watchers.get(camera)
            if watcher is None:
                factory = self.processor.engine.watcher_factory if ENTRY8 else Watcher
                watcher = factory(self, camera, url, profile)
                with self.lock:
                    self.watchers[camera] = watcher
            else:
                # Scheduling only. Changing between advisory and required
                # must not restart the reader or interrupt a held visit.
                watcher.pad_required = profile.get('liveness_mode') == 'required'
                watcher.fast_recognition = bool(profile.get('fast_recognition'))
            if self.running.is_set() and watcher.thread is None:
                watcher.thread = threading.Thread(target=watcher.run, daemon=True,
                                                  name=f'faceid-native-{_slug(camera)}')
                watcher.thread.start()

    def _stop(self, camera):
        watcher = self.watchers[camera]
        # Never hold the source lock across an observer callback. A sighting
        # may already hold the observer lock and call back into reader().
        with watcher.dispatch_lock:
            watcher.stop_event.set()
            with self.lock:
                del self.watchers[camera]
            with self.claim_lock:
                self.local_visits.pop(camera, None)
            try:
                watcher.end('camera_changed')
                if isinstance(watcher.reader, live_frames.LiveFrameReader):
                    watcher.reader.motion_enabled = False
            finally:
                self.pool.release_observation(camera)

    def start(self):
        with self.sync_lock:
            if self.running.is_set():
                return
            self.stopped = threading.Event()
            self.running.set()
            threading.Thread(target=self._supervise, args=(self.stopped,), daemon=True,
                             name='faceid-native-sync').start()

    def _supervise(self, stopped):
        while not stopped.is_set():
            try:
                self.expire_shadows()
                self.sync()
            except Exception:
                log.exception('Native trigger: camera sync failed')
            stopped.wait(SYNC_SECONDS)

    def expire_shadows(self):
        """6.12.1: shadow ends by itself after 1 or 24 hours. It counts as off at once (sync then
        stops its watcher); the stored keys go when no session runs on that camera."""
        profiles = getattr(self.processor, 'camera_profiles', None)
        expire = getattr(profiles, 'expire_shadows', None)
        if expire is None:
            return []
        lock = getattr(self.observations, 'lock', None)
        with lock if lock is not None else threading.Lock():
            busy = {session.get('camera') for session in getattr(self.observations, 'sessions', {}).values()}
        ended = expire(busy=busy)
        for camera in ended:
            log.info('Shadow measurement on %s ended (its time is over); Frigate keeps waking FaceID', camera)
        return ended

    def stop(self):
        with self.sync_lock:
            self.stopped.set()
            self.running.clear()
            for camera in list(self.watchers):
                self._stop(camera)
            with self.lock:
                self.waiting.clear()

    def reader(self, camera, url):
        """The open reader for a native camera, if it is the stream the observer asks for."""
        with self.lock:
            watcher = self.watchers.get(camera)
            if watcher is None or watcher.shadow or watcher.url != url:
                return None
            return watcher.reader

    def online(self, camera):
        with self.lock:
            watcher = self.watchers.get(camera)
            return watcher is not None and watcher.state not in ('connecting', 'unavailable', 'capacity', 'error')

    def report(self):
        with self.lock:
            return {**self.waiting, **{camera: watcher.report() for camera, watcher in self.watchers.items()}}

    def claim(self, camera, slug, event_id):
        """7.3.1: True when this event may ask Access1 for this person at this camera: no other
        event did since the person left (see `present` and `release`)."""
        with self.claim_lock:
            state = self.restarted.get(camera)
            if (state is not None and event_id in state.events and state.covers(slug)
                    and slug not in (self.claims.get(camera) or {})):
                # 7.6.13: there since before the start, and only recognized now.
                state.spent.add(slug)
                now = self.clock()
                self.claims.setdefault(camera, {})[slug] = [RESTORED_CLAIM, 0.0, now, now]
        return self._hold(self.claims, camera, slug, event_id) == event_id

    def restore_claims(self, claims, lost=None):
        """(camera, person) pairs that asked for a door before a restart and were not seen leaving
        (7.6.12; 7.6.11: the last minute only). Each holds its claim until valid video shows the
        person out of view for AWAY_SECONDS, like any claim.

        7.6.13: `lost` after a lost request journal: nobody knows who had asked, so whoever a
        camera sees in its first AWAY_SECONDS counts as having asked. `lost` lists the cameras
        whose first look is over."""
        with self.claim_lock:
            for camera, slug in claims:
                if isinstance(camera, str) and isinstance(slug, str):
                    now = self.clock()
                    self.claims.setdefault(camera, {}).setdefault(slug, [RESTORED_CLAIM, 0.0, now, now])
                    self.restarted.setdefault(camera, _Restarted(set())).slugs.add(slug)
            self.lost = None if lost is None else set(lost)

    def after_restart(self, camera, people, seconds):
        """7.6.13: one valid check of a camera where people from before the start may stand."""
        done = False
        with self.claim_lock:
            state = self.restarted.get(camera)
            if self.lost is not None and camera not in self.lost:
                if state is None or state.slugs is not None:
                    state = self.restarted[camera] = _Restarted(None)
            if state is None:
                return
            if not state.watch(people, seconds):
                self.restarted.pop(camera)
            if self.lost is not None and state.slugs is None and state.seconds >= AWAY_SECONDS and camera not in self.lost:
                self.lost.add(camera)
                done = True
        if done:
            self._recovered(camera)

    def _recovered(self, camera):
        if self.on_recovered is not None:
            try:
                self.on_recovered(camera)
            except Exception:
                log.warning('The first look of camera %s could not be recorded', camera, exc_info=True)

    def visit(self, camera, slug, event_id):
        """7.6.10: the event that began this person's visit here. A visit ends after AWAY_SECONDS of
        valid video without them. Unlike a door claim it survives a face that turns away in an
        otherwise empty door area."""
        return self._hold(self.visits, camera, slug, event_id)

    def _hold(self, held, camera, slug, event_id):
        with self.claim_lock:
            entry = held.setdefault(camera, {}).setdefault(slug, [event_id, 0.0, self.clock(), 0.0])
            entry[1], entry[3] = 0.0, self.clock()      # recognized right now
            return entry[0]

    def left(self, event_id, seen_us):
        """7.6.15: a recognized person is gone. For Camera Path only; queued, and dropped under load."""
        processor = self.processor
        audit = getattr(processor, 'audit', None)
        if audit is not None and access1_sightings.paired(getattr(processor, 'access1', None)):
            processor._audit_later(audit.sighting_left, event_id, seen_us)

    def _free(self, camera, slug, reason, *, left=True):
        self.freed[camera, slug] = reason, self.claims[camera].pop(slug)[2]
        # 7.6.12: the journal forgets the claim (never blocks). 7.6.13: only when the person left;
        # a request that was not sent takes back its own entry there, never an older one.
        on_release = self.on_release if left else None
        if on_release is not None:
            try:
                on_release(camera, slug)
            except Exception:
                log.warning('Door claim release could not be recorded', exc_info=True)

    def renewal(self, camera, slug):
        """7.6.10: why this person could ask again, and the seconds since they asked before."""
        with self.claim_lock:
            reason, since = self.freed.pop((camera, slug), (None, None))
        return (reason, self.clock() - since) if reason else None

    def present(self, camera, people, seconds):
        """7.6.8: one valid check, `seconds` after the last one. A person who was away for
        AWAY_SECONDS may ask again, whoever else is still there. Until 7.6.7 a face that is always
        in view, a poster or a guard, kept every claim forever.

        `people`: (slug, None) for each recognized person in view, (slug, since when) for a face
        that only looks like that person. Such a face counts when it came after the claim, like
        somebody who turned away and back; their portrait on the wall was there before."""
        with self.claim_lock:
            for held in (self.claims, self.visits):
                entries = held.get(camera) or {}
                for slug, entry in list(entries.items()):
                    if held is self.visits and self.clock() - entry[3] > VISIT_MAX_GAP:
                        entries.pop(slug)       # no usable video for minutes: nobody knows
                        continue
                    # 7.6.13: after a restart every face is newer than the claim, also a portrait that
                    # hung there all along. Only a recognized face keeps a restored claim;
                    # somebody who looks down meanwhile is remembered by `_Restarted`.
                    restored = held is self.claims and entry[0] == RESTORED_CLAIM
                    if any(who == slug and (since is None or (since >= entry[2] and not restored)) for who, since in people):
                        entry[1], entry[3] = 0.0, self.clock()
                        continue
                    entry[1] += seconds
                    if entry[1] < AWAY_SECONDS:
                        continue
                    if held is self.claims:
                        self._free(camera, slug, 'person_away')
                    else:
                        entries.pop(slug)

    def missing(self, camera):
        """7.6.20: who asked for the door here and is not recognized now -> since when they count."""
        with self.claim_lock:
            return {slug: entry[2] for slug, entry in (self.claims.get(camera) or {}).items()
                    if entry[1] > 0 and entry[0] != RESTORED_CLAIM}

    def still_here(self, camera, slug):
        with self.claim_lock:
            for held in (self.claims, self.visits):
                entry = (held.get(camera) or {}).get(slug)
                if entry is not None:
                    entry[1], entry[3] = 0.0, self.clock()

    def local_visit(self, camera, slug, event_id, observed):
        """Group independent confirmations of one person through short track splits."""
        with self.claim_lock:
            visits = self.local_visits.setdefault(camera, {})
            for key, (_, last) in list(visits.items()):
                if not 0 <= observed - last <= LOCAL_VISIT_GAP:
                    visits.pop(key)
            root = visits.get(slug, (event_id, None))[0]
            visits[slug] = (root, observed)
            return root

    def unclaim(self, camera, slug, event_id):
        """Free this event's claim when its request was never queued (connector off or
        queue full), so a later event may still ask for this person."""
        with self.claim_lock:
            claims = self.claims.get(camera) or {}
            if slug in claims and claims[slug][0] == event_id:
                self._free(camera, slug, 'request_not_sent', left=False)

    def retry(self, camera, slug, event_id):
        """7.6.6: the event's request was never sent. Free its door claim and, if the person
        is still there, open a new event on the next check."""
        self.unclaim(camera, slug, event_id)
        with self.lock:
            watcher = self.watchers.get(camera)
        if watcher is None:
            return
        with watcher.dispatch_lock:
            for person in watcher.people:
                if person.event == event_id:
                    person.event = None

    def replaced(self, camera, event_id):
        """7.6.8: this event's person left and somebody else stands in the same place. End the
        event; the next check opens one for the face that is there now."""
        with self.lock:
            watcher = self.watchers.get(camera)
        if watcher is None:
            return
        with watcher.dispatch_lock:
            for person in watcher.people:
                if person.event == event_id:
                    watcher._end(person, 'face_track_changed')

    def release(self, camera):
        with self.claim_lock:
            for slug in list(self.claims.get(camera) or ()):
                self._free(camera, slug, 'door_area_empty')
            self.claims.pop(camera, None)
            self.local_visits.pop(camera, None)
            # 7.6.13: an empty door area: nobody from before the start is there either.
            self.restarted.pop(camera, None)
            done = self.lost is not None and camera not in self.lost
            if done:
                self.lost.add(camera)
        if done:
            self._recovered(camera)

    def recognized(self, event_id):
        """True when the stream pipeline settled this native event (recognized or ignored)."""
        st = (getattr(self.processor, 'events', None) or {}).get(event_id)
        return bool(isinstance(st, dict) and st.get('done') and st.get('final_decision') is not None)

    def identity(self, event_id):
        """Whom this event recognized, or else whom its latest picture matched."""
        st = (getattr(self.processor, 'events', None) or {}).get(event_id) or {}
        if self.recognized(event_id):
            return st['final_decision'].slug
        votes = getattr(st.get('decision'), 'observations', None)
        return votes[-1]['slug'] if votes and votes[-1]['status'] in ('recognized_candidate', 'ambiguous') else None

    def picture_rank(self, event_id, slug):
        """7.6.9: how clear the picture is that the recognition chose for this event."""
        st = (getattr(self.processor, 'events', None) or {}).get(event_id) or {}
        chosen = (st.get('best_recognized') or {}).get(slug)
        return picture_rank(chosen['crop'], chosen['frontal']) if chosen else None

    def emit(self, watcher, kind, *, box=None, start_time=None, event_id=None, reason=None, image=None,
             restart_evidence=False, seen_once=False):
        sight = event_sources.sighting(
            source=event_sources.NATIVE, event_id=event_id or watcher.active, camera=watcher.camera,
            kind=kind, start_time=start_time, ended=kind == 'end', box=box, image=image)
        if reason:
            sight['reason'] = reason
        if not watcher.shadow:
            if kind == 'end' and seen_once and not watcher.local_only:
                (self.processor.events.get(event_id) or {})['seen_once'] = True    # leaves no history row
            elif kind == 'new':
                sight['local_arrival'] = watcher.last_frame_at
                # 7.6.11: the ID holds this run's picture time, so no earlier run can have used it.
                # The history may then be skipped when it cannot answer (stream_observation).
                sight['fresh'] = type(start_time) in (int, float) and start_time >= self.started_wall
                if getattr(watcher, '_approach', None) is not None:
                    sight['first_detection'] = watcher._approach[0]
            elif kind == 'update':
                sight['arrival'] = watcher.last_frame_at    # should this check have to renew an expired lease
                if restart_evidence:
                    sight['restart_evidence'] = True
                # A confirmed track may stay visible for much longer than the
                # split window. Only refresh its own still-current visit.
                state = self.processor.events.get(event_id) or {}
                if not state or state.get('stream_rearm_after'):
                    sight['local_arrival'] = watcher.last_frame_at
                    sight['start_time'] = (box or {}).get('frame_time')
                visit = state.get('visit_event_id')
                if visit and state.get('final_decision') and watcher.last_frame_at is not None:
                    slug = state['final_decision'].slug
                    with self.claim_lock:
                        visits = self.local_visits.get(watcher.camera, {})
                        if visits.get(slug, (None,))[0] == visit:
                            visits[slug] = (visit, watcher.last_frame_at)
        self.observations.sighting(sight)
