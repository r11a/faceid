"""Event-associated local-network observations; no capture-time claim.

Only the existing EventProcessor confirmation and Access1 submission paths may
authorize access. This manager owns acquisition, association and expiry proofs.
"""
from collections import deque
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
import hashlib
import math
import logging
_LOGGER=logging.getLogger(__name__)
import re
import sqlite3
import threading
import time
from uuid import uuid4

import numpy as np
import cv2

from .frigate_api import fetch_anchor, TRANSIENT_ANCHOR
from . import access1_sightings, event_sources
from .decision import DecisionAccumulator
from .engine import crop_face
from .face_tracks import FaceTracker
from .liveness import LivenessDetector
from .timing import stage as timing_stage
from .quality import measure_face_quality, picture_rank
from .subject_association import (ANCHOR_PITCH_LIMITS, ANCHOR_MIN_FRONTAL, anchor_grade,
                                  local_frame_grade, single_anchor, usable_faces, mutual_assignments,
                                  overlapping_indices)
from .recognition_capture import active as capture_active, emit as capture_emit, preview as capture_preview
from .resources import camera_tag as resource_camera_tag

SOURCE = 'bounded_local_stream'
ANCHOR_REFRESH_LIMIT = 3        # replacement crops fetched per event
ANCHOR_REFRESH_INTERVAL = 0.75  # seconds between anchor fetches
ANCHOR_MISS_LIMIT = 2           # consecutive unmatched frames before a refresh
ANCHOR_FACE_RETRIES = 4         # rejected crops before slower retries, not event termination
ANCHOR_FACE_BACKOFF = 2.0       # keep waiting within the original observation deadline
ANCHOR_TRANSIENT_RETRIES = 8    # fetches while Frigate's event is not stored yet
ANCHOR_TRANSIENT_INTERVAL = 0.3 # seconds; the MQTT event precedes the database row
BOX_MAX_AGE = 2.0               # seconds between Frigate's person box and the stream frame
BOX_MARGIN = 0.15               # box growth per side for detect/stream timing differences
# 7.6.6: the live proof was gone before the Access1 request left; the person may ask again.
UNSENT_REASONS = {'session_inactive', 'observation_expired', 'evidence_expired', 'stream_not_ready',
                  'stream_association_changed', 'liveness_unconfirmed',
                  # 7.6.13: FaceID or the connection was not ready; nothing reached a door.
                  'request_journal_unavailable', 'database_busy', 'door_list_unconfirmed', 'camera_reassigned',
                  'access1_credentials_invalid', 'access1_connector_changed', 'access1_answer_invalid',
                  'access1_refused', 'access1_update_required', 'access1_requests_disabled',
                  'door_pool_outdated', 'camera_settings_unreadable', 'restart_required'}
HISTORY_WAIT_SECONDS = 10.0     # a Frigate event the history cannot answer for is asked again this long


_NO_ANCHOR = np.zeros(1, np.float32)


_frigate_box = event_sources.frigate_box   # S3: moved to event_sources unchanged


def _face_fields(face, qualities):
    """Capture-only geometry of the face an anchor was compared with."""
    try:
        x1, y1, x2, y2 = (float(v) for v in face.bbox)
        fields = {'bbox_x1': x1, 'bbox_y1': y1, 'bbox_x2': x2, 'bbox_y2': y2,
                  'det_score': float(getattr(face, 'det_score', 0.0))}
        quality = qualities.get(id(face))
        for name in ('face_px', 'sharpness', 'frontal', 'pitch'):
            if getattr(quality, name, None) is not None:
                fields[name] = getattr(quality, name)
        return fields
    except (TypeError, ValueError):
        return {}


class _FramePad:
    """One CPU computation, scoped to a single call of _associate, never evidence by itself."""

    def __init__(self, session, record, face, service):
        self.image, self.face, self.service = record['image'], face, service
        self.bbox = tuple(face.bbox)
        self.threshold = service.threshold
        self.key = (record['generation'], record['sequence'])
        self.decision = session['st']['decision']
        self.track = session['track']
        self.token = session['token']
        self.future = None

    def take(self, st, image, face, service):
        future, self.future = self.future, None
        proof = st.get('stream_proof') or {}
        if (future is None or service is not self.service or image is not self.image
                or face is not self.face or tuple(face.bbox) != self.bbox
                or st.get('frame_key') != self.key or proof.get('generation') != self.key[0]
                or proof.get('session') != self.token or proof.get('track') != self.track
                or st.get('decision') is not self.decision or not service.enabled
                or service.threshold != self.threshold):
            return None
        try:
            return future.result()
        except Exception:
            _LOGGER.warning('Entry liveness calculation unavailable', exc_info=True)
            return {'state':'unavailable','live':None,'score':None}


