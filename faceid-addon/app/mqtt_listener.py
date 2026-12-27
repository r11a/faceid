"""Frigate-Events per MQTT verarbeiten und Ergebnisse für HA publizieren.

Pipeline: frigate/events (person) -> Snapshot-Crop -> ArcFace -> Galerie-Match
  - Match + runner-up margin + repeated agreement -> Person publizieren
  - Match < unknown_threshold                     -> unbekannt
  - dazwischen / zu wenig Bestätigungen           -> unsicher, Review-Queue
"""
import json
import hashlib
import logging
import math
import queue
import sqlite3
import threading
import time
from contextlib import nullcontext
from collections import Counter, OrderedDict, deque
from statistics import median

import paho.mqtt.client as mqtt
import requests
import cv2
import numpy as np

from . import ENTRY8, ENTRY8_DOOR, access1_sightings
from .engine import FaceEngine, crop_face
from .hires import upgrade_face
from .decision import DecisionAccumulator, DecisionPolicy
from .quality import measure_face_quality, picture_rank
from .face_tracks import FaceTracker
from .subject_association import single_anchor, mutual_assignments, overlapping_indices, usable_faces
from .liveness import LivenessDetector, MIN_PAD_FACE_PX, qualified_live_consensus
from .clip_analyzer import ClipAnalyzer
from .presence import RecognitionSessionTracker
from .frigate_api import fetch_anchor, TRANSIENT_ANCHOR, ANCHOR_RETRY_SECONDS
from .mqtt_diagnostics import MQTTDiagnostics, record_mqtt
from .continuous_recognition import ContinuousRecognition
from .stream_observation import StreamObservations, SOURCE as STREAM_SOURCE
from .media_errors import ClipNotReady
from .recognition_capture import RecognitionCapture, emit as capture_emit, preview as capture_preview, active as capture_active
from .camera_profiles import MAX_NATIVE_CAMERAS, profile_capture_fields

from .timing import stage as timing_stage, frame_wait as timing_frame_wait
from .resources import camera_tag as resource_camera_tag
from .history_writer import HistoryWriter

_AUDIT_WRITER_LOCK = threading.Lock()
AUDIT_QUEUE_LIMIT = 200  # 6.9.5 port: bounded pending audit writes
RECORDS_LIMIT = 32       # 7.6.11: recognition saves waiting on the records thread
RECORDS_HARD_LIMIT = 128 # 7.6.12: beyond this a recognition is saved without its picture


def _frame_key(st, source):
    """7.6.12: generation and sequence of the stream frame a sample came from (captures)."""
    key = st.get("frame_key") if source == STREAM_SOURCE else None
    return {"generation": key[0], "sequence": key[1]} if key else {}
REJECTED_PICTURE_SECONDS = 1.0  # 7.6.11: a rejected face's picture is saved at most once a second
# Longest a recognized event's bookkeeping waits for its Access1 POST to start.
ACCESS1_POST_GATE_SECONDS = 0.5
# Longest a recognition on a door camera waits for the last live sample Access1 needs before
# its picture, history and messages are written (they take about a second on the sample thread).
DOOR_PROOF_HOLD_SECONDS = 2.0
CLIP_JOBS = ('clip', 'stream_archive')


log = logging.getLogger("faceid.mqtt")


