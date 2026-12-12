"""6.10.0 (ported from standalone S4): FaceID's own wake-up (the "native" event source).

For each camera set to `event_source: native` (or `native_shadow`), one reader stays open on
the camera's recognition stream (its main stream, or Frigate's restream). The face detector
looks at it a few times per second. Exactly one face inside the door area (the camera's
`roi`) on two distinct frames in a row opens a Sighting; the stream observer then runs the
normal pipeline on the **same reader**: quality, liveness, decision, walk test, history.

- The sighting box is the face box, widened, in the reader's own pixels (`space: stream`).
- A second face ends the sighting at once; when one face remains, a new one starts, so
  pending evidence from the first person never counts for the second.
- 2 s of valid frames without a face end it. No fresh frame for 1 s ends it at once and the
  camera shows as unavailable.
- Shadow cameras (Frigate keeps waking FaceID) only log when the native trigger would have
  woken FaceID; the observer skips their sightings as `other_event_source`.

Recognition, liveness, thresholds, decision and the Access1 request are not touched here.
"""
import logging
import re
import threading
import time
from contextlib import nullcontext

from . import event_sources, live_frames
from .camera_profiles import MAX_NATIVE_CAMERAS, TRIGGER_FPS
from .resources import camera_tag as resource_camera_tag
from .vaapi_source import VaapiCapture

log = logging.getLogger(__name__)

WAKE_FRAMES = 2        # distinct frames in a row with one face in the door area
HOLD_SECONDS = 2.0     # valid frames without a face before the sighting ends
STALE_SECONDS = 1.0    # no fresh frame for this long: stream unavailable
UPDATE_SECONDS = 0.5   # box refresh while the face stays
BOX_WIDEN = 0.5        # face box grows by half its size on each side
CPU_FPS = 2.0          # checks per second at most without a GPU (S4.2)
EVENT_FPS = 1.0        # while an event is open the pipeline does the face work; the trigger
                       # only watches for a second face or the face leaving (S4.2)
MAX_CAMERAS = MAX_NATIVE_CAMERAS
SYNC_SECONDS = 5.0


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
    return re.sub(r'[^A-Za-z0-9_.-]', '_', camera)[:80]