class StreamObservations:
    def __init__(self, processor):
        self.processor = processor
        # S3: video and association inputs, and the sources that wake this observer.
        self.media = event_sources.FrigateMedia(processor)
        self.sources = {event_sources.FRIGATE: event_sources.FrigateMqttSource(self)}
        # S4: FaceID's own wake-up; its cameras read video through the native source's reader.
        from .native_source import NativeSource
        self.native = NativeSource(self, processor)
        self.sources[event_sources.NATIVE] = self.native
        self.native_media = event_sources.NativeMedia(processor, self.native)
        self.lock = threading.RLock()
        # 7.6.12: one start lock per camera. One shared lock let a slow history lookup for one
        # camera hold up every other camera's wake-up (Codex review of 7.6.11).
        self._camera_locks = {}
        self._camera_locks_lock = threading.Lock()
        self.executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='faceid-observe')
        self._pad_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='faceid-entry-pad')
        self._pad_slot = threading.BoundedSemaphore(1)
        self.sessions = {}
        self.online = True
        self.completed = deque(maxlen=64)
        self.seen = deque(maxlen=1000)
        self.history_unanswered = 0     # 7.6.11: wake-ups decided while the history was busy
        self._history_warned = None
        self.unanswered = {}            # 7.6.13: Frigate event -> its latest message, asked again off the queue
        self.pending = set()
        self.next_start = {}
        self.trackers = {}
        self.camera_sightings = {}
        self.previews = {}
        self.anchor_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='faceid-anchor')
        self.anchor_pending = {}
        self.preview_viewer = None
        self.preview_until = 0
        self.preview_frames = {}
        self.last_images = {}
        self.counters = {'frames_admitted':0, 'duplicate_sequences_skipped':0,
                         'duplicate_images_skipped':0, 'preview_encodes':0,
                         'anchor_capacity_waits':0}


    def media_for(self, camera):
        """S4: native-woken cameras use the native source's reader; all others Frigate's media."""
        profiles = self.processor.camera_profiles
        profile = profiles.get(camera) if profiles else {}
        return (self.native_media if event_sources.camera_source(profile) == event_sources.NATIVE
                else self.media)

    def configured(self, camera):
        profiles = self.processor.camera_profiles
        return bool(profiles and profiles.get(camera).get('observation_source','snapshots') != 'snapshots')

    def note(self, session, stage, reason=None):
        with self.lock:
            item = {'stage':stage, 'elapsed_ms':round((time.monotonic()-session['started'])*1000,1)}
            if reason:item['reason']=reason
            session['timeline'].append(item)
            session['reason'] = reason or stage
            capture_emit(self.processor,session['eid'],session['camera'],'stream_'+stage,
                         reason=reason or stage,source=session['profile']['observation_source'],
                         elapsed_ms=item['elapsed_ms'], active_backend=session.get('active_backend'),
                         native_device=session.get('native_device'),
                         qualifying_samples=session['st'].get('stream_samples',0))
            if stage in ('trigger_received','association_anchor_ready','recognition_complete','finished'):
                _LOGGER.info('Stream observation event=%s stage=%s reason=%s elapsed_ms=%s',session['eid'],stage,reason or 'none',item['elapsed_ms'])

    def public(self, session):
        st = session['st']
        return {'event_id':session['eid'], 'camera':session['camera'], 'source':session['profile']['observation_source'],
                'trust_policy':'explicit_local_network', 'capture_freshness_proven':False,
                'state':session['state'], 'reason':session['reason'], 'timeline':list(session['timeline']),
                'active_backend':session.get('active_backend'), 'native_device':session.get('native_device'),
                'samples':session['st'].get('stream_samples',0),
                'identity_state': ('recognized' if st.get('best_person') else
                                   (st.get('best_unknown') or {}).get('decision', 'pending')),
                'identity_required_samples': self.processor.min_confirmations,
                'access_submitted': bool(st.get('access_submitted')),
                'reader':session['reader'].report() if hasattr(session.get('reader'),'report') else None,
                'required_samples':session['st'].get('stream_required',3)}

    def report(self):
        with self.lock:
            return {'active':[self.public(s) for s in self.sessions.values()], 'recent':list(self.completed), 'resources':dict(self.counters),
                    'anchor_fetches_in_flight':sum(not f.done() for f in self.anchor_pending.values())}

    def finish(self, session, reason):
        with self.lock:
            if self.sessions.get(session['eid']) is not session:return
            # A single terminal input remains available even without a viewer.
            image = self.last_images.get(session['camera'])
            if image is not None and not session['st'].get('done'):
                self.retain_preview(session,image,'live',force=True)
            session.pop('early_candidate', None)
            future = session.get('anchor_future')
            if future is not None:future.cancel()
            self.note(session,'finished',reason)
            session['state']='finished'
            st = session['st']
            if reason in ('observation_expired', 'evidence_expired', 'transport_disconnected', 'frigate_offline',
                          'inference_backend_changed') and not st.get('done'):
                # A later source update must start a new lease with all-new proof.
                if reason in ('observation_expired', 'evidence_expired'):
                    expired_at = min(session['deadline'], st.get('stream_deadline', float('inf')))
                    st['stream_rearm_after'] = min(time.time(), session['wall_started'] + (expired_at - session['started']))
                else:
                    st['stream_rearm_after'] = time.time()
            else:
                st['ended'] = True
                st['end_time'] = st.get('end_time') or time.time()
            if reason == 'event_ended' and session['source'] == event_sources.FRIGATE:
                st['clip_analyzed'] = False
            if reason == 'observation_expired':
                st['window_expired'] = True
            st['stream_proof'] = None
            st.pop('recognition_guard', None)
            self.completed.append(self.public(session))
            self.sessions.pop(session['eid'],None)
            camera=session['camera']
            if not any(s['camera']==camera for s in self.sessions.values()):
                self.media_for(camera).release(camera)
                self.trackers.pop(camera,None)
                self._retire_sightings(camera)
                self.next_start.pop(camera,None)
                self.last_images.pop(camera,None)
                self.preview_frames.pop(camera,None)
        note_session=getattr(getattr(self.processor,'setup_walk_test',None),'note_session',None)
        if note_session:
            note_session(session['eid'],session['camera'],reason,list(session['timeline']),
                         samples=st.get('stream_samples',0),required=st.get('stream_required',3),
                         native=session.get('source')==event_sources.NATIVE)

    def cancel_all(self, reason='transport_disconnected'):
        """MQTT or Frigate went away: end Frigate-woken sessions. Native sessions do not
        depend on either; their source ends them when its own stream fails (S4)."""
        self.unanswered.clear()
        with self.lock: sessions=[s for s in self.sessions.values() if s.get('source')!=event_sources.NATIVE]
        for session in sessions:self.finish(session,reason)

    def set_online(self, online):
        self.online=bool(online)
        if not self.online:self.cancel_all('transport_disconnected')

    def event(self, after, kind, retained=False):
        """A Frigate event (the MQTT path and existing callers)."""
        self.sources[event_sources.FRIGATE].deliver(after, kind, retained)

    def camera_lock(self, camera):
        with self._camera_locks_lock:
            lock = self._camera_locks.get(camera)
            if lock is None:
                lock = self._camera_locks[camera] = threading.RLock()
            return lock

    def sighting(self, sight):
        # Serialize source delivery without holding the sampling/session lock
        # across history I/O. In particular, an end cannot overtake its start.
        # 7.6.12: per camera; an event belongs to one camera, so its order is kept.
        queued = time.perf_counter() if sight.get('local_arrival') is not None else None
        with self.camera_lock(sight.get('camera')):
            if queued is not None:
                self._history_timing(sight['id'], 'native_start_lock', queued)
            return self._sighting(sight)

    def _history_timing(self, eid, stage, started):
        elapsed = time.perf_counter() - started
        self.processor.record_timing(stage, elapsed)
        if getattr(self.processor, 'timing_diagnostics', False) is True:
            _LOGGER.info('Local history event=%s stage=%s elapsed_ms=%.1f', eid, stage, elapsed*1000)

    def _was_finalized(self, sight, eid):
        start = time.perf_counter()
        audit = self.processor.audit
        local = sight.get('source') == event_sources.NATIVE and sight.get('local_arrival') is not None
        # 7.6.12: every source reads the committed history without the writer's lock, a FaceID
        # wake-up for at most a quarter second. 7.6.13: a Frigate message never waits: they all
        # share one queue. None when the history cannot answer; the event is asked again then.
        lookup = getattr(type(audit), 'local_was_finalized', None)
        try:
            result = (lookup(audit, eid, timeout=0.25 if local else 0) if lookup
                      else audit.was_finalized(eid))
        except sqlite3.Error:
            # 7.6.11: the history cannot answer (17 Dec 2026: locked for two minutes, ten people
            # were never checked). A wake-up this run made from a picture taken after start-up
            # is new: no earlier run can have its ID. Anything else is skipped, never replayed.
            fresh = (local and sight.get('kind') == 'new' and sight.get('fresh') is True
                     and eid not in self.seen and eid not in self.processor._handled)
            self.history_unanswered += 1
            now = time.monotonic()
            if self._history_warned is None or now - self._history_warned >= 60:
                self._history_warned = now
                _LOGGER.warning('History busy: %s wake-ups decided without it so far (event %s %s)',
                                self.history_unanswered, eid, 'checked as new' if fresh else
                                'skipped' if sight.get('source') == event_sources.NATIVE else 'asked again')
            capture_emit(self.processor, eid, sight.get('camera'), 'history_unanswered',
                         result='new' if fresh else 'skipped' if sight.get('source') == event_sources.NATIVE else 'waiting')
            result = False if fresh else True if sight.get('source') == event_sources.NATIVE else None
        if local:
            self._history_timing(eid, 'native_history_lookup', start)
        return result if result is None else result is True

    def _ask_again(self, eid, sight):
        """7.6.13: one more look, off the message queue, for an event the history could not answer
        for. Until it answers the event is not started: a failed read never makes it new."""
        with self.camera_lock(sight.get('camera')):
            if self.unanswered.get(eid) is sight:      # no newer message, not ended, not offline
                self._sighting(sight)

    def _sighting(self, sight):
        """S3 entry point: one normalized trigger record from any event source."""
        camera,eid,kind=sight['camera'],sight['id'],sight['kind']
        if not self.online and sight['source']!=event_sources.NATIVE and not (kind=='end' and sight['ended']):
            capture_emit(self.processor,eid,camera,'stream_route',result='skipped',reason='transport_disconnected');return
        if not isinstance(eid,str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,200}',eid):
            capture_emit(self.processor,None,camera,'stream_route',result='skipped',reason='invalid_event_id');return
        self.unanswered.pop(eid, None)
        with self.lock:session=self.sessions.get(eid)
        if session:
            if camera!=session['camera'] or sight['source']!=session['source']:
                capture_emit(self.processor,eid,camera,'stream_route',result='skipped',reason='event_camera_changed');return
            if sight['retained']:
                return
            if sight['label'] != 'person' or sight['false_positive']:
                self.finish(session, 'subject_withdrawn')
                return
            if kind=='end' or sight['ended']:
                if sight.get('end_time'): session['st']['end_time'] = sight['end_time']
                self.finish(session,sight.get('reason') or 'event_ended')
            elif kind == 'update' and (reason := self.valid(session)) in ('observation_expired', 'evidence_expired'):
                self.finish(session, reason)
                # The same fresh source update can open a new lease below. A FaceID wake-up
                # camera stays in its own loop: the picture of this check is the first sample.
                session = None
                sight = {**sight, 'local_arrival': sight.get('arrival')}
            else:
                if (kind == 'update' and sight.get('restart_evidence') and session.get('direct_local')
                        and not session['st'].get('done')):
                    # The serialized watcher updates the box before dispatching
                    # the next sample. Reset even if that sample fails admission.
                    self.reset(session, 'approach_scale_changed')
                self._store_box(session, sight)
                if not session.get('direct_local'):   # there every check moves the box
                    capture_emit(self.processor,eid,camera,'stream_route',result='existing',reason='session_already_active')
            if session:return
        retained=sight['retained']
        old = self.processor.events.get(eid)
        waiting = old and old.get('stream_rearm_after') and old['camera'] == camera and old.get('event_source') == sight['source']
        if (waiting and old.get('window_expired') and not old.get('long_event_noted')
                and kind == 'update' and not retained and not sight['ended']
                and not sight['false_positive'] and sight['label'] == 'person'):
            old['long_event_noted'] = True
            walk = getattr(self.processor, 'setup_walk_test', None)
            if walk is not None:
                walk.note_long_event(eid, camera)
        if waiting and not retained and (kind == 'end' or sight['ended'] or sight['false_positive']):
            with self.lock:
                if self.processor.events.get(eid) is old:
                    old.update(ended=True, end_time=sight.get('end_time') or time.time(), clip_analyzed=bool(
                        sight['false_positive'] or sight['source'] != event_sources.FRIGATE))
                    old.pop('stream_rearm_after', None)
            return
        observed = (sight.get('box') or {}).get('frame_time') or sight.get('frame_time')
        # A recognition still waiting to be saved belongs to the old state (7.6.5).
        rearm = (waiting and not old['ended'] and not old.get('access_submitted')
                 and not old.get('held_records') and kind == 'update'
                 and type(observed) in (float, int) and old['stream_rearm_after'] <= observed <= time.time()
                 and time.time() - observed <= BOX_MAX_AGE)
        archive_end = kind == 'end' and sight['source'] == event_sources.FRIGATE and not old
        if retained or (not archive_end and (kind not in ('new','update') or sight['ended'])) or sight['false_positive']:
            reason=('retained_event' if retained else 'event_ended' if kind=='end' or sight['ended']
                    else 'false_positive' if sight['false_positive'] else 'unsupported_event_type')
            capture_emit(self.processor,eid,camera,'stream_route',result='skipped',reason=reason)
            return
        if sight['label']!='person' or (not rearm and (eid in self.seen or eid in self.processor._handled)):
            capture_emit(self.processor,eid,camera,'stream_route',result='skipped',
                         reason='not_person_event' if sight['label']!='person' else 'already_handled');return
        # 7.6.12: the camera and its source are checked before the history is read.
        if not self.processor.camera_enabled(camera):
            capture_emit(self.processor,eid,camera,'stream_route',result='skipped',reason='camera_disabled');return
        profile,direct,revision=self.processor.camera_profiles.observation_config(camera)
        if profile.get('observation_source','snapshots')=='snapshots':
            capture_emit(self.processor,eid,camera,'stream_route',result='skipped',reason='snapshot_source_configured',source='snapshots');return
        if event_sources.camera_source(profile)!=sight['source']:
            capture_emit(self.processor,eid,camera,'stream_route',result='skipped',reason='other_event_source',
                         event_source=sight['source']);return
        known = not rearm and self.processor.audit and self._was_finalized(sight, eid)
        if known is None and not rearm and self.processor.audit:
            until = sight.get('history_until') or time.monotonic() + HISTORY_WAIT_SECONDS
            if time.monotonic() < until and len(self.unanswered) < 64:
                self.unanswered[eid] = {**sight, 'history_until': until, 'asking': False}
            else:
                capture_emit(self.processor,eid,camera,'stream_route',result='skipped',reason='history_unanswered')
            return
        if known:
            capture_emit(self.processor,eid,camera,'stream_route',result='skipped',reason='already_handled');return
        path_camera = access1_sightings.camera_at_observation(getattr(self.processor, 'access1', None), camera)
        # Pair clocks before history I/O so its duration consumes the lease.
        wall_started=time.time();start=time.monotonic()
        arrival = sight.get('local_arrival')
        # 7.6.7: for every FaceID wake-up camera, not only local-only ones.
        direct_local = (sight['source'] == event_sources.NATIVE
                        and type(arrival) in (int, float) and 0 <= start - arrival <= 1)
        if arrival is not None and not direct_local and sight['source'] == event_sources.NATIVE:
            # A delayed local start must never enter the periodic sample path.
            capture_emit(self.processor, eid, camera, 'stream_route', result='skipped', reason='stale_local_trigger')
            return
        # The exact native trigger frame starts the session and is its first sample.
        # Include its detector time in latency, never backdate an access session.
        trigger_age = start - arrival if direct_local else 0.0
        if direct_local:
            start = arrival
            wall_started -= trigger_age
        st=self.processor._new_event_state(eid,camera,start_time=sight['start_time'],sighting_camera_id=path_camera,record=False,
            local_only=profile.get("liveness_mode") == "local_only",
            stream_observation=True, clip_analyzed=not archive_end, event_source=sight['source'],
            mqtt_received_monotonic=time.perf_counter()-trigger_age)
        if archive_end:
            st['end_time']=sight.get('end_time') or time.time()
            st['ended']=True
        if rearm:
            if self.processor.events.get(eid) is not old or old['ended']:return
            st['start_time'] = old['start_time']
            for key in ('best_unknown','best_person','best_score','final_decision','recognition_occurrence',
                        'notification_complete','announced','walk_test_only','visit_event_id','long_event_noted',
                        'door_camera'):
                if key in old:st[key]=old[key]
        st['assignment'] = self.assignment(camera)
        if direct_local:
            st['direct_local'] = True
            # Relative offsets use the same monotonic timeline as the trigger.
            # The earlier sighting does not backdate the session or its evidence.
            first = sight.get('first_detection')
            if type(first) in (float, int) and 0 <= first <= arrival:
                st['detection_lead'] = arrival - first
        self._record_start(eid,camera,st)
        if rearm and self.processor.audit:
            # Somebody, or a poster, can stay in view all day: keep the newest details of the event.
            self.processor._audit_later(self.processor.audit.trim_observations, eid, _key=('trim', eid))
        with self.lock:
            if eid in self.sessions or (not rearm and eid in self.seen):
                capture_emit(self.processor,eid,camera,'stream_route',result='skipped',reason='already_handled');return
            if archive_end:
                self.seen.append(eid)
                self.processor._handled.append(eid)
                self.processor.events[eid] = st
                return
            if sight['source']==event_sources.NATIVE:st['native_event']=True   # no Frigate event behind it
            st['stream_required']=max(3,self.processor.min_confirmations,
                                      getattr(getattr(self.processor,'liveness',None),'required_frames',3))
            session={'eid':eid,'camera':camera,'direct_local':direct_local,'source':sight['source'],'profile':profile,'revision':revision,'started':start,
                     'wall_started':wall_started,'deadline':start+30,'state':'observing','reason':'trigger_received',
                     'timeline':deque(maxlen=128),'st':st,'reader':None,'generation':None,'sequence':None,
                     'anchor':None,'anchor_attempts':0,'track':None,'hashes':set(),'token':uuid4().hex}
            engine = self.processor.engine
            session['backend_generation'] = getattr(engine, 'backend_generation', 0)
            session['active_backend'] = getattr(engine, 'active_backend', None)
            session['native_device'] = getattr(engine, 'native_device', None)
            self.note(session,'trigger_received')
            if sum(s['camera']==camera for s in self.sessions.values())>=4:
                session['state']='finished';self.note(session,'finished','session_capacity');self.completed.append(self.public(session));return
            if not rearm:
                self.seen.append(eid)
                self.processor._handled.append(eid)
            neighbours = [s for s in self.sessions.values() if s['camera'] == camera]
            session['early_allowed'] = not neighbours
            for neighbour in neighbours:
                neighbour['early_allowed'] = False
                neighbour.pop('early_candidate', None)
                neighbour['box_epoch'] = neighbour.get('box_epoch', 0) + 1
            self._store_box(session, sight)
            self.sessions[eid]=session
            self.processor.events[eid]=st
            capture_emit(self.processor,eid,camera,'stream_route',result='accepted',source=profile['observation_source'])
        if sight.get('image') is not None:self._save_picture(eid,sight['image'])
        if not profile.get('trust_local_video_network'):
            self.finish(session,'local_network_trust_required');return
        self._acquire_reader(session, direct)

    def _acquire_reader(self, session, direct):
        camera = session['camera']
        media=self.media_for(camera)
        try:
            if session['profile']['observation_source']=='direct_rtsp':
                from .acquisition_diagnostics import validate_direct
                url=validate_direct(direct)
            else:url=media.live_url(camera)
            with self.lock:
                if self.valid(session):return
                reader=media.acquire(camera,url) if url else None
                if self.valid(session):
                    if not any(s['camera']==camera for s in self.sessions.values()):
                        media.release(camera)
                    return
                session['reader']=reader
                if reader is not None:
                    session['st']['recognition_guard']=lambda:self.processing_valid(session)
        except Exception:reader=None
        if reader is None:
            session['reader_retry_at'] = time.monotonic() + ANCHOR_REFRESH_INTERVAL
            if session['reason'] != 'reader_unavailable_capacity_or_source_conflict':
                self.note(session, 'reader_wait', 'reader_unavailable_capacity_or_source_conflict')

    def _record_start(self, eid, camera, st):
        """The event's history row, written outside the session lock (7.2.1)."""
        audit=getattr(self.processor,'audit',None)
        if not audit:
            return
        if not st.get('direct_local'):
            # 7.6.11: queued for every source; a Frigate-woken event no longer waits for it.
            self.processor._audit_later(audit.start_event, eid, camera, st['start_time'], _final=True)
            return
        # Start, previews, samples and final evidence use the same bounded FIFO.
        # The camera's loop defers its insert. Replay checks stay synchronous.
        queued, event_time = time.perf_counter(), st['start_time']
        def insert():
            self._history_timing(eid, 'native_history_queue', queued)
            started = time.perf_counter()
            audit.start_event(eid, camera, event_time)
            self._history_timing(eid, 'native_history_start', started)
        self.processor._audit_later(insert, _final=True)

    def _save_picture(self, eid, image):
        """S4: a native event's picture from its wake-up frame; recognition evidence replaces it later."""
        audit=getattr(self.processor,'audit',None)
        if audit is None:return
        later=getattr(self.processor,'_audit_later',None)
        # 7.6.11: provisional; it never replaces the recognition's picture, even when it runs late.
        if later:later(audit.save_evidence,eid,image,provisional=True,_key=('picture',eid))
        else:audit.save_evidence(eid,image,provisional=True)

    def valid(self, session):
        with self.lock:
            if self.sessions.get(session['eid']) is not session:return 'session_inactive'
        if session.get('backend_generation', 0) != getattr(getattr(self.processor, 'engine', None), 'backend_generation', 0):
            return 'inference_backend_changed'
        now=time.monotonic()
        if now>=session['deadline']:return 'observation_expired'
        if now>=session['st'].get('stream_deadline',float('inf')):return 'evidence_expired'
        if abs((time.time()-session['wall_started'])-(now-session['started']))>2:return 'clock_changed'
        if session['st'].get('ended') or session['st'].get('end_time'):return 'event_ended'
        if not self.processor.camera_enabled(session['camera']):return 'camera_disabled'
        profile,_,revision=self.processor.camera_profiles.observation_config(session['camera'])
        if revision!=session['revision']:return 'camera_configuration_changed'
        if not profile.get('trust_local_video_network'):return 'local_network_trust_required'
        return None

    def processing_valid(self, session):
        if self.valid(session) is not None:return False
        reader=session['reader'];proof=session['st'].get('stream_proof')
        if proof and (reader is None or reader.generation!=proof.get('generation')):return False
        if proof and 'buffered_at' in proof and not 0 <= time.monotonic()-proof['buffered_at'] <= 1:
            return False
        if proof and proof.get('box_epoch') is not None and proof['box_epoch'] != session.get('box_epoch', 0):
            return False
        return reader is not None and reader.frame_record() is not None

    def assignment(self, camera):
        """7.6.13: the door this camera opens now, as Access1 named it (None: no door)."""
        current = getattr(getattr(self.processor, 'access1', None), 'assignment', None)
        return current(camera) if callable(current) else None

    def tick(self):
        for eid, sight in list(self.unanswered.items()):
            if not sight['asking']:
                sight['asking'] = True
                self.anchor_executor.submit(self._ask_again, eid, sight)
        with self.lock:
            sessions=list(self.sessions.values())
            now=time.monotonic()
            self.previews={key:value for key,value in self.previews.items() if now-value['updated']<180}
        for session in sessions:
            reason=self.valid(session)
            if reason:self.finish(session,reason)
            elif session['st'].get('stream_deadline',float('inf'))<=time.monotonic() and session['st'].get('done'):
                self.finish(session,'evidence_expired')
        with self.lock:
            # Completed/cancelled HTTP futures still occupy capacity until they retire.
            active_tokens={s['token'] for s in self.sessions.values()}
            self.anchor_pending={key:f for key,f in self.anchor_pending.items()
                                 if key in active_tokens or not f.done()}
            for camera in sorted({s['camera'] for s in self.sessions.values() if not s.get('direct_local')},
                                 key=lambda c:self.next_start.get(c,0)):
                if camera in self.pending or time.monotonic()<self.next_start.get(camera,0):continue
                self.pending.add(camera);self.next_start[camera]=time.monotonic()+.25
                self.executor.submit(self._work,camera)

    def reset(self, session, reason):
        session.pop('early_candidate', None)
        session.pop('vote_reference', None)
        st=session['st']
        if st.get('direct_local') and st['decision'].observations and getattr(self.processor,'timing_diagnostics',False) is True:
            _LOGGER.info('Local reset camera=%s event=%s reason=%s observations=%d',
                         session['camera'],session['eid'],reason,len(st['decision'].observations))
        st['liveness_history']=[];st['liveness']=None;st['liveness_subject']=None
        st['liveness_keys']=set();st['decision']=DecisionAccumulator(self.processor.policy)
        st['stream_live_history']=[];st['stream_liveness']=None
        st.pop('stream_decision', None)
        st['stream_samples']=0;st.pop('stream_deadline',None);st.pop('stream_proof',None)
        session['track']=None
        if st.get('local_only'):
            st.pop('best_recognized', None)
            st.pop('candidate_starts', None)
            st.pop('pending_face_samples', None)
            st.pop('rebound_frame_offset', None)
        # The two first_*_offset diagnostics survive a reset. They never enter
        # a vote, a timing decision, a tracking association or a liveness check.
        for field in ('quality_frame_offset', 'continuous_usable_offset', 'quality_burst_at', 'distant_streak', 'last_face_px',
                      'local_sample_at', 'last_grade', 'pose_ready', 'night_probe_at', 'night_probe_px'):
            st.pop(field, None)
        if session['reason']!=reason:self.note(session,'evidence_reset',reason)

    def _quality(self, image, face, profile):
        hour=time.localtime().tm_hour
        minimum=profile.get('night_min_face_px' if hour>=19 or hour<6 else 'min_face_px',self.processor.min_face_px)
        return measure_face_quality(image,face,min_face_px=minimum,min_quality=self.processor.min_face_quality)

    def _refresh_due(self, session):
        """A weak or repeatedly unmatched anchor is replaced before any association."""
        return (session['track'] is None and not session['st'].get('done')
                and session.get('anchor_refreshes', 0) < ANCHOR_REFRESH_LIMIT
                and time.monotonic() >= session.get('anchor_next_refresh', 0)
                and (not session.get('anchor_strong')
                     or session.get('anchor_misses', 0) >= ANCHOR_MISS_LIMIT))

    def _anchor(self, session):
        # While a replacement is fetched the current anchor stays in use.
        refreshing = session['anchor'] is not None
        future=session.get('anchor_future')
        if future is None:
            if refreshing:
                if not self._refresh_due(session):return True
            else:
                if time.monotonic() < session.get('anchor_retry_at', 0):return False
            with self.lock:
                if self.valid(session):return False
                # No unbounded executor backlog; cancelled fetches count while retiring.
                if sum(not f.done() for f in self.anchor_pending.values())>=2:
                    self.counters['anchor_capacity_waits']+=1
                    capture_emit(self.processor,session['eid'],session['camera'],'association_anchor_fetch',
                                 result='waiting',reason='anchor_fetch_capacity')
                    return refreshing
                if refreshing:
                    session['anchor_refreshes'] = session.get('anchor_refreshes', 0) + 1
                else:
                    session['anchor_attempts']+=1
                session['anchor_fetch_started']=time.perf_counter()
                capture_emit(self.processor,session['eid'],session['camera'],'association_anchor_fetch',
                             attempt=session['anchor_attempts']+session.get('anchor_refreshes', 0),
                             result='started', reason='anchor_refresh' if refreshing else 'anchor_initial')
                future = self.anchor_executor.submit(self._prepare_anchor, session, refreshing)
                session['anchor_future']=future
                self.anchor_pending[session['token']]=future
        if not future.done():return refreshing
        session.pop('anchor_future',None)
        with self.lock:self.anchor_pending.pop(session['token'],None)
        if self.valid(session):return False
        try:
            anchor, reason, crop_received = future.result()
        except Exception:
            anchor, reason, crop_received = None, 'anchor_processing_failed', None
        details = session.pop('anchor_details', None) or {}
        if reason in ('subject_mismatch', 'event_ended'):
            self.finish(session, reason)
            return False
        if refreshing:
            session['anchor_next_refresh'] = time.monotonic() + ANCHOR_REFRESH_INTERVAL
            if anchor is None:
                if reason == 'anchor_unchanged':
                    # Frigate has no newer crop yet; ask again without using the budget.
                    session['anchor_refreshes'] -= 1
                self.note(session, 'anchor_refresh_rejected', reason)
                return True
            strong, rank = anchor_grade(details)
            if session['track'] is not None:
                # The current anchor associated meanwhile; never swap mid-evidence.
                self.note(session, 'anchor_refresh_rejected', 'association_established')
            elif strong or rank > session.get('anchor_rank', -1.0):
                self._set_anchor(session, anchor, strong, rank)
                self.reset(session, 'anchor_refreshed')
                self.note(session, 'association_anchor_refreshed', 'strong' if strong else 'weak')
            else:
                self.note(session, 'anchor_refresh_rejected', 'anchor_not_better')
            return True
        if crop_received is None or reason == 'anchor_fetch_failed':
            session['anchor_retry_at'] = time.monotonic() + ANCHOR_REFRESH_INTERVAL
            self.note(session, 'anchor_retry_scheduled', reason)
            return False
        if not crop_received:
            session['anchor_transient_failures'] = session.get('anchor_transient_failures', 0) + 1
            if reason in TRANSIENT_ANCHOR:
                interval = (ANCHOR_TRANSIENT_INTERVAL if session['anchor_transient_failures'] < ANCHOR_TRANSIENT_RETRIES
                            else ANCHOR_FACE_BACKOFF)
                session['anchor_retry_at'] = time.monotonic() + interval
                self.note(session,'anchor_retry_scheduled',reason)
            else:
                # Invalid/inactive Frigate input cannot bind an event, even by box.
                # Independent camera tracks can still be recognized on this lease.
                session['attribution_disabled'] = reason
                session['anchor_retry_at'] = session['deadline']
                self.reset(session, reason)
                self.note(session, 'anchor_rejected', reason)
            return False
        if self.valid(session):return False
        session['anchor_transient_failures'] = 0
        if anchor is None:
            # An early poor crop must not permanently consume this event. The
            # original deadline and all attribution/liveness gates still apply.
            if reason != 'anchor_unchanged':
                session['anchor_face_rejects'] = session.get('anchor_face_rejects', 0) + 1
            delay = (ANCHOR_FACE_BACKOFF if reason == 'anchor_unchanged'
                     or session.get('anchor_face_rejects', 0) >= ANCHOR_FACE_RETRIES
                     else ANCHOR_REFRESH_INTERVAL)
            session['anchor_retry_at'] = time.monotonic() + delay
            self.note(session,'anchor_rejected',reason);return False
        strong, rank = anchor_grade(details)
        self._set_anchor(session, anchor, strong, rank)
        self.note(session,'association_anchor_ready', None if strong else 'anchor_weak')
        return True

    def _set_anchor(self, session, anchor, strong, rank):
        session['anchor']=anchor
        session['anchor_strong']=strong
        session['anchor_rank']=rank
        session['anchor_misses']=0
        session['anchor_next_refresh']=time.monotonic()+ANCHOR_REFRESH_INTERVAL

    def _prepare_anchor(self, session, refresh=False):
        # 6.9.8: engine time of this work counts for the camera (Resources page).
        operation = getattr(self.processor.engine, 'operation', None)
        with resource_camera_tag(session.get('camera')), operation('anchor') if operation else nullcontext():
            return self._prepare_anchor_tagged(session, refresh)

    def _prepare_anchor_tagged(self, session, refresh=False):
        eid, camera = session['eid'], session['camera']
        media = self.media_for(camera)
        try:
            image, reason = (fetch_anchor(media.client, eid, camera) if media.anchors
                             else (None, 'anchor_not_supported'))
        except Exception:
            image, reason = None, 'anchor_fetch_failed'
        if self.valid(session):
            return None, 'session_inactive', False
        capture_emit(self.processor, eid, camera, 'association_anchor_fetch',
                     attempt=session['anchor_attempts']+session.get('anchor_refreshes', 0),
                     result='received' if image is not None else 'unavailable',
                     reason=reason, anchor_fetch_wait_ms=(time.perf_counter()-session['anchor_fetch_started'])*1000)
        if image is None:
            return None, reason, False
        digest = hashlib.sha256(np.ascontiguousarray(image)).hexdigest()
        if digest == session.get('anchor_digest'):
            return None, 'anchor_unchanged', True
        self.retain_preview(session, image, 'anchor', force=refresh)
        capture_preview(self.processor, eid, camera, image, 'anchor')
        diagnostics = {}
        started = time.perf_counter()
        anchor, reason = single_anchor(self.processor.engine, image, session['profile'],
            min_face_px=self.processor.min_face_px, min_quality=self.processor.min_face_quality,
            diagnostics=diagnostics)
        # Cache only a completed inference; an exception must remain retryable.
        session['anchor_digest'] = digest
        session['anchor_details'] = diagnostics
        strong, rank = anchor_grade(diagnostics)
        capture_emit(self.processor, eid, camera, 'association_anchor_model',
                     anchor_model_ms=(time.perf_counter()-started)*1000, anchor_strong=strong,
                     anchor_rank=rank, **diagnostics)
        return anchor, reason, True

    def _work(self, camera):
        with resource_camera_tag(camera):  # 6.9.8 Resources page
            return self._work_tagged(camera)

    def _work_tagged(self, camera):
        engine = getattr(self.processor, 'engine', None)
        generation = getattr(engine, 'backend_generation', 0)
        admitted = self.counters['frames_admitted']
        try:self._step(camera)
        except Exception:
            current_generation = getattr(engine, 'backend_generation', 0)
            backend_changed = generation != current_generation
            with self.lock:
                sessions = [s for s in self.sessions.values() if s['camera'] == camera
                            and (not backend_changed or s.get('backend_generation', 0) != current_generation)]
            reason = 'inference_backend_changed' if backend_changed else 'observation_processing_failed'
            for s in sessions:self.finish(s, reason)
        finally:
            with self.lock:
                self.pending.discard(camera)
                # A step that processed a frame chains straight into the next one
                # while the event needs evidence; idle steps wait for the tick.
                again = (self.counters['frames_admitted'] > admitted
                         and any(s['camera'] == camera and not s.get('direct_local') and not s['st'].get('done')
                                 and (self.online or s.get('source') == event_sources.NATIVE)
                                 for s in self.sessions.values()))
                if again:
                    self.pending.add(camera)
                    self.next_start[camera] = time.monotonic() + .25
            if again:
                try:
                    self.executor.submit(self._work, camera)
                except RuntimeError:
                    with self.lock:self.pending.discard(camera)

    def _capture_frame(self,sessions,record,reader):
        # Optional metadata must never interfere with model scheduling or admission.
        try:
            if not capture_active(self.processor,sessions[0]['camera']):return
            if record is None:
                report=reader.report() if hasattr(reader,'report') else {}
                for s in sessions:
                    capture_emit(self.processor,s['eid'],s['camera'],'stream_frame',result='unavailable',
                                 reason=report.get('rejection_reason') or report.get('state') or 'stream_not_ready',
                                 generation=report.get('generation'))
                return
            fields={key:record.get(key) for key in ('sequence','generation','pts_ms',
                    'processing_age_ms','detection_scheduler_wait_ms','detection_compute_ms','detection_blocked_by')}
            fields['arrival_age_ms']=fields.pop('processing_age_ms')
            fields['result']='rejected' if record.get('processing_rejected') else 'available'
            fields['reason']=record.get('admission_reason') or record.get('processing_rejected')
            offset=getattr(reader,'clock_offset',None)
            position=getattr(reader,'last_position',None)
            arrived=getattr(reader,'position_arrived',None)
            if all(type(v) in (int,float) and math.isfinite(v) for v in (offset,position,arrived)):
                fields['buffering_growth_ms']=max(0,arrived-position-offset)*1000
            for s in sessions:capture_emit(self.processor,s['eid'],s['camera'],'stream_frame',**fields)
        except Exception:
            pass

    def _step(self, camera):
        # Reserve priority for this bounded frame burst, never a whole session.
        live_work=getattr(self.processor.engine,'live_work',None)
        with live_work() if live_work else nullcontext():
            self._step_model(camera)

    def local_frame(self, camera, reader, record, faces):
        """The serialized native watcher owns the sampling of its camera: one loop (7.6.7)."""
        live_work = getattr(self.processor.engine, 'live_work', None)
        with live_work() if live_work else nullcontext():
            self._step_model(camera, detected=(reader, record, faces))

    def compare(self, camera, image, face, slug):
        """7.6.8: whose face is this? 'match': clearly `slug`. 'same': it looks like `slug`. 'other':
        clearly another known person. 'stranger': like nobody known, although the picture is sharp
        and frontal. None: the picture does not tell, for example a turned head."""
        with resource_camera_tag(camera):
            self.processor.engine.embed_face(image, face)
        gallery, guests, vector = self.processor.gallery, getattr(self.processor, 'guest_access', None), face.normed_embedding
        # The lists of the recognition: people, guests and, for an ignored face (it has no slug), the ignored.
        matches = [*gallery.match_candidates(vector, limit=2),
                   *(guests.candidates(vector, camera=camera, limit=2) if guests else ()),
                   (None, None, gallery.match_ignored_detail(vector)[0] if slug is None else 0.0), (None, None, 0.0)]
        (who, _, score), (_, _, runner_up) = sorted(matches, key=lambda match: match[2], reverse=True)[:2]
        if score >= self.processor.unknown_thr:
            clear = score >= self.processor.match_thr and score - runner_up >= self.processor.match_margin
            return ('match' if clear else 'same') if who == slug else 'other' if clear else None
        profile = self.processor.camera_profiles.get(camera)
        return 'stranger' if local_frame_grade(self._quality(image, face, profile)) == 'ready' else None

    def resembles(self, camera, image, face):
        """7.6.20: the known person this face matches, or None. Says who may still be there; never
        evidence for a door."""
        with resource_camera_tag(camera):
            self.processor.engine.embed_face(image, face)
        guests = getattr(self.processor, 'guest_access', None)
        who, _, score = max([*self.processor.gallery.match_candidates(face.normed_embedding, limit=1),
                             *(guests.candidates(face.normed_embedding, camera=camera, limit=1) if guests else ()),
                             (None, None, 0.0)], key=lambda match: match[2])
        return who if score >= self.processor.match_thr else None

    def picture(self, camera, image, face):
        """7.6.9: (rank, cut-out) of a face that may become its event's picture; None if it is unusable."""
        quality = self._quality(image, face, self.processor.camera_profiles.get(camera))
        if not quality.usable:
            return None
        crop = crop_face(image, face.bbox).copy()
        return picture_rank(crop, quality.frontal), crop

    def _step_model(self, camera, detected=None):
        with self.lock:
            sessions=[s for s in self.sessions.values() if s['camera']==camera
                      and bool(s.get('direct_local')) == (detected is not None)]
        if not sessions or all(s['st'].get('done') for s in sessions):return
        for s in sessions:
            if s['reader'] is None and time.monotonic() >= s.get('reader_retry_at', float('inf')) and not self.valid(s):
                _, direct, _ = self.processor.camera_profiles.observation_config(camera)
                self._acquire_reader(s, direct)
        sessions = [s for s in sessions if s['reader'] is not None]
        if not sessions:return
        reader=sessions[0]['reader']
        if reader is None:return
        for s in sessions:
            if self.valid(s):continue
            if s['generation']!=reader.generation:
                reconnect=s['generation'] is not None
                self.reset(s,'stream_generation_changed');s['generation']=reader.generation
                s['sequence']=None
                if reconnect:
                    self.trackers.pop(camera,None)
                    self._retire_sightings(camera)
            # S4: native-woken events have no Frigate anchor; they bind by the wake-up box.
            if not s['st'].get('done') and s.get('source')!=event_sources.NATIVE:self._anchor(s)
        sessions = [s for s in sessions if self.valid(s) is None]
        if not sessions:
            return
        # A solitary event may reuse its latest detected face exactly once.
        # A frame too old to start work on now is discarded even if its initial
        # detection began on time. All evidence clocks use original arrival.
        if len(sessions) == 1 and sessions[0]['anchor'] is not None:
            s = sessions[0]
            with self.lock:
                candidate = s.pop('early_candidate', None)
            if candidate is not None:
                record, usable = candidate
                if (s['early_allowed'] and self.valid(s) is None
                        and reader.generation == record['generation'] and reader.frame_record() is not None
                        and 0 <= time.monotonic() - record['arrived'] <= 1):
                    self._associate(camera, sessions, sessions, reader, record, usable, early=True, found_count=1)
                    return
        def admit(record):
            active=[s for s in sessions if not s['st'].get('done') and self.valid(s) is None]
            fresh=[s for s in active if s['sequence']!=record['sequence']]
            if not fresh:
                self.counters['duplicate_sequences_skipped']+=1
                return False
            image=record['image']
            digest=hashlib.sha256(np.ascontiguousarray(image)).hexdigest()
            record['fingerprint']=digest
            admitted=False
            for s in fresh:
                if digest in s['hashes']:
                    s['sequence']=record['sequence']
                    self.reset(s,'duplicate_frame')
                    self.counters['duplicate_images_skipped']+=1
                else:admitted=True
            # A warm reader can hold the previous visit's image. Keep the
            # replay guard and leave shared frames to normal association.
            if admitted and all(record['arrived'] < s['started'] for s in fresh):
                record['admission_reason']='frame_before_event'
                for s in fresh:
                    s['sequence']=record['sequence']
                    s['hashes'].add(digest)
                    capture_emit(self.processor,s['eid'],camera,'stream_frame_rejected',reason='frame_before_event')
                return False
            return admitted

        if detected is not None:
            origin, record, found = detected
            age = time.monotonic() - record['arrived']
            if origin is not reader or record['generation'] != reader.generation or not 0 <= age <= 1:
                return
            record = dict(record, processing_age_ms=age*1000)
            if not admit(record):
                return
        elif hasattr(self.processor.engine,'detect_frame_record'):
            record,found=self.processor.engine.detect_frame_record(reader,admit=admit)
        else:
            record=reader.frame_record();found=None
            if record is not None:
                age=time.monotonic()-record['arrived']
                if not 0<=age<=1:return
                record={**record,'processing_started_monotonic':time.monotonic(),
                        'processing_age_ms':age*1000}
                if not admit(record):return
        if record is None:
            self._capture_frame(sessions,None,reader)
            for s in sessions:
                if not s['st'].get('done'):self.reset(s,'stream_not_ready')
            return
        self._capture_frame(sessions,record,reader)
        if record.get('processing_rejected'):return
        pts = record.get('pts_ms')
        if type(pts) not in (float, int) or not math.isfinite(pts) or pts <= 0:
            for s in sessions:capture_emit(self.processor,s['eid'],camera,'stream_frame_rejected',reason='invalid_pts')
            return
        if not 0<=record.get('processing_age_ms',float('inf'))<=1000:
            for s in sessions:capture_emit(self.processor,s['eid'],camera,'stream_frame_rejected',reason='processing_start_stale')
            return
        if record['generation'] != reader.generation:
            for s in sessions:capture_emit(self.processor,s['eid'],camera,'stream_frame_rejected',reason='stream_generation_changed')
            return
        for s in sessions:
            if s['generation']!=record['generation']:
                self.reset(s,'stream_generation_changed');s['generation']=record['generation']
                self.trackers.pop(camera,None)
        sessions=[s for s in sessions if self.valid(s) is None]
        fresh=[s for s in sessions if not s['st'].get('done') and s['sequence']!=record['sequence']]
        if not fresh:return
        digest=record['fingerprint']
        for s in fresh:
            s['sequence']=record['sequence'];s['hashes'].add(digest)
            if not any(x['stage']=='stream_ready' for x in s['timeline']):self.note(s,'stream_ready')
        image=record['image']
        self.counters['frames_admitted']+=1
        with self.lock:
            if not any(self.valid(s) is None for s in fresh):return
            self.last_images[camera]=image
        for s in fresh:self.retain_preview(s,image,'live')
        if found is None:found=self.processor.engine.detect_faces(image)
        # 6.9.9: a running native detector test records these detections (measurement only, never raises).
        native_test=getattr(self.processor,'native_detector_test',None)
        if native_test is not None:native_test.note_live_faces(camera,found,record)
        # Reject irrelevant faces before the expensive recognition embedding.
        trace_local = detected is not None and getattr(self.processor, 'timing_diagnostics', False) is True
        local_scene = (detected is not None and len(sessions) == 1 and sessions[0]['direct_local']
                       and (record.get('whole_picture', True) or not sessions[0]['st'].get('local_only')))
        diagnostics={} if local_scene or trace_local or capture_active(self.processor,camera) else None
        usable=usable_faces(image,found,sessions[0]['profile'],
            min_face_px=self.processor.min_face_px,min_quality=self.processor.min_face_quality,diagnostics=diagnostics,
            # An isolated *crop* cannot establish that the entire scene has
            # one face. Keep the existing full-image night gates on that path.
            local_lighting=local_scene)
        # The isolated entry watcher can request these counters for this decode
        # only. Never use a hint as an observation or keep a frame in the hint.
        if local_scene and isinstance(record.get('entry_quality'), dict):
            record['entry_quality'].update(diagnostics)
        if trace_local and found:
            _LOGGER.info('Local input camera=%s sequence=%s minimum_px=%s largest_px=%s lit_night=%s buffered=%s night_gate=%s',
                         camera, record['sequence'], diagnostics.get('minimum_face_px'),
                         diagnostics.get('largest_face_px'), diagnostics.get('lit_night', False),
                         record.get('buffered_followup', False), diagnostics.get('night_gate', 'standard'))
        for s in fresh:
            capture_emit(self.processor,s['eid'],camera,'association_candidates',**(diagnostics or {}))
        if not usable or len(usable)>4:
            if trace_local:
                _LOGGER.info('Local candidates camera=%s sequence=%s faces=%d usable=%d roi=%s size=%s detection=%s quality=%s',
                             camera, record['sequence'], len(found), len(usable), diagnostics.get('roi_rejected_count'),
                             diagnostics.get('size_rejected_count'), diagnostics.get('detection_rejected_count'),
                             diagnostics.get('score_rejected_count'))
            with self.lock:
                tracker = self.trackers.get(camera)
                if tracker is not None:
                    _, expired = tracker.update([], record['arrived'])
                    self._retire_sightings(camera, expired)
            for s in fresh:capture_preview(self.processor,s['eid'],camera,image,'input')
            for s in fresh:
                st=s['st']
                # A hint to sample again, never evidence. No retry after an
                # empty scene, competing subjects, or on non-local sources.
                if (not usable and len(found) == len(sessions) == 1 and s.get('direct_local')
                        and record.get('local_predecessor') is not None and 'retry_at' not in st
                        and st['decision'].observations
                        and st['decision'].observations[-1]['status'] == 'recognized_candidate'
                        and self._inside_box(camera, s.get('frigate_box'), record, found[0])):
                    st['retry_at'] = record['arrived']
                    if trace_local:
                        _LOGGER.info('Local retry camera=%s sequence=%s reason=unusable_followup',camera,record['sequence'])
                # Only the existing isolated night-size gate can request another
                # full scan. Drop all decisions even when the face is growing.
                recent_px = st.get('night_probe_px', ())
                self.reset(s,'no_usable_face' if not usable else 'overcrowded_frame')
                if (local_scene and st.get('local_only') and len(found) == 1 and not usable
                        and diagnostics.get('night_gate') == 'size'):
                    # Box sizes jitter by a pixel while walking. Compare with
                    # the last three scans, without retaining a frame or vote.
                    px = diagnostics['largest_face_px']
                    st['night_probe_px'] = (*recent_px[-2:], px)
                    if recent_px and px > min(recent_px) and not diagnostics.get('detection_rejected_count'):
                        st['night_probe_at'] = record['arrived']
            return
        for s in fresh:
            s['st'].pop('night_probe_px', None)
            s['st'].pop('night_probe_at', None)
        covered={id(found[i]) for i in overlapping_indices(found)}
        if len(sessions) == 1 and sessions[0]['anchor'] is None:
            s = sessions[0]
            with self.lock:
                s.pop('early_candidate', None)
                if (s['early_allowed'] and self.valid(s) is None and reader.generation == record['generation']
                        and record['arrived'] >= s['started'] and len(found) == 1 and len(usable) == 1):
                    s['early_candidate'] = (record, usable)
                    if not s.get('early_face_seen'):
                        s['early_face_seen'] = True
                        self.note(s, 'early_face_detected')
            if s.get('source') != event_sources.NATIVE and len(usable) > 1 and len(overlapping_indices([face for face, _ in usable])) == len(usable):
                self.reset(s, 'overlap_or_crossing')
                return
        self._associate(camera, sessions, fresh, reader, record, usable, found_count=len(found), covered=covered)

    def _box_binding(self, session):
        """Box binding: Frigate events follow the `frigate_box_association` option; native
        events have no anchor, so their wake-up box (same frames, lone face) is the only
        binding and is always used (S4)."""
        return getattr(self.processor, 'box_association', False) or session.get('source') == event_sources.NATIVE

    def _store_box(self, session, sight):
        box = sight.get('box')
        with self.lock:
            current = session.get('frigate_box')
            if box and (current is None or box['frame_time'] >= current['frame_time']):
                session['frigate_box'] = box

    def _box_face(self, camera, session, tracks, record, found_count, diagnostics=None):
        """Index of the one face inside Frigate's current box for a lone person event.

        Only with exactly one person event on the camera and exactly one detected
        face in the frame; the anchor comparison decides every other case. Every
        sample needs its own fresh box check: a previously bound tracker key is never
        enough, because one person can replace another in the same spot.
        """
        if session.get('source') == event_sources.NATIVE and not session.get('attribution_disabled'):
            return self._own_box_face(camera, session, tracks, record, diagnostics)
        with self.lock:
            count = sum(s['camera'] == camera for s in self.sessions.values())
            box = session.get('frigate_box')
        enabled = self._box_binding(session)
        reason = (session.get('attribution_disabled') or ('box_disabled' if not enabled else 'box_multiple_events' if count != 1
                  else 'box_face_count' if found_count != 1 or len(tracks) != 1 else None))
        if diagnostics is not None:
            diagnostics.update(box_enabled=enabled, event_count=count, candidate_count=found_count,
                               association_rule='faceid_box' if session['source'] == event_sources.NATIVE else 'frigate_box')
        if reason:
            if diagnostics is not None:diagnostics['reason'] = reason
            return None
        return 0 if self._inside_box(camera, box, record, tracks[0][1], diagnostics) else None

    def _own_box_face(self, camera, session, tracks, record, diagnostics=None):
        """7.3.0: a FaceID wake-up event's face: the one usable face inside the event's own face
        box (from the same stream frames), and only if that face is inside no other open event's
        box on this camera. With one person this is the rule before 7.3.0."""
        def reject(reason):
            if diagnostics is not None:diagnostics['reason']=reason
            return None
        with self.lock:
            box = session.get('frigate_box')
            others = [s.get('frigate_box') for s in self.sessions.values()
                      if s is not session and s['camera'] == camera and s.get('frigate_box')]
        inside = [index for index, (_, face) in enumerate(tracks)
                  if self._inside_box(camera, box, record, face, diagnostics)]
        if len(inside) != 1:
            if inside or diagnostics is None or not diagnostics.get('reason'):
                return reject('box_face_count')
            return None
        face = tracks[inside[0]][1]
        if any(self._inside_box(camera, other, record, face) for other in others):
            return reject('box_shared')
        return inside[0]

    @staticmethod
    def _others_at_door(image, usable, profile):
        """7.3.0 (door rule A): usable faces inside the camera's door area, minus the bound one."""
        height, width = image.shape[:2]
        left, top, right, bottom = (profile or {}).get('roi') or [0.0, 0.0, 1.0, 1.0]
        count = 0
        for face, _ in usable:
            x1, y1, x2, y2 = (float(v) for v in face.bbox)
            if left <= (x1 + x2) / 2 / max(width, 1) <= right and top <= (y1 + y2) / 2 / max(height, 1) <= bottom:
                count += 1
        return max(0, count - 1)

    def _inside_box(self, camera, box, record, face, diagnostics=None):
        """Face centre inside Frigate's fresh person box, mapped to the stream frame."""
        # 6.9.0: a camera whose source or geometry changed since it was validated
        # binds faces by a stored-face (anchor) match only until it is revalidated.
        stream_box = bool(box) and box.get('space') == 'stream'
        def reject(reason):
            if diagnostics is not None:diagnostics['reason'] = reason
            return False
        geometry = getattr(self.processor, 'setup_geometry', None)
        # The geometry guard protects Frigate's detect-to-stream mapping; a stream box has none.
        if not stream_box and geometry is not None and not geometry.box_association_allowed(camera):
            return reject('box_geometry_unverified')
        if not box:return reject('box_missing')
        if stream_box:
            # A box from the stream frame itself (native source): no mapping needed.
            size = record['image'].shape[1::-1]
        else:
            size = self.media_for(camera).detect_size(camera)
        if not size or min(size) <= 0:return reject('box_detect_size_unavailable')
        frame_wall = time.time() - (time.monotonic() - record['arrived'])
        height, width = record['image'].shape[:2]
        age = frame_wall - box['frame_time']
        if diagnostics is not None:
            diagnostics.update(image_width=width,image_height=height,detect_width=size[0],detect_height=size[1],
                               box_age_ms=age*1000,box_max_age_ms=BOX_MAX_AGE*1000,
                               box_x1=box['box'][0],box_y1=box['box'][1],box_x2=box['box'][2],box_y2=box['box'][3])
        if abs(age) > BOX_MAX_AGE:return reject('box_stale')
        sx, sy = width / size[0], height / size[1]
        if abs(sx - sy) > 0.05 * max(sx, sy):
            return reject('box_aspect_ratio_mismatch')
        x1, y1, x2, y2 = box['box']
        mx, my = (x2 - x1) * BOX_MARGIN, (y2 - y1) * BOX_MARGIN
        fx1, fy1, fx2, fy2 = (float(v) for v in face.bbox)
        cx, cy = (fx1 + fx2) / 2, (fy1 + fy2) / 2
        inside = (x1 - mx) * sx <= cx <= (x2 + mx) * sx and (y1 - my) * sy <= cy <= (y2 + my) * sy
        return inside or reject('box_face_outside')

    def _retire_sightings(self, camera, expired=None):
        states = self.camera_sightings.get(camera, {})
        for eid in list(states) if expired is None else expired:
            state = states.pop(eid, None)
            if state:
                state.update(ended=True, end_time=time.time())
                state['recognition_guard'] = state.get('configuration_guard')
                self.processor.events[eid] = state
        if not states:self.camera_sightings.pop(camera, None)

    def _camera_face(self, camera, track, record, face, quality, sessions, reader):
        """An unassigned camera track has its own encounter ID, never a Frigate object ID."""
        def current():
            return reader.generation == record['generation'] and any(self.valid(s) is None for s in sessions)
        sample_at = sessions[0]['wall_started'] + (record['arrived'] - sessions[0]['started'])
        with self.lock:
            if not current():return
            states = self.camera_sightings.setdefault(camera, {})
            state = states.get(track)
            if state is None:
                state = self.processor._new_event_state(track, camera, start_time=sample_at,
                                                        continuous_sighting=True, clip_analyzed=True)
                state['liveness_history'] = deque(maxlen=32)
                revision = sessions[0]['revision']
                state['configuration_guard'] = lambda: (self.processor.camera_enabled(camera) and
                    self.processor.camera_profiles.observation_config(camera)[2] == revision)
                states[track] = state
        if state['done']:return
        state['recognition_guard'] = current
        state['walk_sample_at'] = sample_at
        state['attempts'] += 1
        with state['processing_lock']:
            self.processor._process_face(track, state, record['image'], face, quality=quality, source='stream_camera')

    @staticmethod
    def _focus_frame(st, record, quality, grade):
        # This changes scheduling only. The published 64 px quality clock
        # stays comparable with 7.5.9 even on a long approach.
        if grade == 'ready':
            return True
        if grade != 'distant' or 'focus_px' not in record:
            return False
        target = record['focus_px']
        previous = st.get('last_face_px', 0)
        if previous and quality.face_px >= 1.20 * previous:
            target = max(32, round(.75 * target))
        return local_frame_grade(quality, min_face_px=target) == 'ready'

    def _local_quality(self, session, record, quality, grade):
        """Time only a fresh, unambiguously associated face, before gallery matching."""
        st = session['st']
        arrived = record['arrived']
        offset = arrived - session['started']
        st.setdefault('first_usable_offset', offset)
        # Diagnostic only. Begin a new interval after *every* evidence
        # reset, not on each face box update. Keep the full clock above.
        st.setdefault('continuous_usable_offset', offset)
        if grade == 'ready':
            st.setdefault('first_seen_quality_offset', offset)
            st.setdefault('quality_frame_offset', offset)
        quality_sample = getattr(self.processor, 'record_native_quality', None)
        if quality_sample and grade:
            quality_sample(session['camera'], grade)
        focus = self._focus_frame(st, record, quality, grade)
        if focus and not st.get('quality_burst_used'):
            st['quality_burst_at'] = arrived
            st['quality_burst_used'] = True
        # Keep the burst when a small face is rapidly approaching. Slow only
        # speculative repeats of two consecutive weak or distant samples.
        px = getattr(quality, 'face_px', 0)
        previous = st.get('last_face_px', 0)
        growing = previous > 0 and px >= previous * 1.1
        if st.get('local_only') and 'focus_px' in record:
            # One extra look at a turning or approaching subject after the
            # initial burst. Only geometry and existing pose bounds are used.
            # A pose change is never evidence, nor a reason to relax a gate.
            pitch = getattr(quality, 'pitch', None)
            facing = (pitch is not None and ANCHOR_PITCH_LIMITS[0] <= pitch <= ANCHOR_PITCH_LIMITS[1]
                      and getattr(quality, 'frontal', 0) >= ANCHOR_MIN_FRONTAL)
            turned = st.get('pose_ready') is False and facing and px >= previous
            if (not focus and grade in ('weak', 'distant') and st.get('distant_streak', 0) >= 2
                    and (turned or (growing and facing))):
                st.setdefault('approach_burst_at', arrived)
            st['pose_ready'] = bool(facing) if grade else None
            st['last_grade'] = grade
        st['last_face_px'] = px
        st['distant_streak'] = (st.get('distant_streak', 0) + 1
                                if grade in ('weak', 'distant') and not growing else 0)
        if getattr(self.processor, 'timing_diagnostics', False) is True:
            _LOGGER.info('Local quality event=%s sequence=%s grade=%s face_px=%s score=%s sharpness=%s '
                         'frontal=%s pitch=%s growing=%s offset_ms=%.1f focus=%s target_px=%s',
                         session['eid'], record['sequence'], grade or 'unavailable', px,
                         getattr(quality, 'score', None), getattr(quality, 'sharpness', None),
                         getattr(quality, 'frontal', None), getattr(quality, 'pitch', None),
                         growing, (arrived-session['started'])*1000, focus, record.get('focus_px'))

    def _start_frame_pad(self, session, reader, record, face):
        # Only overlap independent CPU and GPU calls on a continuing native
        # track. No backlog, no cached frames and no submission from a worker.
        profile, st = session['profile'], session['st']
        engine, service = self.processor.engine, getattr(self.processor, 'liveness', None)
        if (not profile.get('fast_recognition') or profile.get('liveness_mode') != 'required'
                or session.get('track') is None or st.get('done') or st.get('local_only')
                or st.get('access_submitted') or not getattr(reader,'gpu_decoding',False)
                or reader.generation != record['generation']
                or not str(getattr(engine,'native_device','')).startswith('GPU')
                or not isinstance(service, LivenessDetector) or not service.enabled
                or not hasattr(engine, 'liveness_work') or service.reject_undersized(record['image'],face)):
            return None
        try:
            if service.providers() != ['CPUExecutionProvider']:
                return None
        except Exception:
            return None
        job = _FramePad(session, record, face, service)
        eid, camera = session['eid'], session['camera']

        def compute():
            with resource_camera_tag(camera), timing_stage(self.processor, eid, 'liveness_with_queue'):
                with engine.liveness_work(service):
                    with timing_stage(self.processor, eid, 'liveness_inference'):
                        return service.analyze(job.image, face)

        if not self._pad_slot.acquire(blocking=False):
            return None
        try:
            job.future = self._pad_worker.submit(compute)
        except RuntimeError:
            self._pad_slot.release()
            return None
        job.future.add_done_callback(lambda _: self._pad_slot.release())
        return job

    def _associate(self, camera, sessions, fresh, reader, record, usable, *, early=False, found_count=None, covered=()):
        image = record['image']
        timed = getattr(self.processor.engine, 'supports_embedding_timing', False) is True
        capture = timed and capture_active(self.processor, camera)
        local = any(s.get('direct_local') for s in fresh)
        measure = timed and local
        grades = {id(f): local_frame_grade(q) for f, q in usable} if local else {}
        if (local and len(fresh) == len(sessions) == len(usable) == found_count == 1
                and getattr(reader, 'gpu_decoding', False)
                and self._focus_frame(fresh[0]['st'], record, usable[0][1], grades[id(usable[0][0])])
                and str(getattr(self.processor.engine, 'native_device', '')).startswith('GPU')
                and not fresh[0]['st'].get('quality_priority_used')):
            prefer = getattr(self.processor.engine, 'prefer_local_embedding', None)
            if prefer:
                prefer()
                fresh[0]['st']['quality_priority_used'] = True
        embed_wait = embed_compute = 0.0
        frame_pad = None
        if local and not early and not covered and len(fresh) == len(sessions) == len(usable) == found_count == 1:
            frame_pad = self._start_frame_pad(fresh[0], reader, record, usable[0][0])
        pair = getattr(self.processor.engine, 'embed_local_pair', None)
        paired = None
        if (measure and len(usable) == 2 and pair and getattr(reader, 'gpu_decoding', False)
                and str(getattr(self.processor.engine, 'native_device', '')).startswith('GPU')):
            paired = pair(image, [face for face, _ in usable])
        for index, (face, _) in enumerate(usable):
            if not (capture or measure):
                self.processor.engine.embed_face(image, face)
                continue
            if paired is None:
                timings = {}
                self.processor.engine.embed_face(image, face, timings=timings)
            else:
                timings = paired[index]
            embed_wait += timings.get('embedding_scheduler_wait', 0)
            embed_compute += timings.get('embedding_compute', 0)
            if capture:
                for name in ('embedding_compute', 'embedding_scheduler_wait'):
                    if name in timings:
                        for session in fresh:
                            capture_emit(self.processor, session['eid'], camera, name, duration_ms=timings[name]*1000)
        # One sample per frame, even when several events share it. The detector
        # can queue before the reader selects the frame, so these are workload
        # statistics, not components to add to arrival-to-decision latency.
        if measure and 'detection_compute_ms' in record:
            detect_wait = record.get('detection_scheduler_wait_ms', 0)
            detect_compute = record['detection_compute_ms']
            self.processor.record_timing('native_model_wait', detect_wait / 1000 + embed_wait)
            self.processor.record_timing('native_model_compute', detect_compute / 1000 + embed_compute)
            age_ms = (time.monotonic()-record['arrived'])*1000
            frame_sample = getattr(self.processor, 'record_native_frame', None)
            if frame_sample:
                frame_sample(camera, detect_wait_ms=detect_wait, detect_ms=detect_compute,
                             embed_wait_ms=embed_wait*1000, embed_ms=embed_compute*1000,
                             age_ms=age_ms, faces=len(usable), detect_blocker=record.get('detection_blocked_by'))
            if getattr(self.processor, 'timing_diagnostics', False) is True:
                _LOGGER.info('Local timing camera=%s sequence=%s faces=%d detect_wait_ms=%.1f detect_ms=%.1f '
                             'embed_wait_ms=%.1f embed_ms=%.1f frame_age_ms=%.1f',
                             camera, record['sequence'], len(usable), detect_wait, detect_compute,
                             embed_wait*1000, embed_compute*1000, age_ms)
        with self.lock:
            sessions=[s for s in sessions if self.valid(s) is None]
            if early and (not sessions or not sessions[0]['early_allowed']):
                return
            if reader.generation != record['generation']:
                return
            if not any(not s['st'].get('done') for s in sessions):return
            tracker=self.trackers.setdefault(camera,FaceTracker(max_tracks=16))
            previous={key:track.bbox.copy() for key,track in tracker._tracks.items()}
            motion_event = record.get('motion_event') if len(usable) == found_count == 1 else None
            motion_track = next((s['track'] for s in fresh if s.get('direct_local')
                                 and s['eid'] == motion_event and not s['st'].get('done')), None)
            # The watcher marks a predecessor only for contiguous, distinct
            # local GPU frames. Consume the reference once, even on a miss.
            single = local and len(sessions) == len(fresh) == len(usable) == found_count == 1
            vote = None
            for s in fresh:
                previous_vote = s.pop('vote_reference', None)
                if (single and previous_vote and previous_vote[0] == record.get('local_predecessor')
                        and previous_vote[1] == s['track'] and not motion_event
                        and usable[0][1].score >= .65):
                    vote = previous_vote[1:]
            trace = {} if single else None
            tracks,expired=tracker.update([f for f,_ in usable], record['arrived'], motion_track=motion_track,
                                          vote=vote, diagnostics=trace)
            if trace and trace.get('reason') != 'matched' and getattr(self.processor,'timing_diagnostics',False) is True:
                _LOGGER.info('Local association camera=%s sequence=%s reason=%s similarity=%s vote_similarity=%s',
                             camera, record['sequence'], trace['reason'], trace.get('similarity'), trace.get('vote_similarity'))
            self._retire_sightings(camera, expired)
        ambiguous_tracks=set()
        for i,(key,face) in enumerate(tracks):
            for other_key,other in tracks[i+1:]:
                a,b=np.asarray(face.bbox),np.asarray(other.bbox)
                overlap=bool(np.all(np.minimum(a[2:],b[2:])>np.maximum(a[:2],b[:2])))
                crossed=False
                if key in previous and other_key in previous:
                    old=previous[key][:2]+previous[key][2:]-previous[other_key][:2]-previous[other_key][2:]
                    new=a[:2]+a[2:]-b[:2]-b[2:]
                    crossed=float(np.dot(old,new))<0
                if overlap or crossed:ambiguous_tracks.update((key,other_key))
        qualities={id(f):q for f,q in usable}
        # Mutual unique matching prevents one face being assigned to two events.
        if not tracks:return
        diagnostics={} if capture_active(self.processor,camera) else None
        # A pending anchor is an invalid vector: it can never win the comparison.
        best=mutual_assignments([s['anchor'] if s['anchor'] is not None else _NO_ANCHOR for s in sessions],
                                [f for _,f in tracks],diagnostics=diagnostics)
        fresh_tokens={s['token'] for s in fresh}
        assigned = {tracks[col][0] for col in best if col is not None}
        for row,s in enumerate(sessions):
            if s['token'] not in fresh_tokens or (early and not s['early_allowed']):continue
            if record['arrived'] < s['started']:
                # A warm reader can hold a frame from before this event: never evidence.
                capture_emit(self.processor,s['eid'],camera,'stream_frame_rejected',reason='frame_before_event')
                continue
            if diagnostics:
                detail=dict(diagnostics['assignments'][row])
                if s['anchor'] is None:detail['reason']='anchor_pending'
                index=best[row] if best[row] is not None else 0 if len(tracks)==1 else None
                if index is not None:detail.update(_face_fields(tracks[index][1],qualities))
                capture_emit(self.processor,s['eid'],camera,'association_match',
                             candidate_count=diagnostics['candidate_count'],anchor_count=diagnostics['anchor_count'],
                             anchor_strong=s.get('anchor_strong'),anchor_refreshes=s.get('anchor_refreshes',0),
                             **detail)
            col=best[row]
            rule='anchor'
            box_epoch=s.get('box_epoch', 0)
            if col is None and found_count is not None:
                box_details = {}
                col=self._box_face(camera,s,tracks,record,found_count,box_details)
                if col is None:
                    capture_emit(self.processor,s['eid'],camera,'association_box',accepted=False,**box_details)
                rule='frigate_box'
            if col is None:
                s['anchor_misses']=s.get('anchor_misses',0)+1
                capture_preview(self.processor,s['eid'],camera,image,'input')
                if s['anchor'] is not None or s['track'] is not None:
                    self.reset(s,'association_ambiguous')
                continue
            s['anchor_misses']=0
            if rule=='frigate_box':
                box=s.get('frigate_box') or {}
                frame_wall=time.time()-(time.monotonic()-record['arrived'])
                # 6.10.1 capture label only: a FaceID wake-up box is FaceID's own, not Frigate's.
                capture_emit(self.processor,s['eid'],camera,'association_box',
                             association_rule='faceid_box' if box.get('space')=='stream' else rule,
                             box_age_ms=(frame_wall-box.get('frame_time',frame_wall))*1000,
                             **_face_fields(tracks[col][1],qualities))
            track,face=tracks[col]
            assigned.add(track)
            s.pop('early_candidate', None)
            if track in ambiguous_tracks or (s.get('source') == event_sources.NATIVE and id(face) in covered):
                self.reset(s,'overlap_or_crossing');continue
            if s['st'].get('done'):continue
            door = self.assignment(camera)
            if s['st'].get('assignment') != door:
                # 7.6.13: the camera opens another door now. Nothing seen for the old one counts.
                self.reset(s, 'camera_reassigned')
                s['st']['assignment'] = door
                continue
            if motion_event == s['eid'] and (motion_track is None or motion_track != track):
                # The path alone never authorizes joining evidence. A different
                # embedding starts over even when the current box is unambiguous.
                self.reset(s, 'motion_identity_mismatch')
                if getattr(self.processor, 'timing_diagnostics', False) is True:
                    _LOGGER.info('Local motion event=%s result=identity_reset', s['eid'])
            if s['track'] is not None and s['track']!=track:
                # The tracker keys a face to its first sighting, so a face walking
                # from far and angled to near and frontal gets new keys. A lone face
                # inside the lone event's fresh box is still that event's person;
                # identity and liveness must still agree on every sample.
                # A local-only event may keep its clock and box, but never join
                # identity votes after a failed mutual embedding association.
                if (not s['st'].get('local_only') and found_count is not None
                        and self._box_face(camera,s,tracks,record,found_count) is not None):
                    self.note(s,'face_track_rebound')
                else:
                    # A lone walker can change pose between a distant vote
                    # and its follow-up. Discard that vote unconditionally.
                    # Reuse the one-shot retry budget for the new track, not
                    # the prior identity. No priority on competition or gaps.
                    st = s['st']
                    if (trace and trace.get('reason') == 'similarity' and not motion_event
                            and st.get('local_only') and 'retry_at' not in st
                            and record.get('local_predecessor') is not None
                            and len(previous) == 1 and s['track'] in previous
                            and st['decision'].observations
                            and st['decision'].observations[-1]['status'] == 'recognized_candidate'):
                        st['retry_at'] = record['arrived']
                        if getattr(self.processor, 'timing_diagnostics', False) is True:
                            _LOGGER.info('Local retry camera=%s sequence=%s reason=track_similarity',
                                         camera, record['sequence'])
                    self.reset(s,'face_track_changed')
            if s['track'] is None:
                if s.get('direct_local') and s['st']['attempts']:
                    s['st']['rebound_frame_offset'] = record['arrived'] - s['started']
                self.note(s,'association_established')
            s['track']=track
            self.retain_preview(s,image,'associated',face.bbox)
            capture_preview(self.processor,s['eid'],camera,image,'subject',bbox=face.bbox)
            st=s['st']
            if self.valid(s) or reader.generation!=record['generation'] or (early and not s['early_allowed']):continue
            with st['processing_lock']:
                if self.valid(s):continue
                old_proof = st.get('stream_proof') or {}
                if old_proof.get('box_epoch') is not None and old_proof['box_epoch'] != s.get('box_epoch', 0):
                    self.reset(s, 'box_event_competition')
                    old_proof = {}
                    s['track'] = track
                if rule == 'frigate_box' and s.get('source') != event_sources.NATIVE and box_epoch != s.get('box_epoch', 0):continue
                if early:
                    if not s['early_allowed'] or reader.generation != record['generation']:
                        continue
                    self.note(s, 'early_face_associated')
                others=self._others_at_door(image,usable,s.get('profile'))
                if others>st.get('others_at_door',0):
                    st['others_at_door']=others;self.note(s,'others_at_door',str(others))
                st.setdefault('stream_deadline',record['arrived']+10)
                if s.get('direct_local'):
                    st['local_sample_at'] = record['arrived']
                st['walk_sample_at'] = s['wall_started'] + (record['arrived'] - s['started'])
                st['stream_proof']={'session':s['token'],'generation':record['generation'],'track':track,
                                    'box_epoch':box_epoch if rule == 'frigate_box' and s.get('source') != event_sources.NATIVE else old_proof.get('box_epoch')}
                if record.get('buffered_followup') and s.get('direct_local'):
                    st['stream_proof']['buffered_at'] = record['arrived']
                    if not self.processing_valid(s):
                        self.reset(s, 'expired_followup')
                        continue
                if s.get('direct_local'):
                    self._local_quality(s, record, qualities[id(face)], grades[id(face)])
                if rule == 'anchor' and s['source'] == event_sources.FRIGATE:
                    st['archive_live_reference'] = s['anchor'].copy()
                if s.get('direct_local') and not st['attempts']:
                    frame_delay = record['arrived'] - s['started']
                    elapsed = time.monotonic() - s['started']
                    self.processor.record_timing('native_first_usable_frame', frame_delay)
                    self.processor.record_timing('native_first_attempt', elapsed)
                    if getattr(self.processor, 'timing_diagnostics', False) is True:
                        _LOGGER.info('Local first usable event=%s sequence=%s frame_ms=%.1f attempt_ms=%.1f',
                                     s['eid'], record['sequence'], frame_delay*1000, elapsed*1000)
                st['attempts']+=1;st['last_try']=time.time()
                # 7.6.12: the frame this sample comes from, on its liveness and identity records.
                st['frame_key'] = (record['generation'], record['sequence'])
                previous_samples = st.get('stream_samples', 0)
                previous_count = len(st['decision'].observations) if st.get('local_only') else 0
                with self.lock:s['in_sample']=True
                try:
                    st['sighting_frame_ts'] = time.time() - (time.monotonic() - record['arrived'])
                    options = {'frame_pad':frame_pad} if frame_pad is not None else {}
                    self.processor._process_face(s['eid'],st,image,face,quality=qualities[id(face)],source=SOURCE,
                                                 **options)
                    if self.valid(s) is not None:
                        continue
                    if st.get('local_only'):
                        observations = st['decision'].observations
                        outcome = (observations[-1]['status'] if len(observations) > previous_count else 'not_counted')
                        self.note(s,'identity_sample',outcome)
                        # Only the first actual vote after an unconfirmed
                        # approach. Never promote an already used reference.
                        if (single and 'focus_px' in record and record.get('whole_picture', True) and not st.get('done')
                                and outcome == 'recognized_candidate' and previous_count > 0
                                and qualities[id(face)].score >= .65
                                and all(o['status'] in ('ambiguous','unknown') for o in observations[:-1])):
                            reference = np.asarray(face.normed_embedding, dtype=float)
                            s['vote_reference'] = (record['sequence'],track,reference / np.linalg.norm(reference))
                    else:
                        admitted = st.get('stream_samples', 0) > previous_samples
                        self.note(s,'qualifying_sample' if admitted else 'sample_rejected',st.get('stream_reason'))
                    if st.get('done'):
                        s['state']='recognized' if st.get('best_person') else 'finished'
                        self.note(s,'recognition_complete')
                finally:
                    with self.lock:
                        s.pop('in_sample',None);held=s.pop('finish_after',None)
                    if held:self.finish(s,held)
        # FaceID's own wake-up already opens one sighting per door face.
        # An unassigned face must not start a parallel camera-only identity.
        if any(s.get('source') == event_sources.NATIVE for s in fresh):
            return
        # Give a just-requested crop a short chance to bind the first frame. A
        # delayed/poor crop must not suppress recognition of the camera's own tracks.
        if not early and any(record['arrived'] >= s['started'] and
                (s['anchor'] is not None or s.get('anchor_retry_at') or
                 record['arrived'] - s['started'] >= ANCHOR_REFRESH_INTERVAL) for s in fresh):
            for track, face in tracks:
                if track not in assigned and track not in ambiguous_tracks:
                    self._camera_face(camera, track, record, face, qualities[id(face)], sessions, reader)

    def evidence(self, event):
        """Validate internal proof again at connector delivery; no wire extension."""
        with self.lock:s=self.sessions.get(event.get('event_id'))
        if s is None:return None,'session_inactive'
        reason=self.valid(s)
        if reason:return None,reason
        proof=event.get('stream_proof') or {}
        st=s['st'];reader=s['reader']
        if (proof!=st.get('stream_proof') or proof.get('session')!=s['token'] or
            reader is None or reader.generation!=proof.get('generation') or s['track']!=proof.get('track')
            or (proof.get('box_epoch') is not None and proof['box_epoch'] != s.get('box_epoch', 0))):
            return None,'stream_association_changed'
        if st.get('assignment') != self.assignment(s['camera']):return None,'camera_reassigned'
        if reader.frame_record() is None:return None,'stream_not_ready'
        if (st.get('stream_samples',0)<st['stream_required'] or not (st.get('stream_liveness') or {}).get('confirmed')
                or event.get('slug') != st.get('liveness_subject')):
            return None,'liveness_unconfirmed'
        remaining=min(st.get('stream_deadline',0),s['deadline'])-time.monotonic()
        if remaining<=0:return None,'evidence_expired'
        return min(remaining,10),'ok'

    def request_preview(self,event_id):
        """Called only by the authenticated diagnostic route; a short viewer lease."""
        with self.lock:
            if event_id in self.sessions or event_id in self.previews:
                self.preview_viewer=event_id
                self.preview_until=time.monotonic()+10

    def retain_preview(self, session, image, kind, bbox=None, force=False):
        now=time.monotonic()
        eid=session['eid'];camera=session['camera']
        with self.lock:
            self.previews={key:value for key,value in self.previews.items() if now-value['updated']<180}
            if kind!='anchor' and not force:
                if now>=self.preview_until or self.preview_viewer!=eid:return
                saved=self.previews.get(eid,{})
                if now-saved.get(kind+'_encoded',-10)<1:return
            if kind=='anchor' and not force and 'anchor' in self.previews.get(eid,{}):return
            cached=self.preview_frames.get(camera)
            jpeg=cached[1] if kind=='live' and cached and now-cached[0]<1 else None
        try:
            if jpeg is None:
                h,w=image.shape[:2];scale=min(1,960/max(h,w))
                picture=cv2.resize(image,(max(1,int(w*scale)),max(1,int(h*scale))))
                if bbox is not None:
                    x1,y1,x2,y2=(np.asarray(bbox)*scale).astype(int)
                    cv2.rectangle(picture,(x1,y1),(x2,y2),(0,220,0),2)
                ok,encoded=cv2.imencode('.jpg',picture,[cv2.IMWRITE_JPEG_QUALITY,80])
                if not ok:return
                jpeg=encoded.tobytes()
                self.counters['preview_encodes']+=1
        except Exception:
            return # Optional visualization must not alter evidence or access.
        with self.lock:
            if self.sessions.get(eid) is not session:return
            if eid not in self.previews and len(self.previews)>=4:self.previews.pop(next(iter(self.previews)))
            saved=self.previews.setdefault(eid,{})
            saved.update(updated=now)
            saved[kind]=jpeg;saved[kind+'_encoded']=now
            if kind=='live':self.preview_frames[camera]=(now,jpeg)

    def preview(self,event_id,kind):
        with self.lock:
            saved=self.previews.get(event_id)
            if not saved or time.monotonic()-saved['updated']>=180:return None
            return saved.get(kind) if kind in ('anchor','live','associated') else None

    def submitting(self,event):
        with self.lock:
            session=self.sessions.get(event.get('event_id'))
            if session:self.note(session,'access1_submission')

    def receipt(self, event, result):
        state=str(result.get('state','unknown'))
        with self.lock:
            s=self.sessions.get(event.get('event_id'))
            # 7.1.0: an answer only acts on the session whose proof it carried.
            if s is not None and (event.get('stream_proof') or {}).get('session')!=s['token']:s=None
            if s is not None:
                self.note(s,'access1_result',state)
                if s.get('in_sample') and state!='pending':   # 6.12.2: end after the sample being processed
                    s['finish_after']='access1_'+state;s=None
        if s is not None and state!='pending':self.finish(s,'access1_'+state)
        if state=='blocked' and result.get('reason') in UNSENT_REASONS:
            self.native.retry(event.get('camera'),event.get('slug'),event.get('event_id'))