class EventProcessor:
    def __init__(
        self, cfg: dict, engine, gallery, frigate, audit=None, *,
        scenario_manager=None, reid=None, dispatcher=None, ai_context=None,
        media_store=None, frame_distributor=None, body_recognition=None,
    ):
        self.cfg = cfg
        self.engine = engine
        self.gallery = gallery
        self.frigate = frigate
        self.media_store = media_store
        self.frame_distributor = frame_distributor
        self.body_recognition = body_recognition
        self.camera_profiles = None
        self.audit = audit
        self.scenario_manager = scenario_manager
        self.reid = reid
        self.dispatcher = dispatcher
        self.ai_context = ai_context
        self.queue: "queue.Queue[dict]" = queue.Queue(maxsize=200)
        self.clip_queue: "queue.Queue[dict]" = queue.Queue(maxsize=50)
        self._jobs_lock = threading.RLock()
        self._deferred_jobs = {}
        self._timing_lock = threading.Lock()
        self._timings = {}
        self._native_live_timings = OrderedDict()
        self._native_samples = OrderedDict()
        self._clip_yield_until = 0.0
        self._clip_yields = 0
        self.events: dict[str, dict] = {}  # event_id -> Zustand
        self.mqtt_diagnostics = MQTTDiagnostics()
        self.recognition_capture = RecognitionCapture(self)
        self.recent = deque(maxlen=100)  # Ringpuffer für die UI
        self.client: mqtt.Client | None = None
        f = cfg["faceid"]
        self.timing_diagnostics = f.get("timing_diagnostics", False) is True
        self.match_thr = float(f.get("match_threshold", 0.5))
        self.unknown_thr = float(f.get("unknown_threshold", 0.35))
        self.match_margin = float(f.get("match_margin", 0.08))
        self.ignore_margin = float(f.get("ignore_margin", 0.12))
        self.min_confirmations = max(1, int(f.get("min_confirmations", 2)))
        self.min_face_px = int(f.get("min_face_px", 48))
        self.max_attempts = int(f.get("max_attempts", 6))
        if self.unknown_thr >= self.match_thr:
            raise ValueError("unknown_threshold must be lower than match_threshold")
        if self.min_confirmations > self.max_attempts:
            raise ValueError("min_confirmations cannot exceed max_attempts")
        self.retry_secs = float(f.get("retry_seconds", 2.5))
        self.cameras = set(f.get("cameras") or [])
        self.set_sub_label = bool(f.get("set_sub_label", False))
        self.presence_window = float(f.get("presence_window", 120))
        self.recognition_sessions = RecognitionSessionTracker(
            f.get("recognition_session_seconds", 300)
        )
        self.ignore_thr = float(f.get("ignore_threshold", f.get("match_threshold", 0.5)))
        self.ignore_learning = bool(f.get("ignore_learning", True))
        self.hires_enroll = bool(f.get("hires_enroll", True))
        self.clip_analysis = bool(f.get("clip_analysis", True))
        self.clip_retry_attempts = max(1, int(f.get("clip_retry_attempts", 3)))
        self.clip_retry_seconds = max(1.0, float(f.get("clip_retry_seconds", 10)))
        self.min_face_quality = float(f.get("min_face_quality", 0.35))
        # Ereignisse, die Frigate nicht per MQTT meldet (z. B. per API angelegte
        # Kamera-Meldungen als Zuverlaessigkeits-Bruecke), per Abfrage nachziehen.
        self.poll_interval = float(f.get("poll_interval", 0))
        # Frigate darf sein MQTT-Topic umbenennen (topic_prefix in dessen config.yml).
        self.frigate_topic = str(f.get("frigate_topic_prefix", "frigate")).strip("/") or "frigate"
        self._polled: deque = deque(maxlen=500)   # schon gesehene IDs
        self._announced: set = set()              # Kameras mit angemeldetem Sensor
        self._queued_jobs: set[tuple[str, str]] = set()
        # Der Finalizer raeumt self.events nach der Verarbeitung ab — ohne dieses
        # Gedaechtnis haelt der Poller ein fertig verarbeitetes Ereignis fuer neu.
        self._handled: deque = deque(maxlen=1000)
        self.prefix = str(f.get("mqtt_prefix", "faceid")).strip("/") or "faceid"
        self.present: dict[str, dict[str, float]] = {}  # camera -> {person: zuletzt gesehen}
        self._last_presence: dict[str, list] = {}  # zuletzt publizierter Stand je Kamera
        self._person_presence_state: dict[str, bool] = {}
        self._update_policy()
        self.continuous = ContinuousRecognition(self)
        self.stream_observations = StreamObservations(self)
        self.clip_analyzer = ClipAnalyzer(
            engine, frigate,
            max_frames=int(f.get("clip_max_frames", 24)),
            max_samples=int(f.get("clip_max_samples", 8)),
            media_store=media_store,
            min_face_px=self.min_face_px,
            min_quality=self.min_face_quality,
            frame_distributor=frame_distributor,
            before_frame=self._pace_archive,
        )

    def _update_policy(self):
        self.policy = DecisionPolicy(
            match_threshold=self.match_thr,
            unknown_threshold=self.unknown_thr,
            match_margin=self.match_margin,
            ignore_threshold=self.ignore_thr,
            ignore_margin=self.ignore_margin,
            min_confirmations=self.min_confirmations,
        )

    def update_decision_policy(self, **updates):
        match_thr = float(updates.get("match_thr", self.match_thr))
        unknown_thr = float(updates.get("unknown_thr", self.unknown_thr))
        min_confirmations = int(updates.get("min_confirmations", self.min_confirmations))
        if unknown_thr >= match_thr:
            raise ValueError("unknown_threshold must be lower than match_threshold")
        if min_confirmations > self.max_attempts:
            raise ValueError("min_confirmations cannot exceed max_attempts")
        for key, value in updates.items():
            if hasattr(self, key):
                setattr(self, key, value)
        self._update_policy()
        for st in self.events.values():
            st["decision"].policy = self.policy

    def _new_event_state(self, eid: str, cam: str, start_time=None, end_time=None, *, record=True, **extra):
        st = {
            "camera": cam, "attempts": 0, "best_score": 0.0, "best_person": None,
            "best_unknown": None, "last_try": 0.0, "done": False,
            "ended": end_time is not None, "created": time.time(),
            "start_time": start_time or time.time(), "end_time": end_time,
            "decision": DecisionAccumulator(self.policy),
            "backend_generation": getattr(getattr(self, "engine", None), "backend_generation", 0),
            "liveness_history": [], "liveness": None,
            "processing_lock": threading.Lock(),
        }
        st.update(extra)
        if self.audit and "sighting_camera_id" not in st:
            st["sighting_camera_id"] = access1_sightings.camera_at_observation(getattr(self, "access1", None), cam)
        if record and self.audit:
            self._audit_later(self.audit.start_event, eid, cam, st["start_time"], _final=True)  # 7.6.13: queued
        return st

    # ---------- MQTT ----------

    def start(self):
        m = self.cfg.get("mqtt") or {}
        if str(m.get("host") or "").strip():
            c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=self.prefix)
            if m.get("user"):
                c.username_pw_set(m["user"], m.get("password", ""))
            c.will_set(f"{self.prefix}/status", "offline", retain=True)
            self.client = c
            c.on_connect = self._guard_callback(self._on_connect)
            c.on_message = self._guard_callback(self._on_message)
            c.on_disconnect = self._guard_callback(self._on_disconnect)
            c.on_subscribe = self._guard_callback(self._on_subscribe)
            c.connect_async(m["host"], int(m.get("port", 1883)), keepalive=60)
            c.loop_start()
        else:
            self.client = None
            log.info("MQTT is not configured; native recognition remains available")
        self._check_frigate()
        # 6.10.0: FaceID's own wake-up; it watches only cameras set to FaceID or shadow.
        self.stream_observations.native.start()
        threading.Thread(target=self._worker, daemon=True, name="faceid-worker").start()
        threading.Thread(target=self._worker, args=("clip",), daemon=True, name="faceid-clip-worker").start()
        threading.Thread(target=self._finalizer, daemon=True, name="faceid-finalizer").start()
        threading.Thread(target=self._live_sampler, daemon=True, name="faceid-live-sampler").start()
        if self.audit:
            self.audit.recover_running_jobs()
            self._dispatch_pending_jobs()
            threading.Thread(
                target=self._job_dispatcher, daemon=True, name="faceid-job-dispatcher"
            ).start()
        if self.poll_interval > 0 and str((self.cfg.get("frigate") or {}).get("url") or "").strip():
            threading.Thread(target=self._poller, daemon=True, name="faceid-poller").start()

    @staticmethod
    def _guard_callback(callback):
        def guarded(*args, **kwargs):
            try:
                return callback(*args, **kwargs)
            except Exception:
                log.exception("MQTT callback failed; connection remains active")
        return guarded

    def camera_enabled(self, camera: str, *, profiles=None) -> bool:
        """Return the live UI override, falling back to the legacy allow-list."""
        if self.camera_profiles is not None:
            stored = (self.camera_profiles.all() if profiles is None else profiles).get(camera)
            if isinstance(stored, dict) and "enabled" in stored:
                return bool(stored["enabled"])
        return not self.cameras or camera in self.cameras

    def set_camera_enabled(self, camera: str, enabled: bool) -> dict:
        if self.camera_profiles is None:
            raise RuntimeError("Camera profiles are unavailable")
        profile = self.camera_profiles.set_enabled(camera, enabled)
        if not enabled:
            self.present[camera] = {}
            self._last_presence.pop(camera, None)
            self._publish_presence(camera)
        log.info("camera %s automatic analysis %s", camera, "enabled" if enabled else "disabled")
        return profile

    def _job_dispatcher(self):
        while True:
            time.sleep(2)
            self._keep_running("Job dispatcher", self._dispatch_pending_jobs)

    def _keep_running(self, name, step):
        """7.6.11: a background loop survives one failed round, for example a locked history.
        Until now one locked moment stopped the job dispatcher or the finalizer until a restart."""
        try:
            step()
        except Exception:
            now = time.monotonic()
            warned = self.__dict__.setdefault("_loop_warned", {})
            if now - warned.get(name, -60.0) >= 60:
                warned[name] = now
                log.exception("%s: this round failed; it tries again on the next one", name)

    def _dispatch_pending_jobs(self):
        with self._jobs_lock:
            self._dispatch_pending_jobs_locked()

    def _dispatch_pending_jobs_locked(self):
        if not self.audit:
            return
        jobs = self.audit.pending_jobs(kind="snapshot")
        for clip_kind in CLIP_JOBS:
            jobs = [*jobs, *self.audit.pending_jobs(limit=50, kind=clip_kind)]
        for job in jobs:
            eid, kind = job["event_id"], job["kind"]
            if not self.camera_enabled(job["camera"]):
                self.audit.finalize(
                    eid, "camera_disabled", end_ts=job.get("end_ts") or time.time()
                )
                self.audit.complete_job(eid, kind)
                continue
            if eid not in self.events:
                self.events[eid] = self._new_event_state(
                    eid, job["camera"], start_time=job.get("start_ts"),
                    end_time=job.get("end_ts"), recovered=True,
                    stream_observation=kind == 'stream_archive',
                    ended=kind == 'stream_archive' or job.get("end_ts") is not None,
                )
            key = (eid, kind)
            if key in self._queued_jobs:
                continue
            try:
                work_queue = self.clip_queue if kind in CLIP_JOBS else self.queue
                work_queue.put_nowait({"eid": eid, "kind": kind, "queued_at": time.perf_counter()})
                self._queued_jobs.add(key)
            except queue.Full:
                continue

    def _enqueue_job(self, eid: str, kind: str = "snapshot") -> bool:
        with self._jobs_lock:
            return self._enqueue_job_locked(eid, kind)

    def _enqueue_job_locked(self, eid: str, kind: str = "snapshot") -> bool:
        if (eid, kind) in self._queued_jobs:
            return True
        state = self.events.get(eid)
        if (kind == "snapshot" and state and self.audit
                and callable(getattr(type(self.audit), "queue_snapshot", None))):
            if not self.camera_enabled(state["camera"]) or not self.audit.queue_snapshot(
                    eid, state["camera"], state["start_time"]):
                return False
            # Normal admission below. On a real queue.Full the dispatcher
            # can still recover the durable pending job in its next round.
        elif self.audit:
            self.audit.queue_job(eid, kind)
            self._dispatch_pending_jobs()
            return (eid, kind) in self._queued_jobs
        try:
            work_queue = self.clip_queue if kind in CLIP_JOBS else self.queue
            work_queue.put_nowait({"eid": eid, "kind": kind, "queued_at": time.perf_counter()})
            self._queued_jobs.add((eid, kind))
            return True
        except queue.Full:
            return False

    def _flush_deferred_jobs(self):
        with self._jobs_lock:
            for key, item in list(self._deferred_jobs.items()):
                state = self.events.get(item["eid"])
                if state and state["processing_lock"].locked():
                    continue
                try:
                    work_queue = self.clip_queue if item.get("kind") in CLIP_JOBS else self.queue
                    work_queue.put_nowait(item)
                except queue.Full:
                    continue
                self._deferred_jobs.pop(key, None)

    def _others_at_door(self, eid, st):
        """7.3.0 (door rule A): others seen at the door with this person, for messages.

        Empty with one person, so single-person messages are unchanged. `recognized` lists
        other events on the same camera already recognized when this message is built."""
        count = int(st.get("others_at_door") or 0)
        if not count:
            return {}
        recognized = sorted({
            other.get("best_person") for key, other in list(self.events.items())
            if key != eid and isinstance(other, dict) and other.get("camera") == st.get("camera")
            and other.get("done") and other.get("best_person") and not other.get("ended")})
        return {"others_at_door": {"count": count, "recognized": recognized}}

    def _check_frigate(self):
        """Beim Start einmal nachsehen, ob Frigate ueberhaupt antwortet.

        Ohne diese Zeile im Log ist "es erkennt nichts" kaum von "es kommt nichts an"
        zu unterscheiden."""
        url = str((self.cfg.get("frigate") or {}).get("url") or "").strip().rstrip("/")
        if not url:
            log.info("Frigate is not configured; direct-stream recognition remains available")
            return
        try:
            r = self.frigate.request("GET", "/api/config", timeout=8)
            if r.status_code != 200:
                log.error("Frigate at %s replied HTTP %s — without snapshots nothing can be recognised", url, r.status_code)
                return
            cams = list((r.json().get("cameras") or {}).keys())
            log.info("Frigate reachable (%s), cameras: %s", url, ", ".join(cams) or "keine")
            if self.cameras:
                unknown = self.cameras - set(cams)
                if unknown:
                    log.warning("Configured camera(s) %s do not exist in Frigate — nothing from these will ever be processed", ", ".join(sorted(unknown)))
        except (requests.RequestException, ValueError) as e:
            log.error("Frigate at %s unreachable: %s — snapshots, and therefore recognition, will fail", url, e)

    def mqtt_health(self):
        """Broker connection state; this does not claim HA has registered entities."""
        return {"connected": bool(self.client and self.client.is_connected()),
                "configured": bool(str((self.cfg.get("mqtt") or {}).get("host") or "").strip())}

    def _on_disconnect(self, *args):
        record_mqtt(self, 'connection', 'disconnected')
        self.stream_observations.set_online(False)

    def _on_subscribe(self, client, userdata, mid, reason_codes, properties):
        record_mqtt(self, 'acknowledge', mid, reason_codes)

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        observer = getattr(self, "stream_observations", None)
        if getattr(reason_code, "is_failure", reason_code != 0):
            if observer is not None:observer.set_online(False)
            record_mqtt(self, 'connection', 'connection_rejected')
            log.warning("MQTT connection rejected (%s)", reason_code)
            return
        if observer is not None:observer.set_online(True)
        log.info("MQTT connected (%s), subscribing to %s/events", reason_code, self.frigate_topic)
        record_mqtt(self, 'connection', 'connecting_subscription')
        result = client.subscribe(f"{self.frigate_topic}/events")
        record_mqtt(self, 'subscribed', result)
        client.subscribe(f"{self.frigate_topic}/+/person")
        client.subscribe(f"{self.frigate_topic}/available")
        self.continuous.reconnect()
        client.subscribe(f"{self.prefix}/v1/review/set")
        client.publish(f"{self.prefix}/status", "online", retain=True)
        self._publish_discovery()
        alerts = getattr(self, "alerts", None)
        if alerts is not None:
            alerts.publish_discovery(client)

    def _capture_profile(self, camera, profile=None):
        """Diagnostic-only read; an unavailable capture cannot change routing."""
        if not capture_active(self, camera):
            return {}
        try:
            profiles = self.camera_profiles
            profile = profiles.get(camera) if profile is None and profiles else profile
            fields = profile_capture_fields(profile)
            status = profiles.read_status() if profiles and hasattr(profiles, 'read_status') else {}
            fields.update(profile_read_status=status.get('status', 'unknown'),
                          profile_fallback_used=status.get('fallback_used', False))
            return fields
        except Exception:
            return {'reason': 'profile_capture_unavailable'}

    def _capture_incoming(self, after, kind, retained):
        if not isinstance(after, dict) or not capture_active(self, after.get('camera')):
            return
        try:
            camera, eid = after.get('camera'), after.get('id')
            snapshot = after.get('snapshot')
            capture_emit(self, eid, camera, 'frigate_event_received',
                **self._capture_profile(camera), event_type=kind,
                label=after.get('label'), retained=bool(retained),
                false_positive=bool(after.get('false_positive')),
                old_handled=eid in self._handled,
                event_ended=bool(after.get('end_time') or kind == 'end'),
                event_start_time=after.get('start_time'), has_snapshot=bool(after.get('has_snapshot')),
                capture_timestamp=snapshot.get('frame_time') if isinstance(snapshot, dict) else None)
        except Exception:
            pass

    def _on_message(self, client, userdata, msg):
        received_monotonic = time.perf_counter()
        record_mqtt(self, 'message', msg.topic == self.frigate_topic + '/events')
        if msg.topic == self.frigate_topic + '/available':
            self.stream_observations.online=msg.payload.decode(errors='replace') == 'online'
            if not self.stream_observations.online:self.stream_observations.cancel_all('frigate_offline')
        if msg.topic == self.frigate_topic + '/events':
            try:
                try:
                    stream_payload=json.loads(msg.payload)
                    stream_after=stream_payload.get('after') or {}
                except (ValueError,TypeError,AttributeError):
                    record_mqtt(self, 'parsed', None)
                    return
                record_mqtt(self, 'parsed', stream_after)
                self._capture_incoming(stream_after, stream_payload.get('type'), getattr(msg,'retain',False))
                native = getattr(self, 'native_detector_test', None)
                if native is not None:  # 6.9.8 measurement reference only
                    native.note_frigate_event(stream_after, stream_payload.get('type'), getattr(msg,'retain',False))
                if self.stream_observations.configured(stream_after.get('camera')):
                    capture_emit(self, stream_after.get('id'), stream_after.get('camera'),
                                 'event_dispatch', reason='configured_stream_observer',
                                 dispatch_source=self._capture_profile(stream_after.get('camera')).get('source'))
                    self.stream_observations.event(stream_after,stream_payload.get('type'),getattr(msg,'retain',False))
                    return
                capture_emit(self, stream_after.get('id'), stream_after.get('camera'),
                             'event_dispatch', reason='snapshot_or_continuous_path',
                             source='snapshots', dispatch_source='snapshots')
            except (ValueError,TypeError,AttributeError):
                return
        if self.continuous.mqtt(msg.topic, msg.payload):
            return
        try:
            payload = json.loads(msg.payload)
        except json.JSONDecodeError:
            return
        if msg.topic == f"{self.prefix}/v1/review/set":
            if not self.audit:
                return
            event_id = str(payload.get("event_id") or "")
            label = str(payload.get("label") or "")
            allowed = {
                person["name"] for person in self.gallery.persons().values()
            } | {"__unknown__"}
            ok = bool(
                event_id and label in allowed
                and self.audit.set_ground_truth(
                    event_id, label, str(payload.get("reviewer") or "HA action")
                )
            )
            client.publish(
                f"{self.prefix}/v1/review/result",
                json.dumps({"event_id": event_id, "label": label, "ok": ok}),
            )
            return
        after = payload.get("after") or {}
        etype = payload.get("type")
        self.continuous.observe_event(after, etype)
        if after.get("label") != "person":
            capture_emit(self, after.get('id'), after.get('camera'), 'event_skipped', reason='label_not_person')
            return
        cam = after.get("camera", "")
        if not self.camera_enabled(cam):
            capture_emit(self, after.get('id'), cam, 'event_skipped', reason='camera_disabled')
            return
        eid = after.get("id")
        if not eid:
            capture_emit(self, None, cam, 'event_skipped', reason='event_id_missing')
            return
        profile = self.camera_profiles.get(cam) if self.camera_profiles else {}
        continuous_mode = profile.get("recognition_mode", "event") != "event"
        if continuous_mode and not self._live_access_camera({"camera": cam}):
            capture_emit(self, eid, cam, 'event_skipped', reason='continuous_without_snapshot_access')
            return
        if eid not in self.events and self.audit:
            finalized = self._history_has(eid)
            if finalized is not False:
                # 7.6.13: when the history cannot answer, the event's next message asks again.
                capture_emit(self, eid, cam, 'event_skipped',
                             reason='event_already_finalized' if finalized else 'history_unanswered')
                return
        if eid not in self._handled:
            self._handled.append(eid)
        self._ensure_discovery(cam)
        st = self.events.get(eid)
        if st is None:
            st = self._new_event_state(
                eid, cam, start_time=after.get("start_time") or time.time(),
                mqtt_received_monotonic=received_monotonic,
            )
            self.events[eid] = st
        st["access_only"] = continuous_mode
        if cam != st["camera"]:
            capture_emit(self, eid, cam, 'event_skipped', reason='event_camera_mismatch')
            return
        if etype in ("new", "update"):
            st["live_updated_at"] = time.time()
            snapshot = after.get("snapshot")
            timestamp = snapshot.get("frame_time") if isinstance(snapshot, dict) else None
            # Do not substitute after.frame_time, arrival time or event start:
            # the best event image may be older than all three.
            st["live_snapshot_ts"] = (
                timestamp if type(timestamp) in (int, float) and math.isfinite(timestamp)
                and timestamp >= st["start_time"] and 0 <= time.time() - timestamp < 10
                and not getattr(msg, "retain", False) and not after.get("end_time") else None
            )
        if etype == "end":
            st["ended"] = True
            st["end_time"] = after.get("end_time") or time.time()
            if self.audit:
                self._audit_later(self.audit.mark_ended, eid, st["end_time"], _final=True)
        if st["done"] or st["attempts"] >= self.max_attempts:
            capture_emit(self, eid, cam, 'event_skipped',
                         reason='event_completed' if st['done'] else 'attempt_limit', attempts=st['attempts'])
            return
        if after.get("has_snapshot") and time.time() - st["last_try"] >= self.recognition_interval(cam):
            st["last_try"] = time.time()
            if not self._enqueue_job(eid, "snapshot"):
                capture_emit(self, eid, cam, 'snapshot_skipped', reason='queue_rejected')
                if self.queue.full():
                    log.warning("snapshot queue full, event %s not dispatched immediately", eid)
                else:
                    log.debug("snapshot not eligible for immediate dispatch: %s", eid)
            else:
                capture_emit(self, eid, cam, 'snapshot_queued', queue_depth=self.queue.qsize())
        else:
            capture_emit(self, eid, cam, 'snapshot_skipped',
                         reason='snapshot_not_available' if not after.get('has_snapshot') else 'sampling_interval')

    # ---------- Verarbeitung ----------

    def _history_has(self, eid):
        """Whether the history holds this event's result, or None when it cannot answer now. Never
        waits: all of Frigate's messages share the thread that asks (7.6.13)."""
        lookup = getattr(type(self.audit), "local_was_finalized", None)
        if lookup is None:
            return bool(self.audit.was_finalized(eid))
        try:
            return lookup(self.audit, eid, timeout=0)
        except sqlite3.Error:
            return None

    def recognition_interval(self, camera):
        profile = self.camera_profiles.get(camera) if self.camera_profiles else {}
        return min(self.retry_secs, .25) if profile.get("fast_recognition") else self.retry_secs

    def _live_sampler(self):
        while True:
            time.sleep(.25)
            try:
                self.stream_observations.tick()
                self._schedule_live_jobs()
                self.continuous.tick()
            except Exception:
                log.exception("Live frame scheduling failed; access checks remain required")

    def _live_access_camera(self, st):
        profile = self.camera_profiles.get(st["camera"]) if self.camera_profiles else {}
        connector = getattr(self, "access1", None)
        return bool(profile.get("fast_recognition") and profile.get("high_resolution")
                    and connector is not None and connector.transport is not None)

    def _capture_snapshot_skip(self, eid, st, now):
        if not capture_active(self, st.get('camera')):
            return
        try:
            updated = st.get('live_updated_at')
            reason = ('mqtt_update_missing' if updated is None else
                      'mqtt_update_stale' if not 0 <= now - updated < 10 else
                      'observation_window_expired' if not 0 <= now - st['created'] < 30 else
                      'event_completed' if st['done'] else
                      'event_ended' if st['ended'] or st.get('end_time') else
                      'recovered_or_polled_event' if st.get('recovered') or st.get('polled') else
                      'attempt_limit' if st['attempts'] >= self.max_attempts else
                      'fetch_limit' if st.get('live_fetches', 0) >= 12 else
                      'camera_disabled' if not self.camera_enabled(st['camera']) else
                      'sampling_interval_or_camera_not_eligible')
            capture_emit(self, eid, st['camera'], 'snapshot_skipped', reason=reason,
                         attempts=st['attempts'], **self._capture_profile(st['camera']))
        except Exception:
            pass

    def _schedule_live_jobs(self, now=None):
        now = time.time() if now is None else now
        for eid, st in list(self.events.items()):
            self._schedule_held_records(eid, st)
            pending = st.get("notification_payload")
            if (pending and not st.get("notification_complete")
                    and time.perf_counter() >= st.get("notification_next_retry", 0)):
                self._publish_notification(eid, st, pending["decision"], pending["person"], pending["score"],
                    margin=pending["margin"], confirmations=pending["confirmations"])
            # Only a recent MQTT event may request a bounded live burst. Recovered,
            # ended, disabled and completed events retain the existing archival path.
            updated = st.get("live_updated_at")
            if (updated is None or not 0 <= now - updated < 10
                    or not 0 <= now - st["created"] < 30
                    or st["done"] or st["ended"] or st.get("end_time")
                    or st.get("recovered") or st.get("polled")
                    or st["attempts"] >= self.max_attempts
                    or st.get("live_fetches", 0) >= 12
                    or not self.camera_enabled(st["camera"])
                    or not (self._live_access_camera(st) or (
                        self.camera_profiles and self.camera_profiles.get(st["camera"]).get("fast_recognition")))
                    or now - st["last_try"] < self.recognition_interval(st["camera"])):
                self._capture_snapshot_skip(eid, st, now)
                continue
            if self._live_access_camera(st):
                # Avoid queue/audit churn for work the execution-time gate would
                # reject anyway. Keep that final gate: state may change after this.
                timestamp = st.get("live_snapshot_ts")
                if (type(timestamp) not in (int, float) or not math.isfinite(timestamp)
                        or timestamp < st["start_time"] or not 0 <= now - timestamp < 10):
                    timing_frame_wait(self, eid, st, "capture_timestamp_missing_or_stale")
                    continue
                if st.get("snapshot_anchor_retry_at") is not None and not self._anchor_retry_due(st):
                    timing_frame_wait(self, eid, st, "association_anchor_pending")
                    continue
                if timestamp <= st.get("live_snapshot_consumed_ts", 0) and not self._anchor_retry_due(st):
                    timing_frame_wait(self, eid, st, "unchanged_capture_timestamp")
                    continue
            with self._jobs_lock:
                if (eid, "snapshot") in self._queued_jobs or (eid, "clip") in self._queued_jobs:
                    capture_emit(self, eid, st['camera'], 'snapshot_skipped', reason='event_job_already_pending')
                    continue
                if self._enqueue_job_locked(eid, "snapshot"):
                    st["last_try"] = now
                    capture_emit(self, eid, st['camera'], 'snapshot_queued', queue_depth=self.queue.qsize())

    def record_timing(self, stage, seconds):
        with self._timing_lock:
            self._timings.setdefault(stage, deque(maxlen=128)).append(max(0.0, seconds) * 1000)

    _native_stages = ("native_live_to_recognition", "native_detection_to_recognition",
                      "native_quality_to_recognition", "native_candidate_to_recognition",
                      "native_rebound_to_recognition", "native_first_quality_to_recognition",
                      "native_usable_to_recognition", "native_detection_to_candidate",
                      "native_continuous_to_recognition")
    _frame_metrics = ("wait", "detect_wait", "embed_wait", "detect", "embed", "age")

    def _sample_window(self, camera):
        # Called under _timing_lock. Camera names can change during the process lifetime.
        if camera not in self._native_samples:
            self._native_samples[camera] = (deque(maxlen=128), deque(maxlen=128))
            if len(self._native_samples) > MAX_NATIVE_CAMERAS:
                self._native_samples.popitem(last=False)
        self._native_samples.move_to_end(camera)
        return self._native_samples[camera]

    def record_native_frame(self, camera, *, detect_wait_ms, detect_ms, embed_wait_ms,
                            embed_ms, age_ms, faces, detect_blocker=None):
        # One row per frame (there may be several faces). No identity, images or event IDs.
        row = (detect_wait_ms + embed_wait_ms, detect_wait_ms, embed_wait_ms, detect_ms, embed_ms, age_ms)
        if not all(math.isfinite(x) and x >= 0 for x in row):
            return
        with self._timing_lock:
            blocker = detect_blocker if detect_blocker in (
                "detect", "embed", "faces", "background", "yielded", "wakeup",
                "shadow", "liveness", "model", "confirmation", "recognition") else None
            self._sample_window(camera)[0].append((*row, blocker, faces))
            if row[0] > 50:
                self._clip_yield_until = time.monotonic() + 1.0

    def record_native_quality(self, camera, grade):
        if grade in ("distant", "weak", "ready"):
            with self._timing_lock:
                self._sample_window(camera)[1].append(grade)

    def _pace_archive(self):
        # Only the recorded clip worker yields. No frame, proof or live sample is discarded.
        # Bound the pause even if other cameras remain busy indefinitely.
        with self._timing_lock:
            delay = min(0.04, self._clip_yield_until - time.monotonic())
            if delay > 0:
                self._clip_yields += 1
        if delay > 0:
            time.sleep(delay)

    def _record_recognition_timing(self, eid, st, source, live_capture):
        # Stream sessions reuse this clock field at session creation, including
        # native wake-ups where there is no MQTT message.
        start = st.get("mqtt_received_monotonic")
        if start is None:
            return
        elapsed = st["confirmed_monotonic"] - start
        if st.get("native_event"):
            if not live_capture or source != STREAM_SOURCE or not math.isfinite(elapsed) or elapsed < 0:
                return
            detection = quality = candidate = rebound = None
            if st.get("direct_local"):
                lead = st.get("detection_lead", 0.0)
                offset = st.get("quality_frame_offset")
                if math.isfinite(lead) and lead >= 0:
                    detection = elapsed + lead
                if offset is not None and 0 <= offset <= elapsed:
                    quality = elapsed - offset
                vote = st.get("first_candidate_at")
                if vote is not None and start <= vote <= st["confirmed_monotonic"]:
                    candidate = st["confirmed_monotonic"] - vote
                resumed = st.get("rebound_frame_offset")
                if resumed is not None and 0 < resumed <= elapsed:
                    rebound = elapsed - resumed
            # Keep all clocks aligned over the same 128 confirmations.
            def since_first(key):
                offset = st.get(key)
                if st.get("direct_local") and offset is not None and 0 <= offset <= elapsed:
                    return elapsed - offset
                return None
            approach = detection - candidate if detection is not None and candidate is not None else None
            row = (elapsed, detection, quality, candidate, rebound, since_first("first_seen_quality_offset"),
                   since_first("first_usable_offset"), approach, since_first("continuous_usable_offset"))
            timings = zip(self._native_stages, row)
            camera = st["camera"]
            with self._timing_lock:
                self._native_live_timings.setdefault(camera, deque(maxlen=128)).append(row)
                self._native_live_timings.move_to_end(camera)
                if len(self._native_live_timings) > MAX_NATIVE_CAMERAS:
                    self._native_live_timings.popitem(last=False)
        else:
            stage = "mqtt_to_recognition"
            self.record_timing(stage, elapsed)
            timings = [(stage, elapsed)]
        for stage, duration in timings:
            if duration is None:
                continue
            capture_emit(self, eid, st['camera'], stage, source=source, duration_ms=duration * 1000)
            if getattr(self, "timing_diagnostics", False) is True:
                log.info("timing event=%s stage=%s elapsed_ms=%.1f", eid, stage, duration * 1000)

    def performance(self):
        def summarize(samples):
            return {name: {"samples": len(values), "p50_ms": round(median(values), 2),
                           "p95_ms": round(values[math.ceil(len(values)*.95)-1], 2)}
                    for name, values in samples.items() if values}

        with self._timing_lock:
            samples = {name: sorted(values) for name, values in self._timings.items() if values}
            native = {camera: list(values) for camera, values in self._native_live_timings.items()}
            frames = {camera: (list(rows), list(grades))
                      for camera, (rows, grades) in self._native_samples.items()}
            pacing = {"active": self._clip_yield_until > time.monotonic(), "yields": self._clip_yields}
        report = summarize(samples)
        report["native_frames"] = {
            camera: {**summarize({name: sorted(row[i] for row in rows)
                                  for i, name in enumerate(self._frame_metrics)}),
                     "grades": dict(Counter(grades)), "over_50_ms": sum(row[0] > 50 for row in rows),
                     "detection_blockers": dict(Counter(row[-2] for row in rows if row[1] > 50 and row[-2])),
                     "multi_face_frames": sum(row[-1] > 1 for row in rows)}
            for camera, (rows, grades) in frames.items()}
        report["archive_pacing"] = pacing
        for index, stage in enumerate(self._native_stages):
            report[stage] = summarize({
                camera: sorted(row[index] * 1000 for row in rows if row[index] is not None)
                for camera, rows in native.items()})
        return {**report, "live_queue": self.queue.qsize(), "clip_queue": self.clip_queue.qsize(),
                "camera_sampling": self.continuous.report()}

    def _worker(self, kind="snapshot"):
        work_queue = self.clip_queue if kind == "clip" else self.queue
        while True:
            self._work_once(work_queue)

    def _work_once(self, work_queue):
        item = work_queue.get()
        state = self.events.get(item.get("eid"))
        # 6.9.8: engine and liveness time of this job counts for its camera (Resources page).
        with resource_camera_tag((state or {}).get("camera") or item.get("camera")):
            return self._work_item(work_queue, item)

    def _work_item(self, work_queue, item):
        eid = item["eid"]
        kind = item.get("kind", "snapshot")
        started = time.perf_counter()
        state = self.events.get(eid)
        event_lock = state.get("processing_lock") if state else None
        locked = False
        deferred = False
        try:
            # Never discard evidence on lock contention or stall other cameras.
            if event_lock is not None:
                locked = event_lock.acquire(blocking=kind in CLIP_JOBS)
                if not locked:
                    with self._jobs_lock:
                        self._deferred_jobs[(eid, kind)] = item
                    deferred = True
                    return
            self.record_timing(f"{kind}_queue_wait", started - item.get("queued_at", started))
            capture_emit(self, eid, (state or {}).get('camera'), f'{kind}_queue_wait',
                         queue_wait_ms=max(0, started - item.get('queued_at', started)) * 1000)
            if getattr(self, "timing_diagnostics", False) is True:
                log.info("timing event=%s stage=%s_queue_wait elapsed_ms=%.1f", eid, kind,
                         (started - item.get("queued_at", started)) * 1000)
            if self.audit:
                self.audit.mark_job_running(eid, kind)
            state = self.events.get(eid)
            if state is not None and not self.camera_enabled(state["camera"]):
                if self.audit:
                    self.audit.finalize(
                        eid, "camera_disabled",
                        end_ts=state.get("end_time") or time.time(),
                    )
                    self.audit.complete_job(eid, kind)
                state["done"] = True
                return
            if kind in CLIP_JOBS:
                background = self.engine.background_work() if hasattr(self.engine, "background_work") else nullcontext()
                with background:
                    self._process_clip(eid)
            else:
                live = (state is not None and not state.get("ended") and not state.get("end_time")
                        and self._live_access_camera(state))
                priority = self.engine.live_work() if live and hasattr(self.engine, "live_work") else nullcontext()
                with priority:
                    self._process(eid)
            if self.audit:
                self.audit.complete_job(eid, kind)
        except ClipNotReady as e:
            capture_emit(self, eid, (state or {}).get('camera'), 'clip_unavailable', reason='clip_not_ready')
            state = self.events.get(eid)
            retries = int((state or {}).get("clip_not_ready_retries", 0)) + 1
            if state is not None:
                state["clip_not_ready_retries"] = retries
                state["clip_queued"] = False
            status = "pending"
            if self.audit:
                self.audit.observation(
                    eid, int((state or {}).get("attempts", 0)),
                    "clip_not_ready", source="clip",
                )
                status = self.audit.retry_job(
                    eid, kind, str(e), delay=self.clip_retry_seconds,
                    max_attempts=self.clip_retry_attempts,
                )
            if status == "failed" or retries >= self.clip_retry_attempts:
                if state is not None:
                    state["clip_analyzed"] = True
                log.warning(
                    "event %s: clip remained unavailable after %d attempts; continuing without clip evidence",
                    eid, retries,
                )
            else:
                log.info(
                    "event %s: clip not ready; retry %d/%d in %.0fs",
                    eid, retries + 1, self.clip_retry_attempts,
                    self.clip_retry_seconds,
                )
        except Exception as e:
            capture_emit(self, eid, (state or {}).get('camera'), 'processing_failed', reason='processing_exception')
            if self.audit:
                self.audit.retry_job(eid, kind, str(e))
            log.exception("error while handling event %s (%s)", eid, kind)
        finally:
            if locked:
                event_lock.release()
            self.record_timing(kind, time.perf_counter() - started)
            capture_emit(self, eid, (state or {}).get('camera'), kind + '_processing',
                         duration_ms=max(0, time.perf_counter() - started) * 1000)
            with self._jobs_lock:
                if not deferred:
                    self._queued_jobs.discard((eid, kind))
            work_queue.task_done()
            self._flush_deferred_jobs()

    def _process_clip(self, eid: str):
        st = self.events.get(eid)
        if st is None or st["done"] or st.get('native_event'):
            return
        st["clip_queued"] = False
        capture_emit(self, eid, st['camera'], 'archive_fallback', source='clip',
                     event_ended=bool(st.get('end_time') or st.get('ended')), reason='clip_analysis_started')
        reference = (
            st["best_unknown"]["emb"] if st.get("best_unknown") is not None else None
        )
        profile = self.camera_profiles.get(st["camera"]) if self.camera_profiles else None
        stream = st.get('stream_observation') or (profile or {}).get('observation_source', 'snapshots') != 'snapshots'
        if stream:
            if not self._stream_archive_subject(eid, st, profile):
                st['clip_analyzed'] = True
                return
            reference = st['archive_reference']
            if st['done']:return
        hour = time.localtime().tm_hour
        min_face_px = (
            profile["night_min_face_px"] if profile and (hour >= 19 or hour < 6)
            else profile["min_face_px"] if profile else self.min_face_px
        )
        samples = self.clip_analyzer.analyze(
            eid, reference_embedding=reference, min_face_px=min_face_px,
            roi=profile.get("roi") if profile and profile.get("mode") == "intercom" else None,
            **({'subject_only': True} if stream else {}),
        )
        st["clip_analyzed"] = True
        capture_emit(self, eid, st['camera'], 'clip_analysis_complete', source='clip', candidate_count=len(samples))
        log.info("event %s: clip analysis produced %d diverse face sample(s)", eid, len(samples))
        for sample in samples:
            if st["done"]:
                break
            st["attempts"] += 1
            self._process_face(
                eid, st, sample.frame, sample.face,
                quality=sample.quality, source=f"clip:{sample.frame_index}",
            )

    def _stream_archive_subject(self, eid, st, profile):
        """Only an ended Frigate person's own crop may identify the subject of its clip."""
        if not st['ended'] or (profile or {}).get('event_source') == 'native':
            return False
        revision = self.camera_profiles.observation_config(st['camera'])[2]
        def current():
            return (self.events.get(eid) is st and self.camera_enabled(st['camera'])
                    and self.camera_profiles.observation_config(st['camera'])[2] == revision)
        if st.get('archive_reference') is not None:
            return st['recognition_guard']()
        metadata = self.frigate.event(eid)
        if metadata is None:raise ClipNotReady('Frigate event metadata is not ready')
        data = metadata.get('data') or {}
        if (metadata.get('camera') != st['camera'] or metadata.get('label') != 'person' or metadata.get('id') != eid
                or metadata.get('false_positive') or not isinstance(data, dict) or data.get('type') != 'object'
                or not data.get('box')):
            capture_emit(self, eid, st['camera'], 'archive_fallback', reason='archive_subject_unverified')
            return False
        ended = metadata.get('end_time')
        if type(ended) not in (int, float) or not math.isfinite(ended) or ended <= 0:
            raise ClipNotReady('Frigate event has not ended')
        st['end_time'] = ended
        if self.audit:self.audit.mark_ended(eid, ended)
        image = self.frigate.archived_person_crop(eid, data['box'])
        reference = st.get('archive_live_reference')
        if image is None and reference is None:raise ClipNotReady('Frigate clean event crop is not ready')
        subject = None
        if image is not None:
            found = self.engine.detect_faces(image)
            usable = usable_faces(image, found, profile, min_face_px=self.min_face_px,
                                  min_quality=self.min_face_quality, apply_roi=False)
            if len(found) == 1 and len(usable) == 1:
                face, quality = usable[0]
                self.engine.embed_face(image, face)
                observed = FaceTracker._observation(face)
                if observed is not None and (reference is None or mutual_assignments([reference], [face]) == [0]):
                    subject = face, quality
                    reference = observed[1]
        if reference is None or not current():
            capture_emit(self, eid, st['camera'], 'archive_fallback', reason='archive_subject_ambiguous_or_unusable')
            return False
        # The archived vote starts a separate decision. Live samples, proof and
        # timing never contribute to the archived result or vice versa.
        st.update(stream_observation=True, recognition_guard=current, archive_reference=reference,
                  stream_proof=None, access1_evidence_ts=None, decision=DecisionAccumulator(self.policy),
                  liveness_history=[], liveness=None, liveness_blocked=False)
        if subject:
            face, quality = subject
            st['attempts'] += 1
            self._process_face(eid, st, image, face, quality=quality, source='archive_event_crop')
        return True

    def _process(self, eid: str):
        st = self.events.get(eid)
        if st is None or st["done"]:
            return
        if st.get('stream_observation') or (st.get('recovered') and self.stream_observations.configured(st['camera'])):
            if st.get('ended'):
                profile = self.camera_profiles.get(st['camera'])
                self._stream_archive_subject(eid, st, profile)
            return
        try:
            self._process_snapshot(eid)
        except Exception:
            st.pop("candidate_fingerprint", None)
            st.pop("candidate_live", None)
            st.pop("candidate_snapshot_ts", None)
            raise
        else:
            timestamp = st.pop("candidate_snapshot_ts", None)
            if timestamp is not None:
                st["live_snapshot_consumed_ts"] = timestamp
            fingerprint = st.pop("candidate_fingerprint", None)
            if fingerprint is not None:
                st["snapshot_fingerprint"] = fingerprint
                if st.pop("candidate_live", False):
                    st.setdefault("live_fingerprints", deque(maxlen=12)).append(fingerprint)

    @staticmethod
    def _snapshot_profile_key(profile):
        return json.dumps(profile or {}, sort_keys=True, separators=(",", ":"))

    def _snapshot_context_valid(self, eid, st, profile_key, timestamp):
        """An association anchor never refreshes the image's existing proof."""
        profile = self.camera_profiles.get(st["camera"]) if self.camera_profiles else {}
        return (self.events.get(eid) is st and not st.get("ended")
                and not st.get("end_time") and not st.get("recovered")
                and not st.get("polled") and self.camera_enabled(st["camera"])
                and profile.get("observation_source", "snapshots") == "snapshots"
                and self._snapshot_profile_key(profile) == profile_key
                and type(timestamp) in (int, float) and math.isfinite(timestamp)
                and timestamp >= st["start_time"] and 0 <= time.time() - timestamp < 10
                and 0 <= time.time() - st.get("live_updated_at", 0) < 10
                and 0 <= time.time() - st["created"] < 30)

    def _snapshot_reset(self, eid, st, reason):
        """Reset only this event's evidence; anchors cannot carry confirmations."""
        st["snapshot_association_generation"] = st.get("snapshot_association_generation", 0) + 1
        st["liveness_history"] = []
        st["liveness"] = None
        st["liveness_subject"] = None
        st["liveness_keys"] = set()
        st["decision"] = DecisionAccumulator(self.policy)
        st.pop("snapshot_subject_track", None)
        st.pop("best_recognized", None)
        if st.get("snapshot_association_reason") != reason:
            log.info("event %s (%s): snapshot association %s", eid, st["camera"], reason)
            if self.audit:
                self.audit.observation(eid, st["attempts"], reason,
                                       source="secure_live_snapshot")
        st["snapshot_association_reason"] = reason
        capture_emit(self, eid, st['camera'], 'snapshot_association_reset', reason=reason,
                     source='secure_live_snapshot', qualifying_samples=0)

    def _snapshot_anchors(self, st, profile_key):
        # Include active already-recognized subjects until their event ends;
        # consuming one event must not hide a competing anchor from the next.
        with self._jobs_lock:
            states = [(key, other) for key, other in self.events.items()
                      if other.get("camera") == st["camera"]
                      and not other.get("ended") and not other.get("end_time")
                      and not other.get("stream_observation")
                      and other.get("snapshot_anchor_profile") == profile_key
                      and other.get("snapshot_anchor") is not None]
        return states

    @staticmethod
    def _anchor_retry_due(st):
        due = st.get('snapshot_anchor_retry_at')
        return due is not None and time.monotonic() >= due

    def _obtain_snapshot_anchor(self, eid, st, profile, valid):
        if not valid():
            st.pop("snapshot_anchor_retry_at", None)
            return False
        if st.get("snapshot_anchor_terminal_reason"):
            return False
        if st.get("snapshot_anchor") is None:
            if time.monotonic() < st.get("snapshot_anchor_retry_at", 0):
                return False
            st.pop("snapshot_anchor_retry_at", None)
            if st.get("snapshot_anchor_attempts", 0) >= 12:
                self._snapshot_reset(eid, st, "association_anchor_unavailable")
                return False
            st["snapshot_anchor_attempts"] = st.get("snapshot_anchor_attempts", 0) + 1
            # association_frame checks the event/camera before AND after its
            # cropped, unannotated image request. No gallery match takes place.
            anchor_fetch_started = time.perf_counter()
            with self.engine.live_io() if hasattr(self.engine, "live_io") else nullcontext():
                image, reason = fetch_anchor(self.frigate, eid, st["camera"])
            capture_emit(self, eid, st['camera'], 'anchor_fetch', accepted=image is not None,
                         attempts=st['snapshot_anchor_attempts'], reason=reason,
                         duration_ms=max(0, time.perf_counter() - anchor_fetch_started) * 1000)
            if not valid():
                self._snapshot_reset(eid, st, "association_context_changed")
                return False
            if image is None:
                failures = st.get("snapshot_anchor_transient_failures", 0) + 1
                st["snapshot_anchor_transient_failures"] = failures
                if reason in TRANSIENT_ANCHOR and failures < 2:
                    st['snapshot_anchor_retry_at'] = time.monotonic() + ANCHOR_RETRY_SECONDS
                else:
                    st['snapshot_anchor_terminal_reason'] = reason
                self._snapshot_reset(eid, st, reason)
                return False
            st["snapshot_anchor_transient_failures"] = 0
            digest = hashlib.sha256(np.ascontiguousarray(image)).hexdigest()
            if digest == st.get("snapshot_anchor_digest"):
                st["snapshot_anchor_retry_at"] = time.monotonic() + ANCHOR_RETRY_SECONDS
                return False
            capture_preview(self, eid, st['camera'], image, 'anchor')
            anchor_diagnostics = {} if capture_active(self, st['camera']) else None
            with timing_stage(self, eid, "snapshot_anchor"):
                anchor, reason = single_anchor(self.engine, image, profile,
                    min_face_px=self.min_face_px, min_quality=self.min_face_quality,
                    diagnostics=anchor_diagnostics)
            # Cache only completed inference, so a model exception stays retryable.
            st["snapshot_anchor_digest"] = digest
            capture_emit(self, eid, st['camera'], 'anchor_result',
                         **(anchor_diagnostics or {}), accepted=anchor is not None)
            if not valid():
                self._snapshot_reset(eid, st, "association_context_changed")
                return False
            if anchor is None:
                # An early bad pose is not terminal. Retry only association,
                # within the existing context lifetime and a bounded fetch count.
                st["snapshot_anchor_retry_at"] = time.monotonic() + ANCHOR_RETRY_SECONDS
                self._snapshot_reset(eid, st, reason)
                return False
            st["snapshot_anchor"] = anchor
        return True

    def _snapshot_subject(self, eid, st, img, usable, profile, timestamp):
        """Associate the triggering person, never the best gallery/quality face."""
        profile_key = self._snapshot_profile_key(profile)
        valid = lambda: self._snapshot_context_valid(eid, st, profile_key, timestamp)
        if not valid():
            self._snapshot_reset(eid, st, "association_context_changed")
            return None
        if len(usable) > 4:
            self._snapshot_reset(eid, st, "association_overcrowded_frame")
            return None
        if st.get("snapshot_anchor_profile") != profile_key:
            self._snapshot_reset(eid, st, "association_anchor_pending")
            st.pop("snapshot_anchor", None)
            st.pop("snapshot_tracker", None)
            st.pop("snapshot_anchor_retry_at", None)
            st.pop("snapshot_anchor_terminal_reason", None)
            st.pop("snapshot_anchor_digest", None)
            st.pop("snapshot_anchor_transient_failures", None)
            st["snapshot_anchor_attempts"] = 0
            st["snapshot_anchor_profile"] = profile_key
        if not self._obtain_snapshot_anchor(eid, st, profile, valid):
            return None
        faces = [face for _, face in usable]
        with timing_stage(self, eid, "snapshot_candidate_embeddings"):
            for face in faces:
                if hasattr(self.engine, "embed_face"):
                    self.engine.embed_face(img, face)
        if not valid() or any(FaceTracker._observation(face) is None for face in faces):
            self._snapshot_reset(eid, st, "association_context_or_embedding_invalid")
            return None
        states = self._snapshot_anchors(st, profile_key)
        association_diagnostics = {} if capture_active(self, st['camera']) else None
        assignments = mutual_assignments([other["snapshot_anchor"] for _, other in states], faces,
                                         diagnostics=association_diagnostics)
        own = next((index for index, (key, _) in enumerate(states) if key == eid), None)
        selected = assignments[own] if own is not None else None
        if association_diagnostics is not None:
            rows = association_diagnostics.get('assignments', [])
            details = rows[own] if own is not None and own < len(rows) else {'reason': 'event_anchor_missing'}
            capture_emit(self, eid, st['camera'], 'subject_assignment', **details,
                         candidate_count=len(faces), anchor_count=len(states), accepted=selected is not None)
        if selected is None:
            capture_preview(self, eid, st['camera'], img, 'rejected')
            self._snapshot_reset(eid, st, "association_ambiguous")
            return None
        tracker = st.setdefault("snapshot_tracker", FaceTracker(max_tracks=8))
        previous = {key: track.bbox.copy() for key, track in tracker._tracks.items()}
        tracks, _ = tracker.update(faces, time.monotonic())
        track_ids = {id(face): key for key, face in tracks}
        ambiguous = overlapping_indices(faces)
        for index, face in enumerate(faces):
            key = track_ids.get(id(face))
            for other_index in range(index + 1, len(faces)):
                other = faces[other_index]
                other_key = track_ids.get(id(other))
                if key in previous and other_key in previous:
                    old = previous[key][:2] + previous[key][2:] - previous[other_key][:2] - previous[other_key][2:]
                    new = face.bbox[:2] + face.bbox[2:] - other.bbox[:2] - other.bbox[2:]
                    if float(np.dot(old, new)) < 0:
                        ambiguous.update((index, other_index))
        if selected in ambiguous:
            capture_preview(self, eid, st['camera'], img, 'rejected', bbox=faces[selected].bbox)
            self._snapshot_reset(eid, st, "association_overlap_or_crossing")
            return None
        track = track_ids.get(id(faces[selected]))
        if track is None:
            self._snapshot_reset(eid, st, "association_track_unavailable")
            return None
        if st.get("snapshot_subject_track") not in (None, track):
            self._snapshot_reset(eid, st, "association_track_changed")
        st["snapshot_subject_track"] = track
        st["snapshot_association_reason"] = "association_established"
        capture_preview(self, eid, st['camera'], img, 'associated', bbox=faces[selected].bbox)
        generation = st.get("snapshot_association_generation", 0)

        def guard():
            if (not valid() or generation != st.get("snapshot_association_generation", 0)
                    or st.get("snapshot_subject_track") != track):
                return False
            current = self._snapshot_anchors(st, profile_key)
            matches = mutual_assignments([other["snapshot_anchor"] for _, other in current], faces)
            return any(key == eid and matches[row] == selected for row, (key, _) in enumerate(current))

        return usable[selected], guard

    def _process_snapshot(self, eid: str):
        st = self.events.get(eid)
        if st is None or st["done"]:
            return
        camera_profile = (
            self.camera_profiles.get(st["camera"])
            if self.camera_profiles is not None else None
        )
        capture_emit(self, eid, st['camera'], 'snapshot_eligibility',
                     **self._capture_profile(st['camera'], camera_profile),
                     event_ended=bool(st.get('ended') or st.get('end_time')),
                     event_start_time=st.get('start_time'), attempts=st['attempts'])
        if camera_profile and camera_profile.get("recognition_mode", "event") != "event":
            if not self._live_access_camera(st):
                capture_emit(self, eid, st['camera'], 'snapshot_skipped', reason='continuous_without_snapshot_access')
                st.update(done=True, clip_analyzed=True)
                return
            st["access_only"] = True
        img = None
        fetch_started = time.perf_counter()
        fetch_wall = time.time()
        source = "snapshot"
        st["sighting_frame_ts"] = st.get("live_snapshot_ts")
        st["access1_evidence_ts"] = None
        live_access = (self._live_access_camera(st) and not st["ended"]
                       and not st.get("end_time") and not st.get("recovered") and not st.get("polled"))
        notification_live = bool(camera_profile and camera_profile.get("fast_recognition")
                                 and not st["ended"] and not st.get("end_time")
                                 and not st.get("recovered") and not st.get("polled"))
        if live_access:
            if (st.get("live_fetches", 0) >= 12 or time.time() - st["created"] >= 30
                    or not 0 <= time.time() - st.get("live_updated_at", 0) < 10):
                self._capture_snapshot_skip(eid, st, time.time())
                return
            timestamp = st.get("live_snapshot_ts")
            if (type(timestamp) not in (int, float) or not math.isfinite(timestamp)
                    or timestamp < st["start_time"] or not 0 <= time.time() - timestamp < 10):
                if not st.get("live_timestamp_warned"):
                    log.info("event %s (%s): live_snapshot_timestamp_missing_or_stale", eid, st["camera"])
                    st["live_timestamp_warned"] = True
                capture_emit(self, eid, st['camera'], 'snapshot_skipped', reason='capture_timestamp_missing_or_stale',
                             capture_timestamp=timestamp)
                return
            st["live_timestamp_warned"] = False
            if st.get("snapshot_anchor_retry_at") is not None:
                if self._anchor_retry_due(st):
                    profile_key = st.get("snapshot_anchor_profile")
                    self._obtain_snapshot_anchor(eid, st, camera_profile,
                        lambda: self._snapshot_context_valid(eid, st, profile_key, timestamp))
                # Do not spend live sample/fetch budgets while no anchor can
                # bind them. An anchor retry itself never collects evidence.
                return
            if timestamp <= st.get("live_snapshot_consumed_ts", 0):
                timing_frame_wait(self, eid, st, "unchanged_capture_timestamp")
                return
            st["live_fetches"] = st.get("live_fetches", 0) + 1
            with timing_stage(self, eid, "live_image_fetch"):
                with self.engine.live_io() if hasattr(self.engine, "live_io") else nullcontext():
                    img = self.frigate.live_event_frame(eid)
            if img is None:
                self.record_timing("snapshot_fetch", time.perf_counter() - fetch_started)
                capture_emit(self, eid, st['camera'], 'snapshot_acquisition', source='secure_live_snapshot',
                             accepted=False, reason='live_event_frame_unavailable',
                             duration_ms=max(0, time.perf_counter() - fetch_started) * 1000)
                return
            # Preserve the timestamp taken BEFORE the request. A newer MQTT image
            # may arrive during I/O; it must not refresh this image's age.
            if (st["ended"] or st.get("end_time") or st["done"]
                    or not self.camera_enabled(st["camera"])
                    or not 0 <= time.time() - timestamp < 10):
                log.info("event %s (%s): live_frame_expired_or_ended during fetch", eid, st["camera"])
                capture_emit(self, eid, st['camera'], 'snapshot_skipped', reason='live_frame_expired_or_ended',
                             capture_timestamp=timestamp)
                return
            source = "secure_live_snapshot"
            st["access1_evidence_ts"] = timestamp
            st["candidate_snapshot_ts"] = timestamp
        elif notification_live:
            # Event snapshots retain Frigate's best person image and can stay
            # unchanged while the person turns toward the camera. Notification
            # sampling needs current frames; these never carry admission proof.
            if st.get("live_fetches", 0) >= 12 or time.time() - st["created"] >= 30:
                return
            st["live_fetches"] = st.get("live_fetches", 0) + 1
            content = self.frigate.latest_frame_bytes(st["camera"], timeout=2.0)
            if content:
                img = cv2.imdecode(np.frombuffer(content, np.uint8), cv2.IMREAD_COLOR)
                if img is not None:
                    source = "live_camera"
                    st["sighting_frame_ts"] = time.time()
            if st["ended"] or st.get("end_time") or st["done"] or not self.camera_enabled(st["camera"]):
                return
            if img is None:
                img = self.frigate.snapshot(eid, crop=not camera_profile.get("high_resolution"))
        if not live_access and not notification_live and img is None and camera_profile and camera_profile.get("high_resolution"):
            # Preserve the non-access/enrollment-compatible capture path.
            timestamps = [time.time(), float(st.get("start_time") or time.time())]
            for timestamp in timestamps:
                img = self.frigate.recording_frame(st["camera"], timestamp)
                if img is not None:
                    # A requested recording timestamp is not verified capture
                    # metadata. Keep it usable for recognition, never admission.
                    source = "recording"
                    break
        if img is None:
            img = self.frigate.snapshot(eid, crop=True)
        st['walk_sample_at'] = (timestamp if source == 'secure_live_snapshot' else
                                fetch_wall if source == 'live_camera' else st.get('live_snapshot_ts'))
        self.record_timing("snapshot_fetch", time.perf_counter() - fetch_started)
        capture_emit(self, eid, st['camera'], 'snapshot_acquisition', source=source,
                     accepted=img is not None, capture_timestamp=st.get('access1_evidence_ts'),
                     duration_ms=max(0, time.perf_counter() - fetch_started) * 1000,
                     event_ended=bool(st.get('ended') or st.get('end_time')))
        if img is None:
            st["attempts"] += 1
            if self.audit:
                self.audit.observation(eid, st["attempts"], "no_snapshot")
            log.info("event %s (%s): no snapshot from Frigate", eid, st["camera"])
            return
        capture_preview(self, eid, st['camera'], img, 'live')
        if source not in ('secure_live_snapshot', 'live_camera'):
            capture_emit(self, eid, st['camera'], 'archive_fallback', source=source,
                         reason='snapshot_without_live_access_proof',
                         event_ended=bool(st.get('ended') or st.get('end_time')))
        # Hash the same BGR bytes without copying each full-resolution snapshot.
        fingerprint = hashlib.sha256(np.ascontiguousarray(img)).hexdigest()
        if fingerprint == st.get("snapshot_fingerprint") or (live_access and fingerprint in st.get("live_fingerprints", ())):
            timing_frame_wait(self, eid, st, "duplicate_image")
            return
        st["candidate_fingerprint"] = fingerprint
        st["candidate_live"] = live_access
        st["attempts"] += 1
        st["context_frame"] = img
        # Keep the complete detection set for ambiguity tests. Recognition of a
        # rejected face is unnecessary, including on non-access Frigate frames.
        separate = (hasattr(self.engine, "detect_faces") and
                    (live_access or getattr(self.engine, "supports_embedding_timing", False) is True))
        generation = getattr(self.engine, "backend_generation", 0)
        with timing_stage(self, eid, "face_detection"):
            found = self.engine.detect_faces(img) if separate else self.engine.faces(img)
        capture_emit(self, eid, st['camera'], 'detection_result', source=source,
                     candidate_count=len(found), reason='detection_only' if separate else 'detection_and_embedding')
        if source == "live_camera" and any(
            other_eid != eid and other.get("camera") == st["camera"]
            and not other.get("ended") and not other.get("end_time")
            for other_eid, other in list(self.events.items())
        ):
            # Even one visible face is ambiguous when another tracked person
            # remains present, including after that person's recognition ended.
            if self.audit:
                self.audit.observation(eid, st["attempts"], "multiple_events", source=source)
            log.info("event %s (%s): attempt %d, multiple active person events for current camera frame",
                     eid, st["camera"], st["attempts"])
            return
        if source == "live_camera" and len(found) > 1:
            # Current camera frames have no event-specific person crop. Choosing
            # the clearest face could attribute a bystander to this event.
            if self.audit:
                self.audit.observation(eid, st["attempts"], "multiple_faces", source=source)
            log.info("event %s (%s): attempt %d, multiple faces in current camera frame",
                     eid, st["camera"], st["attempts"])
            return
        if camera_profile and camera_profile.get("mode") == "intercom":
            height, width = img.shape[:2]
            left, top, right, bottom = camera_profile.get("roi", [0, 0, 1, 1])
            found = [face for face in found if (
                left <= float(face.bbox[0] + face.bbox[2]) / 2 / max(width, 1) <= right
                and top <= float(face.bbox[1] + face.bbox[3]) / 2 / max(height, 1) <= bottom
            )]
        hour = time.localtime().tm_hour
        camera_min_face_px = (
            camera_profile["night_min_face_px"]
            if camera_profile and (hour >= 19 or hour < 6)
            else camera_profile["min_face_px"] if camera_profile else self.min_face_px
        )
        measured = [
            (measure_face_quality(
                img, item, min_face_px=camera_min_face_px,
                min_quality=self.min_face_quality,
            ), item)
            for item in found
        ]
        usable = [(quality, item) for quality, item in measured if quality.usable]
        capture_emit(self, eid, st['camera'], 'quality_result', source=source,
                     candidate_count=len(found), usable_count=len(usable))
        if capture_active(self, st['camera']):
            for measured_quality, item in measured[:4]:
                capture_emit(self, eid, st['camera'], 'candidate_quality', source=source,
                             quality=measured_quality.score, accepted=measured_quality.usable,
                             det_score=float(item.det_score),
                             face_px=int(min(item.bbox[2] - item.bbox[0], item.bbox[3] - item.bbox[1])))
        if not usable:
            capture_preview(self, eid, st['camera'], img, 'rejected')
            if source == "secure_live_snapshot":
                self._snapshot_reset(eid, st, "association_no_usable_face")
            # Haeufigster Normalfall (Ruecken zur Kamera, zu weit weg) — trotzdem
            # protokollieren, sonst sieht ein stiller Log wie ein Defekt aus. Die
            # Unterscheidung "zu klein" vs. "gar keins" entscheidet, wo man sucht:
            # zu klein deutet auf Frigates snapshots.height oder Kameraabstand,
            # gar keins eher auf Blickwinkel oder Licht.
            h, w = img.shape[:2]
            if found:
                big = max(quality.face_px for quality, _ in measured)
                best_quality = max((quality.score for quality, _ in measured), default=0.0)
                if self.audit:
                    self.audit.observation(
                        eid, st["attempts"], "low_quality", face_px=big,
                        quality=best_quality, source=source,
                    )
                log.info(
                    "event %s (%s): attempt %d, no usable face (largest %dpx, "
                    "best quality %.3f, snapshot %dx%d)",
                    eid, st["camera"], st["attempts"], big, best_quality, w, h,
                )
            else:
                if self.audit:
                    self.audit.observation(eid, st["attempts"], "no_face", source=source)
                log.info("event %s (%s): attempt %d, no face detected in snapshot %dx%d",
                         eid, st["camera"], st["attempts"], w, h)
            return
        if source == "secure_live_snapshot":
            subject = self._snapshot_subject(eid, st, img, usable, camera_profile,
                                             st.get("access1_evidence_ts"))
            if subject is None:
                return
            (quality, face), guard = subject
            st["recognition_guard"] = guard
            try:
                self._process_face(eid, st, img, face, quality=quality, source=source)
            finally:
                st.pop("recognition_guard", None)
                if not st.get("done") and not guard():
                    self._snapshot_reset(eid, st, "association_changed_during_processing")
        else:
            quality, face = max(usable, key=lambda item: item[0].score)
            if separate:
                with timing_stage(self, eid, "face_embedding"):
                    self.engine.embed_face(img, face)
                if generation != getattr(self.engine, "backend_generation", 0):
                    capture_emit(self, eid, st['camera'], 'sample_rejected', source=source,
                                 reason="inference_backend_changed")
                    return
            self._process_face(eid, st, img, face, quality=quality, source=source)

    def _audit_writer(self, *, retention=False):
        # Retention only removes obsolete files. Its two coalescing jobs may
        # never stand between two ordered history writes or a flush barrier.
        name = "_retention_executor" if retention else "_audit_executor"
        writer = self.__dict__.get(name)
        if writer is None:
            with _AUDIT_WRITER_LOCK:
                writer = self.__dict__.get(name)
                if writer is None:
                    writer = HistoryWriter(limit=2 if retention else AUDIT_QUEUE_LIMIT)
                    setattr(self, name, writer)
        return writer

    def _audit_later(self, write, *args, _key=None, _final=False, **kwargs):
        """History writes off the recognition path, in submission order; never waits.

        7.6.11: a full queue no longer stops the caller. A newer write with the same ``_key``
        replaces one still waiting; intermediate writes beyond the limit are dropped and counted;
        ``_final`` writes (a recognition's rows) always run. main.py enables ``audit_async``;
        otherwise (tests, tools) writes run inline."""
        if getattr(self, "audit_async", False) is not True:
            try:
                write(*args, **kwargs)
            except Exception:
                log.exception("Audit write failed")
            return None
        retention = _key in (("prune_evidence",), ("prune_face_evidence",))
        result = self._audit_writer(retention=retention).submit(write, *args, key=_key, final=_final, **kwargs)
        if result == "closed":
            # Shutting down: older writes have run; write in place rather than lose the record.
            try:
                write(*args, **kwargs)
            except Exception:
                log.exception("Audit write failed")
        return result

    def _audit_flush(self, timeout=2.0):
        """Wait until every queued audit write has completed. Never on the door path (7.6.11)."""
        writer = self.__dict__.get("_audit_executor")
        if writer is not None and not writer.flush(timeout):
            # 6.9.5 port: older writes always complete before final evidence, also after the warning.
            log.warning("Audit writer still draining after %.1f s; waiting before final evidence", timeout)
            writer.flush()

    def history_status(self):
        """7.6.11: the history writer and the records thread, for the health page and captures."""
        writer = self.__dict__.get("_audit_executor")
        with _AUDIT_WRITER_LOCK:
            records = dict(getattr(self, "_records_counts", None) or {},
                           waiting=getattr(self, "_records_pending", 0), limit=RECORDS_LIMIT)
        retention = self.__dict__.get("_retention_executor")
        return {"writer": writer.status() if writer is not None else None, "records": records,
                "retention": retention.status() if retention is not None else None}

    def _write_held_records(self, eid, st):
        """Write a held recognition once. The caller holds the event's processing lock.

        7.6.11: no wait for the history queue first. Its rows follow the queued ones in order,
        and the final picture is protected from late provisional ones (AuditStore.save_evidence)."""
        records = st.get("held_records")
        if records is None:
            return
        try:
            records()
        except Exception:
            log.exception("Could not save the recognition of event %s", eid)
        finally:
            st["held_records"] = None

    def _schedule_held_records(self, eid, st):
        """Save a recognition whose live proof did not complete in time, off the sampler thread."""
        if (st.get("held_records") is None or st.get("records_queued")
                or not (st["ended"] or time.monotonic() >= st["records_due"])):
            return
        # Unlike the live sample caller, the periodic sampler does not
        # already own the event lock. Reserve the save without ever waiting
        # for a concurrent finalization (or its history barrier).
        if not st["processing_lock"].acquire(blocking=False):
            return
        try:
            if st.get("held_records") is None or st.get("records_queued"):
                return
            st["records_queued"] = st["records_queuing"] = True
        finally:
            st["processing_lock"].release()
        try:
            self._save_off_thread(st, lambda: self._write_held_records(eid, st))
        finally:
            st.pop("records_queuing", None)

    def _save_off_thread(self, st, save, gate=None, *, optional=False):
        """Run one event's saving on the records thread, in order.

        7.6.11: bounded. An ``optional`` save (a clearer picture) is skipped while RECORDS_LIMIT
        saves wait; a recognition's own records always run. Both are counted.
        7.6.12: the picture of a held recognition is written before the event's lock is taken, so a
        slow disk never holds up that event.
        7.6.13: never more than RECORDS_HARD_LIMIT saves wait here. Beyond it the event's pictures
        are let go at once and its rows go to the history writer (``without_picture``), which has
        its own limit and counts what it loses."""
        def run():
            try:
                if isinstance(gate, threading.Event):
                    gate.wait(ACCESS1_POST_GATE_SECONDS)
                try:
                    if st.get("held_records") is not None and callable(st.get("records_picture")):
                        st["records_picture"]()
                    with st["processing_lock"]:
                        save()
                except Exception:
                    log.exception("Could not save a recognition")
            finally:
                with _AUDIT_WRITER_LOCK:
                    self._records_pending -= 1
        with _AUDIT_WRITER_LOCK:
            counts = self.__dict__.setdefault("_records_counts", {"saved": 0, "skipped": 0, "over_limit": 0,
                                                                  "without_picture": 0})
            pending = self.__dict__.get("_records_pending", 0)
            if pending >= RECORDS_LIMIT:
                if optional:
                    counts["skipped"] += 1
                    return
                counts["over_limit"] += 1
            full = pending >= RECORDS_HARD_LIMIT
            if full:
                counts["without_picture"] = counts.get("without_picture", 0) + 1
            else:
                counts["saved"] += 1
                self._records_pending = pending + 1
                writer = self.__dict__.get("_records_executor")
                if writer is None:
                    from concurrent.futures import ThreadPoolExecutor
                    writer = self._records_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="faceid-records")
        if not full:
            writer.submit(run)
            return
        st["records_without_picture"] = True
        for name in ("best_recognized", "best_unknown", "pending_face_samples", "context_frame"):
            if name in st:
                st[name] = {} if name == "best_recognized" else () if name == "pending_face_samples" else None

        # This fallback runs *on* the history FIFO. The finalizer cannot
        # drain it while holding this event's lock until the save is done.
        with _AUDIT_WRITER_LOCK:
            st["pending_overflow"] = st.get("pending_overflow", 0) + 1

        def finished():
            with _AUDIT_WRITER_LOCK:
                st["pending_overflow"] -= 1

        def rows():
            try:
                with st["processing_lock"]:
                    save()
            finally:
                finished()
        if self._audit_later(rows, _final=True) == "lost":
            finished()  # the finalizer still owns any held records

    def add_better_picture(self, eid, crop, taken):
        """7.6.9: a clearer picture of the person this event recognized, taken after the door
        request. Records that still wait are written first: they hold the picture of the recognition."""
        if self.audit is None:
            return
        st = self.events.get(eid)
        audit = self.audit

        def save():
            if st is not None:
                self._write_held_records(eid, st)
            # After the recognition's own rows in the history queue: it needs its saved picture.
            self._audit_later(audit.save_better_picture, eid, crop, taken, _key=("better_picture", eid))
        self._save_off_thread(st or {"processing_lock": nullcontext()}, save, optional=True)

    def _save_after_request(self, st, save, gate=None):
        """Save once the door request has left; the caller holds the event's processing lock.

        7.6.7: a FaceID wake-up camera has one loop for its pictures. It never waits for
        Access1, the disk or MQTT, so its saving runs on the records thread. Like
        ``_audit_later``, tests and tools without ``audit_async`` save inline."""
        if st.get("direct_local") and getattr(self, "audit_async", False) is True:
            self._save_off_thread(st, save, gate)
            return
        if isinstance(gate, threading.Event):
            gate.wait(ACCESS1_POST_GATE_SECONDS)
        save()

    def _submit_access1(self, eid, st, decision, source, guard):
        """Queue the Access1 identity request for a recognized decision (identity frozen now).

        Returns the connector's "POST started" event, or None."""
        if st.get("local_only"):
            return
        if (st.get("continuous_sighting") or st.get("stream_observation") and source != STREAM_SOURCE
                or (guard is not None and not guard())):
            return None
        # Setup walk test (6.9.1): the result is shown in setup; Access1 is not asked.
        walk_test = getattr(self, "setup_walk_test", None)
        if walk_test is not None and walk_test.intercept(eid, st, decision, source=source):
            st["sighting_walk_test"] = True
            return None
        access1 = getattr(self, "access1", None)
        if access1 is None:
            return None
        # 7.3.1: one request per person per FaceID wake-up camera until that person has left.
        native = getattr(getattr(self, "stream_observations", None), "native", None)
        claimed = bool(st.get("native_event")) and native is not None
        if claimed:
            st["path_event"], st["path_visit"] = eid, native.visit(st["camera"], decision.slug, eid)
        if not access1.door_camera(st["camera"]):
            # 7.6.10: recognized and kept for Camera Path; only a door camera asks. 7.6.13: while
            # requests have to wait nothing is claimed; who still stands there is checked again.
            if claimed:
                access1.ask_when_ready(st["camera"], decision.slug, eid)
            return None
        if claimed and not native.claim(st["camera"], decision.slug, eid):
            st["same_person_at_door"] = True
            log.info("event %s (%s): %s already has an Access1 request from this door; "
                     "no second request until they have left", eid, st["camera"], decision.person)
            capture_emit(self, eid, st["camera"], "access1_skipped", source=source, reason="same_person_at_door")
            if self.audit:   # 7.6.12: queued, like every history write on this path
                self._audit_later(self.audit.observation, eid, st.get("attempts", 0), "same_person_at_door",
                                  score=float(decision.score), source=source, _final=True)
            return None
        renewed = native.renewal(st["camera"], decision.slug) if claimed else None
        door_visit = st.get("path_visit") if claimed else None
        if renewed:
            reason, seconds = renewed
            # The gallery can merge a short return. Only a verified empty area
            # releases a door claim early. Keep the history key on st unchanged.
            if ENTRY8_DOOR and reason == "door_area_empty" and door_visit:
                door_visit = eid
            log.info("event %s (%s): %s may ask again after %.1f s: %s", eid, st["camera"], decision.person, seconds, reason)
            capture_emit(self, eid, st["camera"], "access1_request_renewed", source=source, reason=reason,
                         interval_ms=seconds * 1000)
        liveness = (st.get("stream_liveness") if source == STREAM_SOURCE else st.get("liveness")) or {}
        gate = access1.enqueue({
            "event_id": eid, "slug": decision.slug, "camera": st["camera"],
            "score": decision.score, "occurred_at": st.get("start_time"),
            "queued_at": time.time(),
            "evidence_source": source,
            # Keep the original subject/freshness proof alive through queue and
            # database delays. The connector never serializes this callback.
            "_snapshot_guard": guard if source == "secure_live_snapshot" else None,
            "stream_proof": st.get("stream_proof") if source == STREAM_SOURCE else None,
            "evidence_ts": st.get("access1_evidence_ts"),
            "event_ended": bool(st.get("end_time")),
            "liveness_confirmed": bool(liveness.get("confirmed")),
            "liveness_score": liveness.get("score"),
            "liveness_frames": liveness.get("live_frames", 0),
            # 7.6.13: a claim needs a camera that sees people leave; the door these pictures were for.
            "native": claimed,
            # Local only. Never send the visit identifier to the controller.
            "path_visit": door_visit,
            **({"assignment": st["assignment"]} if "assignment" in st else {}),
        })
        if gate is None and claimed:
            # Nothing was queued (connector off, queue full): don't hold the door claim.
            native.unclaim(st["camera"], decision.slug, eid)
            access1.ask_when_ready(st["camera"], decision.slug, eid)
        if gate is None and st.get("door_camera") and self.audit:
            self._audit_later(self.audit.observation, eid, st.get("attempts", 0), "door_request_failed",
                              score=float(decision.score), source=source, _final=True)
        return gate

    def _record_guest_candidate(self, eid, st, decision, liveness):
        if (st.get('walk_test_only') or st.get('continuous_sighting') or st.get('recognition_occurrence') == 'presence_update'
                or not str(decision.slug).startswith('guest:')):
            return
        guest_id = decision.slug.split(':', 1)[1]
        st['guest'] = {'id': guest_id, 'name': decision.person}
        result = self.guest_access.evaluate(guest_id, camera=st['camera'], score=decision.score,
            runner_up_score=decision.runner_up_score, liveness_confirmed=bool((liveness or {}).get('confirmed')),
            second_factor=False, event_id=eid)
        st['guest_access'] = result
        if self.client:
            self.client.publish(f'{self.prefix}/v1/guest_access', json.dumps(result, ensure_ascii=False), retain=False)

    def _process_face(self, eid: str, st: dict, img, face, quality=None, source="snapshot", *, frame_pad=None):
        if st["done"]:
            return
        backend_generation = getattr(getattr(self, "engine", None), "backend_generation", 0)
        if st.get("backend_generation", backend_generation) != backend_generation:
            capture_emit(self, eid, st["camera"], "sample_rejected", source=source,
                         reason="inference_backend_changed")
            return
        guard = st.get("recognition_guard")
        if source == STREAM_SOURCE and (guard is None or not st.get('stream_proof')):
            return
        if guard is not None and not guard():
            capture_emit(self, eid, st['camera'], 'sample_rejected', source=source, reason='recognition_guard')
            return
        pending_live_identity = False
        liveness_service = getattr(self, "liveness", None)
        profile = self.camera_profiles.get(st["camera"]) if self.camera_profiles else {}
        if source == "secure_live_snapshot" and profile.get("observation_source", "snapshots") != "snapshots":
            capture_emit(self, eid, st['camera'], 'sample_rejected', source=source, reason='camera_source_changed')
            return
        stream = source == STREAM_SOURCE
        stream_review = stream or source == 'stream_camera' or st.get('stream_observation')
        connector = getattr(self, 'access1', None)
        if source == "secure_live_snapshot" and connector is not None:
            door = self.stream_observations.assignment(st["camera"])
            if st.setdefault("assignment", door) != door and not st["done"]:
                # 7.6.17: as for a video: the door changed, or Access1's permission was interrupted.
                # This event starts over with its next picture.
                st.update(assignment=door, decision=DecisionAccumulator(self.policy), liveness_history=[],
                          liveness=None, liveness_subject=None)
                return
        walk = getattr(self, 'setup_walk_test', None)
        stream_access = stream and bool((connector and connector.transport and
                (getattr(connector, 'config', {}).get('cameras') or {}).get(st['camera']))
                or (walk and walk.active(st['camera'])))
        liveness_mode = profile.get("liveness_mode", "advisory")
        if liveness_mode == "local_only":
            st["local_only"] = True
        local_only = bool(st.get("local_only"))
        if local_only:
            liveness_service = None
            liveness_mode = "off"
            stream_access = False
            walk = None
        if stream_access and not (walk and walk.active(st['camera'])):
            st['door_camera'] = connector.door_camera(st['camera'])
        liveness_frame = {}
        if stream_review and liveness_mode == 'required' and liveness_service is None:
            st['liveness_blocked'] = pending_live_identity = True
            st['liveness'] = {'state':'unavailable', 'mode':'required', 'confirmed':False, 'live_frames':0}
        previous_slug = getattr(st.get('final_decision'), 'slug', '')
        guest_proof_pending = stream and str(previous_slug).startswith('guest:')
        if liveness_service is not None and (liveness_mode != "off" or stream_access or guest_proof_pending):
            # Only after subject association. Keep the failed frame in consensus
            # and the review evidence, without reserving a model for a size check.
            if (source in ("secure_live_snapshot", STREAM_SOURCE) and liveness_mode == "required"
                    and isinstance(liveness_service, LivenessDetector)):
                liveness_frame = liveness_service.reject_undersized(img, face)
                if (not liveness_frame and stream and frame_pad is not None
                        and profile.get('fast_recognition') and st.get('direct_local')):
                    with timing_stage(self, eid, "entry_pad_join"):
                        liveness_frame = frame_pad.take(st, img, face, liveness_service)
                    if (not guard() or backend_generation != getattr(self.engine, 'backend_generation', 0)):
                        return
            if not liveness_frame:
                scheduled = (self.engine.liveness_work(liveness_service) if hasattr(self.engine, "liveness_work")
                             else self.engine.model_work() if hasattr(self.engine, "model_work") else nullcontext())
                with timing_stage(self, eid, "liveness_with_queue"):
                    with scheduled:
                        with timing_stage(self, eid, "liveness_inference"):
                            liveness_frame = liveness_service.analyze(img, face)
            if ENTRY8 and liveness_mode == "required" and (stream or source == "secure_live_snapshot"):
                from addon_runtime import distinct_live
                liveness_frame = distinct_live(st, img, face, liveness_frame)
            capture_emit(self, eid, st['camera'], 'liveness_result', source=source,
                         liveness_state=liveness_frame.get('state'), liveness_score=liveness_frame.get('score'),
                         accepted=liveness_frame.get('live') is True, face_px=liveness_frame.get('face_px'),
                         threshold=liveness_frame.get('threshold'), minimum_pad_face_px=MIN_PAD_FACE_PX,
                         **_frame_key(st, source))
            if liveness_frame.get('live') is not True:
                capture_preview(self, eid, st['camera'], img, 'rejected', bbox=face.bbox)
            st["liveness_history"].append(liveness_frame)
            st["liveness"] = liveness_service.consensus(st["liveness_history"])
            st["liveness"]["mode"] = liveness_mode
            capture_emit(self, eid, st['camera'], 'liveness_progress', source=source,
                         liveness_state=st['liveness'].get('state'),
                         qualifying_samples=st['liveness'].get('live_frames'),
                         required_samples=st['liveness'].get('required_frames'),
                         reason='before_subject_binding')
            if self.audit and not (stream and liveness_mode == "required" and st.get("door_camera")
                                   and st["liveness"]["state"] == "live"):
                self._audit_later(self.audit.update_liveness, eid, dict(st["liveness"]), _key=("liveness", eid))
            if liveness_mode == "required" and not st["liveness"]["confirmed"]:
                state = st["liveness"]["state"]
                # Consensus stays pending. Report the actual reason and visible
                # size of this sample rather than a generic pending diagnosis.
                if (source == "secure_live_snapshot" and state == "pending"
                        and liveness_frame.get("state") == "insufficient"):
                    state = "insufficient"
                st["liveness_blocked"] = True
                if self.audit:
                    self._audit_later(
                        self.audit.observation,
                        eid, st["attempts"], f"liveness_{state}",
                        det_score=float(face.det_score),
                        face_px=(liveness_frame.get("face_px") if state == "insufficient" else
                                 int(min(face.bbox[2] - face.bbox[0], face.bbox[3] - face.bbox[1]))),
                        quality=float(quality.score) if quality else 0.0,
                        source=source, ts=time.time(),
                    )
                    # 7.6.11: during a photo or screen attempt this ran for every picture.
                    now = time.monotonic()
                    if now - st.get("rejected_picture_at", -REJECTED_PICTURE_SECONDS) >= REJECTED_PICTURE_SECONDS:
                        st["rejected_picture_at"] = now
                        self._audit_later(self.audit.save_evidence, eid, crop_face(img, face.bbox).copy(),
                                          provisional=True, _key=("picture", eid))
                progress = state == "pending" and liveness_frame.get("live") is True
                (log.info if progress else log.warning)(
                    "event %s (%s): required liveness check (%s, %s/%s live frames)",
                    eid, st["camera"], state, st["liveness"]["live_frames"],
                    st["liveness"]["required_frames"],
                )
                # Collect identity evidence on individually live, fresh frames
                # while consensus warms up. Never publish or enqueue until BOTH
                # existing liveness and identity policies have passed.
                timestamp = st.get("access1_evidence_ts")
                pending_live_identity = stream_review or (
                    source == "secure_live_snapshot"
                    and liveness_frame.get("live") is True
                    # A previous failed sample must not prevent binding this
                    # individually live sample to its subject during recovery.
                    and not st.get("ended") and not st.get("end_time")
                    and (type(timestamp) in (int, float)
                    and math.isfinite(timestamp)
                    and 0 <= time.time() - timestamp < 10)
                )
                if not pending_live_identity:
                    return
            if st["liveness"].get("confirmed"):
                st["liveness_blocked"] = False
        if source == "secure_live_snapshot" and hasattr(self.engine, "embed_face"):
            with timing_stage(self, eid, "face_embedding"):
                if getattr(self.engine, "supports_embedding_timing", False) is True:
                    timings = {}
                    try:
                        self.engine.embed_face(img, face, timings=timings)
                    finally:
                        for stage, seconds in timings.items():
                            self.record_timing(stage, seconds)
                            capture_emit(self, eid, st['camera'], stage, duration_ms=seconds * 1000)
                            if getattr(self, "timing_diagnostics", False) is True:
                                log.info("timing event=%s stage=%s elapsed_ms=%.1f", eid, stage, seconds * 1000)
                else:
                    self.engine.embed_face(img, face)
        emb = face.normed_embedding
        person_id = None
        with timing_stage(self, eid, "gallery_match"):
            capture_identity = bool(st.get("sighting_camera_id"))
            with self.gallery.assignment_lock if capture_identity else nullcontext():
                candidates = self.gallery.match_candidates(emb, limit=3)
                if capture_identity and candidates and candidates[0][2] >= self.match_thr:
                    person_id = access1_sightings.known_person(self.access1, candidates, st)
        guest_access = getattr(self, "guest_access", None)
        if guest_access is not None:
            guest_candidates = guest_access.candidates(
                emb, camera=st["camera"], now=st.get("start_time"), limit=2,
            )
            combined = sorted([*candidates, *guest_candidates], key=lambda item: item[2], reverse=True)
            if combined and str(combined[0][0]).startswith("guest:"):
                lead = float(combined[0][2]) - float(combined[1][2] if len(combined) > 1 else 0)
                if float(combined[0][2]) >= guest_access.threshold and lead >= guest_access.margin:
                    candidates = combined[:2]
                else:
                    candidates = [item for item in combined if not str(item[0]).startswith("guest:")][:2]
        slug, name, score = candidates[0] if candidates else (None, None, 0.0)
        _, runner_up, runner_up_score = (
            candidates[1] if len(candidates) > 1 else (None, None, 0.0)
        )
        ig, _, ignore_group = self.gallery.match_ignored_detail(emb)
        if backend_generation != getattr(getattr(self, "engine", None), "backend_generation", 0):
            return
        if guard is not None and not guard():
            return
        observation_key = hashlib.sha256(emb.astype("float32").tobytes()).hexdigest()
        if stream:
            # Identity uses the camera policy. Access counts only distinct live
            # embeddings that separately match the same gallery subject.
            subject = slug if (slug and math.isfinite(float(score)) and math.isfinite(float(runner_up_score))
                               and score >= self.match_thr and score - runner_up_score >= self.match_margin
                               and liveness_frame.get('live') is True) else None
            if not subject or subject != st.get('liveness_subject'):
                st['liveness_subject'] = subject
                st['stream_live_history'] = []
                st['liveness_keys'] = set()
                st.pop('stream_decision', None)
            history = st.setdefault('stream_live_history', [])
            keys = st.setdefault('liveness_keys', set())
            if subject and observation_key not in keys:
                keys.add(observation_key)
                history.append(liveness_frame)
                proof_votes = st.setdefault('stream_decision', DecisionAccumulator(self.policy))
                st['stream_identity'] = proof_votes.add(key=observation_key, slug=slug, person=name, score=float(score),
                    runner_up=runner_up, runner_up_score=float(runner_up_score), ignore_score=float(ig), ignore_group=ignore_group)
            st['stream_liveness'] = (qualified_live_consensus(liveness_service, history, st['stream_required'])
                                     if liveness_service else {})
            st['stream_samples'] = len(history)
            if self.audit and liveness_mode == "required" and st.get("door_camera"):
                self._audit_later(self.audit.update_liveness, eid, dict(st["stream_liveness"]),
                                  _key=("liveness", eid))
            st['stream_reason'] = ('same_subject_live' if history else 'identity_unconfirmed' if liveness_frame.get('live')
                                   else 'liveness_' + str(liveness_frame.get('state', 'unavailable')))
            if not history:st.pop('stream_deadline', None)
            pending_live_identity = liveness_mode == 'required' and not (st.get('liveness') or {}).get('confirmed')
        elif source == "secure_live_snapshot" and liveness_service is not None and liveness_mode != "off":
            # Bind admission proof to the recognized subject, not the event's
            # changing best-quality face. Ordinary/continuous recognition stays
            # on its existing path; no extra model inference is introduced.
            subject = slug if (slug and math.isfinite(float(score))
                               and score >= self.match_thr
                               and score - runner_up_score >= self.match_margin) else None
            previous = st.get("liveness_subject")
            if subject is None or subject != previous:
                st["liveness_history"] = [liveness_frame] if subject else []
                st["liveness_subject"] = subject
                st["liveness_keys"] = set()
                if previous is not None:
                    st["decision"] = DecisionAccumulator(self.policy)
            keys = st.setdefault("liveness_keys", set())
            if subject and observation_key in keys:
                # analyze() appended this frame before the identity was known.
                st["liveness_history"].pop()
            elif subject:
                keys.add(observation_key)
            st["liveness"] = liveness_service.consensus(st["liveness_history"])
            st["liveness"]["mode"] = liveness_mode
            if liveness_mode == "required":
                # An event anchor contributes zero samples. Preserve stricter
                # configured requirements and the automatic-access minimum.
                required = max(3, self.min_confirmations, liveness_service.required_frames)
                st['liveness'].update(qualified_live_consensus(
                    liveness_service, st['liveness_history'], required))

            if self.audit:self._audit_later(self.audit.update_liveness, eid, dict(st["liveness"]), _key=("liveness", eid))
            if liveness_mode == "required" and not st["liveness"]["confirmed"]:
                st["liveness_blocked"] = True
                pending_live_identity = True
            elif st["liveness"]["confirmed"]:
                st["liveness_blocked"] = False
        decision = st["decision"].add(
            key=observation_key,
            slug=slug,
            person=name,
            score=float(score),
            runner_up=runner_up,
            runner_up_score=float(runner_up_score),
            ignore_score=float(ig),
            ignore_group=ignore_group,
        )
        capture_emit(self, eid, st['camera'], 'identity_result', source=source, state=decision.status,
                     identity_score=float(score), identity_margin=float(decision.margin),
                     threshold=self.match_thr, qualifying_samples=decision.confirmations,
                     required_samples=self.min_confirmations, quality=float(quality.score) if quality else None,
                     **_frame_key(st, source))
        capture_emit(self, eid, st['camera'], 'sample_progress', source=source,
                     liveness_state=(st.get('liveness') or {}).get('state'),
                     qualifying_samples=(st.get('liveness') or {}).get('live_frames'),
                     required_samples=(st.get('liveness') or {}).get('required_frames'))
        quality_data = quality.to_dict() if quality else {}
        evidence_rank = (float(quality_data.get("score", 0)),
                         float(quality_data.get("sharpness", 0)), float(face.det_score))
        if decision.status in ("recognized_candidate", "recognized"):
            evidence = st.setdefault("best_recognized", {})
            previous = evidence.get(slug)
            crop = None
            if stream and liveness_mode == "required" and quality:
                # Rank only the gallery crop. A silhouette or a face washed
                # out by a hallway light can still have strong sharp edges.
                # Leave quality gates, embeddings, PAD and all votes untouched.
                light = quality_data.get("illumination", 1.0)
                frontal = quality_data.get("frontal", 1.0)
                # Compare actual native crops at equal scale. Prefer a live
                # picture over a distant candidate, then use bounded detail
                # so high-frequency noise cannot dominate the quality score.
                crop = crop_face(img, face.bbox)
                detail = picture_rank(crop, frontal)
                visual = evidence_rank[0] * (0.6 + 0.25 * light + 0.15 * frontal)
                evidence_rank = (liveness_frame.get('live') is True,
                                 visual * (1 + 0.25 * detail / (100 + detail)), *evidence_rank[1:])
            if previous is None or evidence_rank > previous["rank"]:
                if crop is None:
                    crop = crop_face(img, face.bbox)
                evidence[slug] = {"rank": evidence_rank, "crop": crop.copy(),
                                  "frontal": quality_data.get("frontal", 0.0), "taken": st.get("sighting_frame_ts")}
        if pending_live_identity and not (stream_review and decision.status in ('unknown','ambiguous')
                                          and liveness_frame.get('state') != 'spoof'):
            return
        if source in ("secure_live_snapshot", STREAM_SOURCE) and guard is not None and not guard():
            return
        needs_proof = not local_only and (stream_access or (stream and str(slug).startswith('guest:')))
        proof_identity = st.get('stream_identity')
        proof_ready = (needs_proof and (st.get('stream_liveness') or {}).get('confirmed')
                       and proof_identity and proof_identity.status == 'recognized' and proof_identity.slug == slug
                       and slug == st.get('liveness_subject'))
        if stream and st.get('best_person') and st.get('final_decision'):
            frozen = st['final_decision']
            if proof_ready and decision.status == 'recognized' and decision.slug == frozen.slug and not st.get('access_submitted'):
                st['access1_evidence_ts'] = time.time()
                st['done'] = True
                post_gate = None
                if stream_access:
                    st['access_submitted'] = True
                    post_gate = self._submit_access1(eid, st, proof_identity, source, guard)
                current = guard is not None and guard()

                def save():
                    if current:
                        self._record_guest_candidate(eid, st, proof_identity, st.get('stream_liveness'))
                    self._write_held_records(eid, st)
                    pending = st.pop('sighting_after_proof', None)
                    if pending and self.audit:
                        sighting = access1_sightings.freeze(getattr(self, "access1", None), st, frozen,
                            pending[0], pending[1], source, getattr(self, "setup_walk_test", None))
                        if sighting is not None:
                            self._audit_later(self.audit.attach_sighting, eid, frozen.person, sighting,
                                              access1_sightings.repeats(st), _final=True)
                self._save_after_request(st, save, post_gate if st.get('held_records') else None)
            elif st.get('native_event') and decision.status == 'recognized' and decision.slug != frozen.slug:
                # 7.6.8: somebody else took this person's place, for example after their liveness
                # check failed. Until then the newcomer stood in an event that could never ask for them.
                self.stream_observations.native.replaced(st['camera'], eid)
            return
        direct_local = local_only and stream and st.get('direct_local') and st.get('native_event')
        repeat = False
        if direct_local and decision.status == "recognized_candidate":
            st.setdefault("candidate_starts", {}).setdefault(
                decision.slug, (time.perf_counter(), getattr(quality, "face_px", None)))
        if decision.status == "recognized" and direct_local:
            first = st.get("candidate_starts", {}).get(decision.slug)
            if first:
                st["first_candidate_at"], st["first_candidate_px"] = first
            visit = self.stream_observations.native.local_visit(
                st['camera'], decision.slug, eid, st['local_sample_at'])
            repeat = visit != eid
            st.update(visit_event_id=visit, recognition_occurrence='presence_update' if repeat else 'arrival')
        if decision.status == "recognized" and not repeat:
            live_capture = (source in (STREAM_SOURCE, 'stream_camera', 'continuous_camera', 'live_camera',
                                       'secure_live_snapshot', 'snapshot')
                            and not any(st.get(key) for key in ('ended', 'end_time', 'recovered', 'polled')))
            if walk is not None and live_capture and (guard is None or guard()):
                walk.record_recognition(eid, st, decision, source=source, observed_at=st.get('walk_sample_at'))
            if proof_ready:
                st['access1_evidence_ts']=time.time()
                st['access_submitted']=bool(stream_access)
            capture_emit(self, eid, st['camera'], 'recognition_complete', source=source, **_frame_key(st, source),
                         identity_score=float(decision.score), identity_margin=float(decision.margin),
                         qualifying_samples=decision.confirmations,
                         event_ended=bool(st.get('ended') or st.get('end_time')),
                         source_boundary='live_evidence' if proof_ready or source == 'secure_live_snapshot' else
                         'camera_recognition' if live_capture else 'archival_only')
            st["confirmed_monotonic"] = time.perf_counter()
            self._record_recognition_timing(eid, st, source, live_capture)
            # Access1 first: audit flush, evidence image, notifications and
            # logging follow and must not delay the access request. They share
            # its database, so hold them until the POST is on its way (bounded).
            post_gate = self._submit_access1(eid, st, proof_identity if stream else decision, source, guard) if not local_only and (not stream or (proof_ready and stream_access)) else None
        if getattr(self, "face_search", None) is not None:
            # Bound transient samples; keep JPEG/SQL work out of consensus warmup.
            st.setdefault("pending_face_samples", deque(maxlen=8)).append((emb.copy(), crop_face(img, face.bbox).copy()))
        face_px = int(min(face.bbox[2] - face.bbox[0], face.bbox[3] - face.bbox[1]))
        observation = dict(person=name, score=float(score), runner_up=runner_up,
            runner_up_score=float(runner_up_score), margin=float(decision.margin),
            ignore_score=float(ig), det_score=float(face.det_score), face_px=face_px,
            quality=float(quality.score) if quality else 0.0, source=source)
        if self.audit and decision.status != "recognized":
            self._audit_later(self.audit.observation, eid, st["attempts"], decision.status,
                              ts=time.time(), **observation)
        # 7.6.5: identity is confirmed but Access1 still needs a live sample. Writing the
        # records now would take the sample thread past the moment the person faces the door.
        hold = bool(decision.status == "recognized" and needs_proof and not proof_ready
                    and st.get('door_camera') and liveness_service is not None)
        # 7.6.11: no wait for the history queue here; final rows follow the queued ones in order and
        # the final picture is never replaced by a late provisional one (AuditStore.save_evidence).
        if decision.status == "ignored":
            self._flush_face_samples(eid, st)
            if self.audit:
                self._audit_later(self.audit.save_evidence, eid, crop_face(img, face.bbox).copy(), _final=True)
            st["best_unknown"] = None
            st["done"] = True
            st["final_decision"] = decision
            if self.ignore_learning and ig >= self.ignore_thr + 0.1 and ig - score >= self.ignore_margin:
                iid = self.gallery.add_ignore_anchor(crop_face(img, face.bbox), emb)
                if iid:
                    log.info("event %s: new auto ignore anchor %s (sim %.3f)", eid, iid, ig)
            if self.audit:
                self._audit_later(self.audit.finalize,
                    eid, "ignored", end_ts=st.get("end_time"), score=ig,
                    margin=decision.margin, confirmations=decision.confirmations, _final=True,
                )
            log.info(
                "event %s (%s): ignored after %d confirmations (sim %.3f, margin %.3f)",
                eid, st["camera"], decision.confirmations, ig, decision.margin,
            )
            return

        crop = crop_face(img, face.bbox)
        log.info(
            "event %s (%s): attempt %d/%s, %s=%s %.3f, runner-up=%s %.3f, "
            "margin %.3f, quality %.3f",
            eid, st["camera"], st["attempts"], source, "presence_update" if repeat else decision.status, name, score,
            runner_up, runner_up_score, decision.margin,
            quality.score if quality else 0.0,
        )

        if decision.status == "recognized" and local_only:
            # Local audit only. Don't seed production visits, notifications,
            # guest verification, presence, MQTT, re-identification or access.
            st.update(best_score=decision.score, best_person=decision.person, done=True,
                      final_decision=decision, notification_complete=True, best_unknown=None)
            if self.audit:
                # Snapshot immutable values for the ordered writer. The event
                # finalizer drains it before applying end times or discarding rows.
                audit = self.audit
                selected = st["best_recognized"][decision.slug]
                evidence = selected["crop"]
                attempt, ended = st["attempts"], st.get("end_time")
                visit_info = dict(occurrence=st["recognition_occurrence"],
                                  visit_event_id=st["visit_event_id"], picture_ts=selected.get("taken"),
                                  recognition_ts=time.time()) if direct_local else {}
                # 7.6.13: the picture is a job of its own; over the limit only the picture is lost.
                self._audit_later(audit.save_evidence, eid, evidence, _final=True)

                def save_local():
                    audit.observation(eid, attempt, decision.status, **observation)
                    audit.finalize(eid, "recognized", end_ts=ended,
                                   person=decision.person, score=decision.score,
                                   margin=decision.margin, confirmations=decision.confirmations, **visit_info)
                self._audit_later(save_local, _final=True)
            return

        if decision.status == "recognized":
            occurrence, visit_event_id = self.recognition_sessions.classify_visit(
                decision.person, st["camera"], st.get("start_time"), eid,
                # 7.6.6: a camera track beside an open event is the same visit, not another row.
                new_visit=bool(st.get("continuous_sighting")) and source != "stream_camera",
            )
            st["recognition_occurrence"] = occurrence
            st["visit_event_id"] = visit_event_id
            capture_emit(self, eid, st['camera'], 'recognition_visit', source=source,
                         occurrence=occurrence, new_visit=visit_event_id == eid)
            actionable = occurrence != "presence_update"
            st["best_score"], st["best_person"] = decision.score, decision.person
            st["done"] = not needs_proof or bool(proof_ready)
            st["final_decision"] = decision
            attempt = st["attempts"]

            def records_picture():
                # 7.6.12: on the records thread before the event's lock (see _save_off_thread).
                # 7.6.13: tried once. The picture is found through the event only, so letting the
                # event's pictures go frees them while these records still wait.
                st["picture_tried"] = True
                evidence = st.get("best_recognized", {}).get(decision.slug, {}).get("crop")
                if self.audit and evidence is not None:
                    self.audit.save_evidence(eid, evidence)

            def write_records():
                if not st.get("picture_tried"):
                    # Notifications and realtime alerts can trigger an immediate
                    # image fetch. Publish the chosen crop first, including updates
                    # within an existing presence session.
                    records_picture()
                self._publish_notification(eid, st, decision.status, decision.person, decision.score,
                    margin=decision.margin, confirmations=decision.confirmations)
                self._publish_recognition(eid, st, decision.person, decision.score, decision=decision)
                self._flush_face_samples(eid, st)
                if self.audit:
                    self._audit_later(self.audit.observation, eid, attempt, decision.status, **observation, _final=True)
                    if st.get("others_at_door"):
                        self._audit_later(self.audit.observation, eid, attempt, "others_at_door",
                                          score=float(st["others_at_door"]), source=source, _final=True)
                if not st.get('stream_observation') or (proof_ready and guard and guard()):
                    self._record_guest_candidate(eid, st, proof_identity if stream else decision, st.get('stream_liveness') if stream else st.get('liveness'))
                if actionable and self.reid is not None and not st.get("continuous_sighting"):
                    self.reid.seed(
                        decision.person, st["camera"], st.get("context_frame"),
                        ts=st.get("start_time"),
                    )
                if self.audit:
                    sighting = access1_sightings.freeze(getattr(self, "access1", None), st, decision,
                        candidates, person_id, source, getattr(self, "setup_walk_test", None))
                    if sighting is None and source == STREAM_SOURCE and needs_proof:
                        # Liveness for this person may confirm later in the session.
                        st["sighting_after_proof"] = (candidates, person_id)
                    self._audit_later(self.audit.finalize,
                        eid, "recognized", end_ts=st.get("end_time"),
                        person=decision.person, score=decision.score,
                        margin=decision.margin, confirmations=decision.confirmations,
                        occurrence=occurrence, visit_event_id=st.get("visit_event_id"),
                        sighting=sighting, sighting_repeat=access1_sightings.repeats(st),
                        picture_ts=st.get("best_recognized", {}).get(decision.slug, {}).get("taken"),
                        **({"recognition_ts": time.time()} if st.get("continuous_sighting") else {}),
                        _final=True,
                    )

            one_loop = bool(st.get("direct_local"))
            if hold or one_loop:
                # Written later, when the session may be over: only the camera's switch still
                # counts. The end-of-event worker finds it here too; it is written once.
                st["recognized_at"] = time.time()
                st["publication_guard"] = lambda: self.camera_enabled(st["camera"])
                st["held_records"] = write_records
                st["records_picture"] = records_picture
            if hold:
                # Written by the sample that completes the proof, or by the sampler when
                # the hold or the event ends. Recognition never depends on Access1.
                st["records_due"] = time.monotonic() + DOOR_PROOF_HOLD_SECONDS
                return

            def save():
                if one_loop:
                    self._write_held_records(eid, st)
                    return
                write_records()
            st["records_queued"] = one_loop
            self._save_after_request(st, save, post_gate)
            return

        # Keep the best review image until the event ends. A high but insufficiently
        # confirmed match is ambiguous, never silently promoted or ignored.
        prev = st.get("best_unknown")
        if prev is None or evidence_rank > prev["rank"]:
            st["best_unknown"] = {
                "rank": evidence_rank,
                "crop": crop, "emb": emb, "det_score": float(face.det_score),
                "guess": name, "guess_score": float(score), "full": img,
                "decision": st["decision"].pending_status(),
                "runner_up": runner_up, "runner_up_score": float(runner_up_score),
                "margin": float(decision.margin),
                "quality": quality_data,
            }

    def _poller(self):
        """Frigate-Ereignisse abfragen, die per MQTT nie ankommen.

        Manuell ueber die API angelegte Ereignisse sind fuer Frigate keine getrackten
        Objekte und loesen ``frigate/events`` nicht aus — eine Kamera-eigene
        Personenmeldung, die als Bruecke ein Ereignis anlegt, bliebe sonst ungenutzt.
        Sie haben keine Bounding-Box, der Snapshot ist also das Vollbild; die Erkennung
        laeuft ansonsten durch dieselbe Pipeline.
        """
        url = self.cfg["frigate"]["url"].rstrip("/")
        # Beim Start nicht die halbe Historie aufrollen.
        since = time.time() - min(self.poll_interval * 4, 300)
        while True:
            time.sleep(self.poll_interval)
            try:
                r = self.frigate.request(
                    "GET", "/api/events",
                    params={"label": "person", "has_snapshot": 1,
                            "limit": 50, "after": since - 30},
                    timeout=10,
                )
                if r.status_code != 200:
                    continue
                batch = r.json()
            except (requests.RequestException, ValueError) as e:
                log.debug("poll failed: %s", e)
                continue
            since = time.time()
            for ev in batch:
                self._polled_event(ev)

    def _polled_event(self, ev):
        """HTTP can close an existing lease while MQTT is offline. It never opens one."""
        eid, cam = ev.get('id'), ev.get('camera')
        if not eid or not ev.get('end_time') or not self.camera_enabled(cam):return
        if self.stream_observations.configured(cam):
            self.stream_observations.event(ev, 'end')
            return
        if (eid in self._polled or eid in self.events or eid in self._handled
                or (self.audit and self.audit.was_finalized(eid))):
            return
        if self.camera_profiles and self.camera_profiles.get(cam).get("recognition_mode", "event") != "event":
            return
        self._polled.append(eid)
        self._ensure_discovery(cam)
        self.events[eid] = self._new_event_state(eid, cam, start_time=ev.get("start_time") or time.time(),
                                                end_time=ev["end_time"], polled=True)
        log.info("poll: picked up completed event %s (%s)", eid, cam)
        if not self._enqueue_job(eid, "snapshot"):
            log.info("polled event %s not dispatched immediately (queue depth %s)", eid, self.queue.qsize())

    def _finalizer(self):
        """Beendete Events abschließen: Unknown ablegen, 'unbekannt' melden, aufräumen."""
        while True:
            time.sleep(5)
            self._keep_running("Finalizer", self._finalize_round)

    def _finalize_round(self):
        now = time.time()
        for cam in list(self.present.keys()):
            self._publish_presence(cam)  # abgelaufene Personen austragen -> ggf. 'niemand'
        self._finalize_events(now)
        if self.audit:
            self.audit.settle()

    def _finalize_events(self, now=None):
        now = time.time() if now is None else now
        for eid in list(self.events.keys()):
            st = self.events.get(eid)
            if st is None:
                continue
            with self._jobs_lock:
                if any((eid, kind) in self._queued_jobs for kind in ('snapshot', *CLIP_JOBS)):
                    continue
            event_lock = st["processing_lock"]
            if not event_lock.acquire(blocking=False):
                continue
            try:
                if st.get("records_queuing") or st.get("pending_overflow"):
                    continue
                expired = now - st["created"] > 600
                if expired and st.pop('stream_rearm_after', None) and not st.get('native_event'):
                    # The event may have ended outside the poller's recent-start
                    # query. The archival worker must verify its canonical end.
                    st.update(ended=True, clip_analyzed=False)
                if not (st["ended"] or expired):
                    continue
                if now - st["last_try"] < self.retry_secs + 1 and not expired:
                    continue  # letzter Versuch evtl. noch in der Queue
                if (
                    self.clip_analysis
                    and not st["done"]
                    and not st.get("best_person")
                    and not st.get("clip_analyzed")
                ):
                    if st.get("clip_queued"):
                        continue
                    try:
                        kind = 'stream_archive' if st.get('stream_observation') else 'clip'
                        if kind == 'stream_archive' and self.audit and st.get('end_time'):
                            self.audit.mark_ended(eid, st['end_time'])
                        if not self._enqueue_job(eid, kind):
                            raise queue.Full
                        st["clip_queued"] = True
                        continue
                    except queue.Full:
                        log.info("clip analysis waiting for retry or queue capacity for %s", eid)
                        continue
                if st.get("direct_local") and self.audit:
                    self._audit_flush()
                if st.get("native_event") and (self._no_face_checked(st)
                                                or st.get("seen_once") and st["best_person"] is None):
                    # 6.10.2: a FaceID wake-up that ended before any face was checked leaves no
                    # Activity entry and no picture (Frigate-woken events are unchanged).
                    # 7.6.7: nor does a face that a single check saw. Before, two checks opened the event.
                    if self.audit:
                        if not st.get("direct_local"):
                            self._audit_flush()
                        self.audit.discard_event(eid)
                    log.info("event %s: FaceID wake-up ended before a face check; not recorded", eid)
                    self.events.pop(eid, None)
                    continue
                self._write_held_records(eid, st)
                if self.audit:
                    # 7.6.11: a recognition's rows are queued (and maybe still waiting); this ended
                    # event's own rows below must follow them. The finalizer is not on the door path.
                    self._audit_flush()
                if (st.get("door_camera") and st.get("best_person") and st.get("final_decision") is not None
                        and not st.get("access_submitted") and not st.get("walk_test_only")):
                    # Recognized at a door, but Access1 was never asked: say so (it did not deny).
                    log.info("event %s (%s): %s recognized; no Access1 request, not enough live samples (%s of %s)",
                             eid, st["camera"], st["best_person"], st.get("stream_samples", 0), st.get("stream_required", 3))
                    capture_emit(self, eid, st["camera"], "access1_skipped", reason="liveness_unconfirmed",
                                 qualifying_samples=st.get("stream_samples", 0), required_samples=st.get("stream_required", 3))
                    if self.audit:
                        if not (st.get("stream_liveness") or {}).get("confirmed"):
                            self.audit.update_liveness(eid, {"state": "entry_incomplete"})
                        self.audit.observation(eid, st["attempts"], "door_request_not_sent",
                                               score=float(st["best_score"]), source=STREAM_SOURCE)
                final_status = None
                final_person = None
                final_score = 0.0
                final_margin = 0.0
                confirmations = 0
                if st["best_person"] is None and st["best_unknown"] is not None:
                    u = st["best_unknown"]
                    confirmations = sum(
                        1 for observation in st["decision"].observations
                        if observation.get("person") == u.get("guess")
                    )
                    crop, emb, full = u["crop"], u["emb"], u.get("full")
                    if (self.hires_enroll and not st.get("continuous_sighting") and not st.get("native_event")
                            and not st.get("stream_observation")):
                        # schärferes Gesicht aus der Aufnahme holen (bessere Referenz)
                        try:
                            hi = upgrade_face(self.engine, self.frigate, st["camera"],
                                              st.get("start_time"), st.get("end_time"), emb,
                                              event_id=eid)
                        except Exception:
                            hi = None
                        if hi is not None:
                            face, img = hi
                            old_w = int(u["crop"].shape[1])
                            new_w = int(face.bbox[2] - face.bbox[0])
                            if new_w > old_w:
                                crop, emb, full = crop_face(img, face.bbox), face.normed_embedding, img
                                log.info("event %s: sharper reference from the recording (%dpx instead of %dpx)",
                                         eid, new_w, old_w)
                    uid = self.gallery.save_unknown(
                        crop, emb,
                        {"camera": st["camera"], "event_id": eid,
                         "event_ts": st.get("start_time"),
                         "guess": u["guess"], "guess_score": round(u["guess_score"], 3),
                         "decision": u.get("decision", "unknown"),
                         "runner_up": u.get("runner_up"),
                         "runner_up_score": round(u.get("runner_up_score", 0.0), 3),
                         "margin": round(u.get("margin", 0.0), 3)},
                        full_bgr=full,
                    )
                    if self.audit:
                        self.audit.save_evidence(eid, crop)
                    final_status = u.get("decision", "unknown")
                    final_person = u.get("guess")
                    final_score = u["guess_score"]
                    final_margin = u.get("margin", 0.0)
                    self._publish_recognition(
                        eid, st, "unknown", u["guess_score"],
                        decision_status=final_status,
                    )
                    if self.audit:
                        self.audit.finalize(
                            eid, final_status, end_ts=st.get("end_time"),
                            person=u.get("guess"), score=u["guess_score"],
                            margin=u.get("margin", 0.0),
                            confirmations=confirmations,
                        )
                    log.info("event %s: %s face stored (%s)", eid, final_status, uid)
                elif self.audit:
                    decision = st.get("final_decision")
                    if decision is not None:
                        final_status = decision.status
                        final_person = decision.person
                        final_score = decision.score
                        final_margin = decision.margin
                        confirmations = decision.confirmations
                        self.audit.finalize(
                            eid, decision.status, end_ts=st.get("end_time"),
                            person=decision.person, score=decision.score,
                            margin=decision.margin,
                            confirmations=decision.confirmations,
                            occurrence=st.get("recognition_occurrence"),
                        )
                    elif not self.audit.was_finalized(eid):
                        liveness_state = (st.get("liveness") or {}).get("state")
                        final_status = (
                            "spoof_suspected" if liveness_state == "spoof"
                            else "liveness_unconfirmed" if st.get("liveness_blocked")
                            else "no_face"
                        )
                        self.audit.finalize(
                            eid, final_status, end_ts=st.get("end_time")
                        )
                if final_status is None:
                    decision = st.get("final_decision")
                    if decision is not None:
                        final_status = decision.status
                        final_person = decision.person
                        final_score = decision.score
                        final_margin = decision.margin
                        confirmations = decision.confirmations
                    else:
                        liveness_state = (st.get("liveness") or {}).get("state")
                        final_status = (
                            "spoof_suspected" if liveness_state == "spoof"
                            else "liveness_unconfirmed" if st.get("liveness_blocked")
                            else "no_face"
                        )
                self._post_event(
                    eid, st, final_status, final_person, final_score,
                    margin=final_margin, confirmations=confirmations,
                )
                self.events.pop(eid, None)
            finally:
                event_lock.release()
                self._flush_deferred_jobs()

    # ---------- Publish ----------

    @staticmethod
    def _no_face_checked(st: dict) -> bool:
        """True when no face sample reached identity or liveness in this event."""
        decision = st.get("decision")
        return not (st.get("done") or st.get("final_decision") is not None
                    or st.get("best_person") is not None or st.get("best_unknown") is not None
                    or getattr(decision, "observations", None) or st.get("liveness_history")
                    or st.get("liveness") or st.get("liveness_blocked"))

    def _post_event(
        self, eid: str, st: dict, status: str, person: str | None,
        score: float, *, margin: float = 0.0, confirmations: int = 0,
    ):
        """Publish one enriched final event after all frame/clip evidence is known."""
        if st.get("access_only"):
            return
        if st.get('local_only'):
            # Local history is complete. Never invoke automation, advisory or
            # person-state publishing from the end-of-event worker either.
            self._flush_face_samples(eid, st)
            return
        guard = st.get("configuration_guard")
        if guard is not None and not guard():
            return
        if st.get("post_processed"):
            return
        st["post_processed"] = True
        walk_test = getattr(self, "setup_walk_test", None)
        if walk_test is not None and hasattr(walk_test, "note_outcome"):
            walk_test.note_outcome(eid, st.get("camera"), status, score)
        self._publish_notification(eid, st, status, person, score, margin=margin, confirmations=confirmations)
        self._flush_face_samples(eid, st)
        if (self.set_sub_label and status == "recognized" and person and not st.get("continuous_sighting")
                and not st.get("native_event")):   # 6.10.0: no Frigate event to label
            try:
                self.frigate.set_sub_label(eid, person, score)
            except Exception:
                log.exception("Could not update Frigate label for event %s", eid)
        if self.body_recognition is not None and st.get("context_frame") is not None and not st.get("continuous_sighting"):
            try:
                st["body"] = self.body_recognition.predict(st["context_frame"], eid)
            except Exception as exc:
                st["body"] = {"advisory": True, "error": str(exc)[:160]}
                log.warning("event %s: advisory body path failed: %s", eid, exc)
        occurrence = st.get("recognition_occurrence")
        actionable = occurrence != "presence_update"
        probable_person, probable_score = None, 0.0
        if (
            self.reid is not None
            and not st.get("continuous_sighting")
            and status in {"unknown", "ambiguous", "no_face"}
            and st.get("context_frame") is not None
        ):
            try:
                probable_person, probable_score = self.reid.match(
                    st["camera"], st["context_frame"], ts=st.get("start_time")
                )
            except Exception:
                log.exception("event %s: appearance Re-ID failed", eid)
            if probable_person and self.audit:
                self.audit.update_context(
                    eid, probable_person=probable_person,
                    probable_score=probable_score,
                )
        link_person = person if status == "recognized" else probable_person
        scenario = None
        if actionable and self.scenario_manager is not None:
            try:
                scenario = self.scenario_manager.attach(
                    eid,
                    camera=st["camera"],
                    start_ts=float(st.get("start_time") or time.time()),
                    end_ts=float(st.get("end_time") or time.time()),
                    status=("probable_reid"
                            if probable_person and status != "recognized" else status),
                    person=link_person,
                )
            except Exception:
                log.exception("event %s: scenario attachment failed", eid)
        payload = {
            "event_id": eid,
            "camera": st["camera"],
            "start_ts": st.get("start_time"),
            "end_ts": st.get("end_time") or time.time(),
            "decision": status,
            "person": person if status == "recognized" else None,
            "score": round(float(score or 0), 4),
            "margin": round(float(margin or 0), 4),
            "confirmations": int(confirmations),
            "probable_person": probable_person,
            "probable_score": round(float(probable_score or 0), 4),
            "scenario_id": scenario["scenario_id"] if scenario else None,
            "scenario": scenario,
            "body": st.get("body"),
            "liveness": st.get("liveness"),
            "guest": st.get("guest"),
            "guest_access": st.get("guest_access"),
            "occurrence": occurrence,
            **self._others_at_door(eid, st),
        }
        if actionable and self.client and st.get("body"):
            self.client.publish(
                f"{self.prefix}/body/advisory",
                json.dumps({"event_id": eid, "camera": st["camera"], **st["body"]},
                           ensure_ascii=False),
                retain=False,
            )
        if (
            actionable and self.body_recognition is not None
            and not st.get("continuous_sighting")
            and status == "recognized" and person
            and st.get("context_frame") is not None
        ):
            try:
                self.body_recognition.add_pending(
                    eid, st["context_frame"], person, st["camera"], "confirmed-face"
                )
            except Exception:
                log.exception("event %s: could not stage body material", eid)
        if actionable and self.dispatcher is not None:
            try:
                self.dispatcher.dispatch(
                    payload, client=self.client, prefix=self.prefix,
                    webhooks=not bool(st.get("notification_payload")),
                )
            except Exception:
                log.exception("event %s: automation dispatch failed", eid)
        if actionable and self.ai_context is not None:
            try:
                self.ai_context.submit(
                    eid, st.get("context_frame"),
                    camera=st["camera"], decision=status,
                )
            except Exception:
                log.exception("event %s: AI context enqueue failed", eid)
        if status == "recognized" and person:
            self._publish_person_state(person)

    def _flush_face_samples(self, eid, st):
        service = getattr(self, "face_search", None)
        for emb, crop in st.pop("pending_face_samples", ()):
            if service is not None:
                # 7.6.11: an indexed face is a history row; it follows the event's rows in the queue.
                # 7.6.13: without its picture when too many pictures wait already.
                if self._audit_later(service.record, eid, emb, crop, _final=True) == "dropped":
                    self._audit_later(service.record, eid, emb, _final=True)

    def _publish_notification(self, eid, st, status, person, score, *, margin=0.0, confirmations=0):
        if st.get("local_only"):
            return
        guard = st.get("publication_guard") or st.get("recognition_guard")
        if guard is not None and not guard():
            st["notification_complete"] = True
            return
        if st.get("access_only") or st.get("notification_complete") or st.get("recognition_occurrence") == "presence_update":
            return
        now = time.perf_counter()
        payload = st.get("notification_payload")
        if payload is not None:
            # Retry only definite local nonacceptance, briefly while still live.
            # Never convert a reconnect or finalization into a stale automation.
            if (now - st["notification_started"] >= 2 or st["ended"]
                    or st.get("recovered") or st.get("polled")):
                st["notification_complete"] = True
                log.warning("Immediate notification expired for event %s", eid)
                return
        else:
            payload = dict(event_id=eid, camera=st["camera"], start_ts=st.get("start_time"),
                end_ts=st.get("end_time"), decision=status,
                person=person if status == "recognized" else None,
                score=round(float(score or 0), 4), margin=round(float(margin or 0), 4),
                confirmations=int(confirmations), liveness=st.get("liveness"),
                occurrence=st.get("recognition_occurrence"), decided_at=st.get("recognized_at") or time.time(),
                phase="confirmed" if status == "recognized" else "final",
                live=bool(st.get("recognized_at")) or not bool(st.get("ended") or st.get("recovered") or st.get("polled")),
                probable_person=None, probable_score=0.0, scenario_id=None, scenario=None,
                body=st.get("body"), guest=st.get("guest"), guest_access=st.get("guest_access"),
                **self._others_at_door(eid, st))
            st["notification_payload"] = payload
            st["notification_started"] = now
        st["notification_next_retry"] = now + .25
        delivery = {}
        client = None if st.get("notification_mqtt_complete") else self.client
        webhooks = not st.get("notification_webhooks")
        try:
            if self.dispatcher is not None:
                self.dispatcher.dispatch(payload, client=client, prefix=self.prefix,
                    topic="v1/recognitions", webhooks=webhooks, delivery=delivery)
            elif client:
                info = client.publish(f"{self.prefix}/v1/recognitions",
                    json.dumps({"schema_version": 1, **payload}, ensure_ascii=False), retain=False)
                rc = getattr(info, "rc", 0)
                delivery.update(mqtt=not isinstance(rc, int) or rc == 0, webhooks=True)
            else:
                delivery.update(mqtt=True, webhooks=True)
            st["notification_mqtt_complete"] = delivery.get("mqtt") is not False
            st["notification_webhooks"] = delivery.get("webhooks", True)
            st["notification_complete"] = st["notification_mqtt_complete"] and st["notification_webhooks"]
            if client and delivery.get("mqtt") is True and st.get("confirmed_monotonic") is not None:
                self.record_timing("confirmed_to_notification", time.perf_counter() - st["confirmed_monotonic"])
        except Exception:
            st["notification_complete"] = True  # uncertain acceptance is not replayable
            log.exception("Could not publish immediate recognition %s", eid)

    def _publish_recognition(
        self, eid: str, st: dict, name: str, score: float,
        decision=None, decision_status: str | None = None,
    ):
        if st.get("local_only"):
            return
        if st.get("access_only"):
            return
        guard = st.get("publication_guard") or st.get("recognition_guard")
        if guard is not None and not guard():
            return
        payload = {
            "person": name, "score": round(float(score), 3), "camera": st["camera"],
            "event_id": eid, "ts": time.time(),
            "decision": decision_status or (decision.status if decision else name),
            "liveness": st.get("liveness"),
            "occurrence": st.get("recognition_occurrence"),
            **self._others_at_door(eid, st),
        }
        if decision is not None:
            payload.update({
                "margin": round(float(decision.margin), 3),
                "confirmations": int(decision.confirmations),
                "runner_up": decision.runner_up,
                "runner_up_score": round(float(decision.runner_up_score), 3),
            })
        self._publish_notification(eid, st, payload["decision"], name, score,
            margin=decision.margin if decision else 0,
            confirmations=decision.confirmations if decision else 0)
        actionable = st.get("recognition_occurrence") != "presence_update"
        if actionable and self.client and st.get("announced") != name:
            st["announced"] = name
            try:
                self.client.publish(f"{self.prefix}/event", json.dumps(payload, ensure_ascii=False), retain=False)
            except Exception:
                log.exception("Could not publish legacy recognition %s", eid)
        alerts = getattr(self, "alerts", None)
        if alerts is not None:
            try:
                alerts.record(event_id=eid, camera=st["camera"], status=payload["decision"],
                              person=name, score=score, ts=st.get("start_time"))
            except Exception:
                log.exception("Could not record recognition alert %s", eid)
        actionable = st.get("recognition_occurrence") != "presence_update"
        if actionable:
            self.recent.appendleft(payload)
        # faceid/event genau einmal pro (Event, Person) — Score-Verbesserungen lösen keine
        # erneute Meldung aus (sonst mehrere Notifications für dieselbe Sichtung)
        self.present.setdefault(st["camera"], {})[name] = time.time()
        self._publish_presence(st["camera"], last=payload)

    def _publish_presence(self, cam: str, last: dict | None = None):
        """Sensor-State = alle im Fenster gesehenen Personen ('Christian, Juli' / 'niemand')."""
        now = time.time()
        pres = self.present.setdefault(cam, {})
        for n, ts in list(pres.items()):
            if now - ts > self.presence_window:
                pres.pop(n)
        names = [n for n, _ in sorted(pres.items(), key=lambda kv: -kv[1])]
        if names == self._last_presence.get(cam) and last is None:
            return  # nichts geändert -> retained Topic nicht neu beschreiben
        self._last_presence[cam] = names
        if self.client:
            attrs = {"persons": names, "window_s": self.presence_window, "ts": now}
            if last:
                attrs["last"] = last
            self.client.publish(f"{self.prefix}/{cam}/person", ", ".join(names) or "nobody", retain=True)
            self.client.publish(f"{self.prefix}/{cam}/attributes", json.dumps(attrs, ensure_ascii=False), retain=True)
        self._refresh_person_presence()

    def _person_slug(self, name: str):
        for slug, person in self.gallery.persons().items():
            if person.get("name") == name:
                return slug
        return None

    def _publish_person_discovery(self, slug: str, name: str):
        if not self.client:
            return
        device = {
            "identifiers": [f"{self.prefix}_person_{slug}"],
            "name": name,
            "manufacturer": "FaceID",
            "model": "Recognized person",
            "via_device": self.prefix,
        }
        common = {
            "availability_topic": f"{self.prefix}/status",
            "device": device,
        }
        entities = [
            ("sensor", "last_location", {
                **common,
                "name": "מיקום אחרון",
                "unique_id": f"{self.prefix}_{slug}_last_location",
                "object_id": f"{self.prefix}_{slug}_last_location",
                "state_topic": f"{self.prefix}/person/{slug}/location",
                "json_attributes_topic": f"{self.prefix}/person/{slug}/attributes",
                "icon": "mdi:map-marker-account",
            }),
            ("sensor", "last_seen", {
                **common,
                "name": "נראה לאחרונה",
                "unique_id": f"{self.prefix}_{slug}_last_seen",
                "object_id": f"{self.prefix}_{slug}_last_seen",
                "state_topic": f"{self.prefix}/person/{slug}/last_seen",
                "device_class": "timestamp",
                "icon": "mdi:clock-outline",
            }),
            ("binary_sensor", "presence", {
                **common,
                "name": "נראה לאחרונה",
                "unique_id": f"{self.prefix}_{slug}_presence",
                "object_id": f"{self.prefix}_{slug}_presence",
                "state_topic": f"{self.prefix}/person/{slug}/presence",
                "payload_on": "ON",
                "payload_off": "OFF",
                "device_class": "presence",
            }),
            ("sensor", "today", {
                **common,
                "name": "הופעות היום",
                "unique_id": f"{self.prefix}_{slug}_today",
                "object_id": f"{self.prefix}_{slug}_today",
                "state_topic": f"{self.prefix}/person/{slug}/today",
                "icon": "mdi:counter",
            }),
            ("sensor", "average_confidence", {
                **common,
                "name": "ביטחון ממוצע",
                "unique_id": f"{self.prefix}_{slug}_average_confidence",
                "object_id": f"{self.prefix}_{slug}_average_confidence",
                "state_topic": f"{self.prefix}/person/{slug}/average_confidence",
                "unit_of_measurement": "%",
                "icon": "mdi:gauge",
            }),
            ("sensor", "appearances", {
                **common,
                "name": "סך הופעות",
                "unique_id": f"{self.prefix}_{slug}_appearances",
                "object_id": f"{self.prefix}_{slug}_appearances",
                "state_topic": f"{self.prefix}/person/{slug}/appearances",
                "icon": "mdi:account-eye",
            }),
            ("sensor", "visits_30_days", {
                **common,
                "name": "ביקורים ב־30 ימים",
                "unique_id": f"{self.prefix}_{slug}_visits_30_days",
                "object_id": f"{self.prefix}_{slug}_visits_30_days",
                "state_topic": f"{self.prefix}/person/{slug}/visits_30_days",
                "icon": "mdi:door-open",
            }),
        ]
        for component, key, config in entities:
            self.client.publish(
                f"homeassistant/{component}/{self.prefix}_{slug}_{key}/config",
                json.dumps(config, ensure_ascii=False),
                retain=True,
            )

    def _publish_person_state(self, name: str):
        if not self.client:
            return
        slug = self._person_slug(name)
        if not slug:
            return
        self._publish_person_discovery(slug, name)
        stats = (
            self.audit.person_statistics().get(name, {}) if self.audit else {}
        )
        visit_stats = (
            self.visits.person_statistics(name)
            if getattr(self, "visits", None) else {}
        )
        active_cameras = sorted(
            camera for camera, people in self.present.items() if name in people
        )
        present = bool(active_cameras)
        last_camera = stats.get("last_camera") or (
            active_cameras[0] if active_cameras else "not seen yet"
        )
        attributes = {
            "person": name,
            "last_seen": stats.get("last_seen"),
            "last_camera": stats.get("last_camera"),
            "last_score": round(float(stats.get("last_score", 0)), 3),
            "average_score": round(float(stats.get("avg_score", 0)), 3),
            "appearances": int(stats.get("appearances", 0)),
            "appearances_today": int(stats.get("today", 0)),
            "appearances_7_days": int(stats.get("last_7_days", 0)),
            "appearances_30_days": int(stats.get("last_30_days", 0)),
            "most_seen_camera": stats.get("top_camera"),
            "camera_breakdown": stats.get("cameras", []),
            "active_cameras": active_cameras,
            "presence_window_seconds": self.presence_window,
            "visits_30_days": int(visit_stats.get("visits", 0)),
            "confirmed_arrivals_30_days": int(
                visit_stats.get("confirmed_arrivals", 0)
            ),
            "confirmed_departures_30_days": int(
                visit_stats.get("confirmed_departures", 0)
            ),
            "average_visit_duration_seconds": visit_stats.get(
                "average_duration_seconds"
            ),
            "common_arrival_hour": visit_stats.get("common_arrival_hour"),
        }
        self.client.publish(
            f"{self.prefix}/person/{slug}/location", last_camera, retain=True
        )
        if stats.get("last_seen"):
            last_seen = time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(stats["last_seen"]))
            )
            self.client.publish(
                f"{self.prefix}/person/{slug}/last_seen", last_seen, retain=True
            )
        self.client.publish(
            f"{self.prefix}/person/{slug}/attributes",
            json.dumps(attributes, ensure_ascii=False),
            retain=True,
        )
        self.client.publish(
            f"{self.prefix}/person/{slug}/presence",
            "ON" if present else "OFF",
            retain=True,
        )
        self.client.publish(
            f"{self.prefix}/person/{slug}/today",
            str(attributes["appearances_today"]),
            retain=True,
        )
        self.client.publish(
            f"{self.prefix}/person/{slug}/average_confidence",
            str(round(attributes["average_score"] * 100, 1)),
            retain=True,
        )
        self.client.publish(
            f"{self.prefix}/person/{slug}/appearances",
            str(attributes["appearances"]),
            retain=True,
        )
        self.client.publish(
            f"{self.prefix}/person/{slug}/visits_30_days",
            str(attributes["visits_30_days"]),
            retain=True,
        )
        self._person_presence_state[name] = present

    def _refresh_person_presence(self):
        if not self.client:
            return
        for person in self.gallery.persons().values():
            name = person.get("name")
            present = any(name in people for people in self.present.values())
            if self._person_presence_state.get(name) != present:
                self._publish_person_state(name)

    def _frigate_cameras(self) -> set:
        """Kameranamen von Frigate holen — fuer den Fall, dass keine konfiguriert sind."""
        try:
            r = self.frigate.request("GET", "/api/config", timeout=8)
            if r.status_code == 200:
                return set((r.json().get("cameras") or {}).keys())
        except (requests.RequestException, ValueError) as e:
            log.warning("could not fetch the camera list from Frigate (%s) — sensors will appear once the first person is seen", e)
        return set()

    def _ensure_discovery(self, cam: str):
        """Sensor fuer eine Kamera anlegen, falls noch nicht geschehen."""
        if not cam or cam in self._announced:
            return
        self._announced.add(cam)
        self._publish_discovery([cam])

    def _publish_discovery(self, only: list | None = None):
        """HA MQTT-Discovery: ein Sensor je Kamera (zuletzt erkannte Person).

        Eine leere ``cameras``-Liste bedeutet "alle Kameras verarbeiten" — frueher
        entstanden dann gar keine Sensoren, weil hier ueber eine leere Menge gelaufen
        wurde. Ohne Konfiguration fragen wir deshalb Frigate; klappt auch das nicht,
        legt ``_ensure_discovery`` den Sensor an, sobald die Kamera das erste Mal
        auftaucht."""
        if only is not None:
            cams = set(only)
        else:
            cams = (self.cameras
                    or set(self.cfg["faceid"].get("discovery_cameras") or [])
                    or self._frigate_cameras())
            self._announced |= cams
            log.info("MQTT discovery: announced %d sensor(s)%s", len(cams),
                     "" if cams else " — cameras unknown, they follow on first recognition")
        device = {"identifiers": [self.prefix], "name": self.prefix.replace("-", " ").title() if self.prefix != "faceid" else "FaceID",
                  "manufacturer": "Eigenbau", "model": "InsightFace/ArcFace"}
        event_conf = {
            "name": "Recognition event",
            "unique_id": f"{self.prefix}_recognition_event",
            "object_id": f"{self.prefix}_recognition_event",
            "state_topic": f"{self.prefix}/v1/recognitions",
            "event_types": ["recognized", "unknown", "ambiguous", "no_face", "ignored", "spoof_suspected", "liveness_unconfirmed"],
            "value_template": "{{ value_json.decision }}",
            "json_attributes_topic": f"{self.prefix}/v1/recognitions",
            "availability_topic": f"{self.prefix}/status",
            "icon": "mdi:face-recognition",
            "device": device,
        }
        self.client.publish(
            f"homeassistant/event/{self.prefix}_recognition_event/config",
            json.dumps(event_conf, ensure_ascii=False), retain=True,
        )
        body_conf = {
            "name": "Body evidence (advisory)",
            "unique_id": f"{self.prefix}_body_advisory",
            "object_id": f"{self.prefix}_body_advisory",
            "state_topic": f"{self.prefix}/body/advisory",
            "value_template": "{{ value_json.person or value_json.candidate or 'none' }}",
            "json_attributes_topic": f"{self.prefix}/body/advisory",
            "availability_topic": f"{self.prefix}/status",
            "icon": "mdi:account-search-outline",
            "entity_category": "diagnostic",
            "device": device,
        }
        self.client.publish(
            f"homeassistant/sensor/{self.prefix}_body_advisory/config",
            json.dumps(body_conf, ensure_ascii=False), retain=True,
        )
        for cam in cams:
            conf = {
                "name": cam,  # HA stellt den Gerätenamen "FaceID" voran
                "unique_id": f"{self.prefix}_{cam}",
                "object_id": f"{self.prefix}_{cam}",
                "state_topic": f"{self.prefix}/{cam}/person",
                "json_attributes_topic": f"{self.prefix}/{cam}/attributes",
                "availability_topic": f"{self.prefix}/status",
                "icon": "mdi:face-recognition",
                "device": device,
            }
            self.client.publish(f"homeassistant/sensor/{self.prefix}_{cam}/config",
                                json.dumps(conf, ensure_ascii=False), retain=True)
            for decision in ("recognized", "unknown", "ambiguous", "no_face"):
                trigger = {
                    "automation_type": "trigger",
                    "topic": f"{self.prefix}/v1/recognitions",
                    "type": decision,
                    "subtype": cam,
                    "payload": decision,
                    "value_template": "{{ value_json.decision if value_json.camera == " + json.dumps(cam, ensure_ascii=False) + " else '' }}",
                    "device": device,
                }
                self.client.publish(
                    f"homeassistant/device_automation/{self.prefix}_{cam}_{decision}/config",
                    json.dumps(trigger, ensure_ascii=False),
                    retain=True,
                )
            # frischen Anwesenheits-Stand publizieren (räumt auch stale retained States nach Neustart auf)
            self._last_presence.pop(cam, None)
            self.present.setdefault(cam, {})
            self._publish_presence(cam)
        for slug, person in self.gallery.persons().items():
            self._publish_person_discovery(slug, person["name"])
            self._publish_person_state(person["name"])