class Watcher:
    """One camera's trigger: decides from detected faces; the loop feeds it frames."""

    def __init__(self, source, camera, url, profile):
        self.source, self.camera, self.url = source, camera, url
        self.shadow = event_sources.camera_source(profile) != event_sources.NATIVE
        self.fps = float(profile.get('trigger_fps') or TRIGGER_FPS)
        self.rewake_seconds = float(profile.get('rewake_seconds') or 0)
        self.roi = profile.get('roi') or [0.0, 0.0, 1.0, 1.0]
        self.min_face_px = int(profile.get('min_face_px') or 0)
        self.reader = None
        self.stop_event = threading.Event()
        self.thread = None
        self.active = None          # current sighting id
        self.streak = 0
        self.last_face = 0.0
        self.last_update = 0.0
        self.last_frame = None      # (generation, sequence)
        self.last_backend_generation = None
        self.last_frame_at = None
        self.started_at = None
        self.state = 'connecting'
        self.wakes = 0
        self.last_wake = None
        self.quiet_until = 0.0      # 6.10.2: no new wake before this (after a recognized event)
        self.detect_ms = None
        self.dispatch_lock = threading.RLock()

    # ---- decisions (no I/O except the source callbacks) ----

    def _door_faces(self, faces, shape):
        height, width = shape[:2]
        left, top, right, bottom = self.roi
        inside = []
        for face in faces:
            x1, y1, x2, y2 = (float(v) for v in face.bbox)
            cx, cy = (x1 + x2) / 2 / width, (y1 + y2) / 2 / height
            if x2 - x1 >= self.min_face_px and left <= cx <= right and top <= cy <= bottom:
                inside.append(face)
        return inside

    def _box(self, face, shape, frame_time):
        height, width = shape[:2]
        x1, y1, x2, y2 = (float(v) for v in face.bbox)
        dx, dy = (x2 - x1) * BOX_WIDEN, (y2 - y1) * BOX_WIDEN
        return {'box': [max(0.0, x1 - dx), max(0.0, y1 - dy), min(float(width), x2 + dx), min(float(height), y2 + dy)],
                'frame_time': frame_time, 'space': 'stream'}

    def frame(self, faces, shape, now, frame_time, image=None, arrived=None):
        """One distinct frame's detections (`image`: the frame, for the wake-up picture)."""
        self.last_frame_at = now if arrived is None else arrived
        door = self._door_faces(faces, shape)
        if len(faces) > 1:
            self.state, self.streak = 'two_faces', 0
            self.end('second_face', now)
        elif len(door) == 1:
            self.state = 'face'
            self.streak += 1
            self.last_face = now
            box = self._box(door[0], shape, frame_time)
            if self.active is None and self.streak >= WAKE_FRAMES and now >= self.quiet_until:
                self.start(box, frame_time, now, image)
            elif self.active is not None and now - self.last_update >= UPDATE_SECONDS:
                self.last_update = now
                self.source.emit(self, 'update', box=box)
        else:
            self.state, self.streak = 'no_face', 0
            if self.active is not None and now - self.last_face >= HOLD_SECONDS:
                self.end('face_left', now)

    def no_frame(self, now):
        """No new frame this turn: after STALE_SECONDS the stream counts as unavailable."""
        reference = self.last_frame_at if self.last_frame_at is not None else self.started_at
        if reference is None:
            self.started_at = reference = now
        if now - reference >= STALE_SECONDS:
            self.state, self.streak = 'unavailable', 0
            self.end('stream_unavailable', now)

    def start(self, box, frame_time, now, image=None):
        self.wakes += 1
        self.last_wake = frame_time
        self.last_update = now
        if self.shadow:
            log.info('Native trigger (shadow) on %s: face in the door area', self.camera)
            self.active = 'shadow'
            self.source.emit(self, 'new', box=box, start_time=frame_time,
                             event_id=f'native-{_slug(self.camera)}-{int(frame_time * 1000)}')
            return
        self.active = f'native-{_slug(self.camera)}-{int(frame_time * 1000)}'
        log.info('Native trigger on %s: face in the door area (event %s)', self.camera, self.active)
        self.source.emit(self, 'new', box=box, start_time=frame_time, image=_picture(image, box))

    def end(self, reason, now=None):
        if self.active is None:
            return
        if not self.shadow:
            if self.rewake_seconds and self.source.recognized(self.active):
                self.quiet_until = (self.source.clock() if now is None else now) + self.rewake_seconds
            self.source.emit(self, 'end', reason=reason)
        self.active = None

    # ---- loop ----

    def _detect(self, engine):
        backend_generation = None

        def admit(record):
            nonlocal backend_generation
            backend_generation = getattr(engine, 'backend_generation', 0)
            return (not self.stop_event.is_set()
                    and (record['generation'], record['sequence']) != self.last_frame)

        queued = time.perf_counter()
        live_work = getattr(engine, 'live_work', None)
        wakeup_work = getattr(engine, "wakeup_work", None)
        scheduled = wakeup_work(shadow=self.shadow) if wakeup_work else live_work() if live_work else nullcontext()
        with resource_camera_tag(self.camera), scheduled:
            detect_record = getattr(engine, 'detect_frame_record', None)
            if detect_record is not None:
                record, faces = detect_record(self.reader, admit=admit)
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
        return record, faces, backend_generation

    def _dispatch_detection(self, record, faces, backend_generation, engine, now):
        generation = getattr(self.reader, 'generation', record['generation'] if record else None)
        current_backend = getattr(engine, 'backend_generation', 0)
        if self.last_frame is not None and self.last_frame[0] != generation:
            reason = 'stream_generation_changed'
        elif self.last_backend_generation is not None and self.last_backend_generation != current_backend:
            reason = 'backend_changed'
        else:
            reason = None
        if reason is not None:
            self.end(reason, now)
            self.state, self.streak, self.last_frame = 'connecting', 0, None
            self.last_frame_at, self.started_at = None, now
            self.last_backend_generation = None

        current_record = getattr(self.reader, 'record_is_current', None)
        if (record is None or record['generation'] != generation or backend_generation != current_backend
                or not 0 <= now - record['arrived'] <= STALE_SECONDS
                or (current_record is not None and not current_record(record))):
            self.no_frame(now)
            return
        self.last_frame = (record['generation'], record['sequence'])
        self.last_backend_generation = current_backend
        self.frame(faces, record['image'].shape, now, self.source.wall() - (now - record['arrived']),
                   record['image'], record['arrived'])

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
                record = self.reader.frame_record()
                key = (record['generation'], record['sequence']) if record else None
                # Only a readiness check; the scheduler selects the frame after waiting.
                record, faces, backend_generation = None, (), None
                if key is not None and key != self.last_frame:
                    try:
                        record, faces, backend_generation = self._detect(engine)
                    except TimeoutError:
                        if not self.shadow:
                            raise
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
            self.stop_event.wait(max(0.0, 1.0 / self.rate() - (clock() - began)))

    def rate(self):
        """Checks per second now: the camera's setting, capped without a GPU and during an event."""
        fps = self.fps if getattr(self.reader, "gpu_decoding", False) else min(self.fps, CPU_FPS)
        if self.active is not None and not self.shadow:
            fps = min(fps, EVENT_FPS)
        return fps

    def report(self):
        return {'camera': self.camera, 'mode': 'shadow' if self.shadow else 'native', 'state': self.state,
                'fps': self.rate(), 'wakes': self.wakes, 'last_wake': self.last_wake,
                'detect_ms': self.detect_ms, 'event_open': self.active is not None and not self.shadow}


class NativeSource:
    """Keeps one Watcher per native or shadow camera, in line with the camera profiles."""
    name = event_sources.NATIVE

    def __init__(self, observations, processor, *, pool=None, clock=time.monotonic, wall=time.time):
        self.observations, self.processor = observations, processor
        self.pool = pool if pool is not None else live_frames.LiveFramePool(max_readers=4, capture_factory=native_capture)
        self.clock, self.wall = clock, wall
        self.lock = threading.RLock()
        self.sync_lock = threading.Lock()
        self.watchers = {}
        self.waiting = {}
        self.running = threading.Event()
        self.stopped = threading.Event()

    def wanted(self):
        """camera -> (url, profile) for cameras that FaceID's detector watches."""
        profiles = getattr(self.processor, 'camera_profiles', None)
        if profiles is None:
            return {}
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
                    or float(profile.get('trigger_fps') or TRIGGER_FPS) != watcher.fps
                    or float(profile.get('rewake_seconds') or 0) != watcher.rewake_seconds
                    or (profile.get('roi') or [0.0, 0.0, 1.0, 1.0]) != watcher.roi
                    or int(profile.get('min_face_px') or 0) != watcher.min_face_px):
                self._stop(camera)
        for camera, (url, profile) in wanted.items():
            watcher = self.watchers.get(camera)
            if watcher is None:
                watcher = Watcher(self, camera, url, profile)
                with self.lock:
                    self.watchers[camera] = watcher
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
            try:
                watcher.end('camera_changed')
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
                self.sync()
            except Exception:
                log.exception('Native trigger: camera sync failed')
            stopped.wait(SYNC_SECONDS)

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

    def recognized(self, event_id):
        """True when the stream pipeline settled this native event (recognized or ignored)."""
        st = (getattr(self.processor, 'events', None) or {}).get(event_id)
        return bool(isinstance(st, dict) and st.get('done') and st.get('final_decision') is not None)

    def emit(self, watcher, kind, *, box=None, start_time=None, event_id=None, reason=None, image=None):
        sight = event_sources.sighting(
            source=event_sources.NATIVE, event_id=event_id or watcher.active, camera=watcher.camera,
            kind=kind, start_time=start_time, ended=kind == 'end', box=box, image=image)
        if reason:
            sight['reason'] = reason
        self.observations.sighting(sight)
