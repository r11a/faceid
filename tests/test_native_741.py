"""Native integration: bounded shadow and continuous trusted absence."""
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from app.camera_profiles import CameraProfiles, native_settings, shadow_until
from app.native_source import NativeSource
from test_6100 import watcher, SHAPE, ONE, URL
SHADOW_KEYS = ('native_shadow', 'native_shadow_until', 'native_shadow_hours')

class ShadowTimeLimitTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'p.json'
        self.profiles = CameraProfiles(self.path)
        self.profiles.update('front', min_face_px=40, role='entry', observation_source='frigate_restream',
                             trust_local_video_network=True)

    def stored(self, camera='front'):
        return json.loads(self.path.read_text(encoding='utf-8'))[camera]

    def test_shadow_runs_for_one_or_twenty_four_hours(self):
        now = time.time()
        one = self.profiles.set_wakeup('front', native_shadow=True)
        self.assertEqual((one['native_shadow'], one['native_shadow_hours']), (True, 1))
        self.assertAlmostEqual(one['native_shadow_until'], now + 3600, delta=30)
        day = self.profiles.set_wakeup('front', native_shadow=True, shadow_hours=24)
        self.assertAlmostEqual(day['native_shadow_until'], now + 86400, delta=30)
        for bad in (2, '24', 0, True):
            with self.assertRaises(ValueError):
                self.profiles.set_wakeup('front', native_shadow=True, shadow_hours=bad)
        self.assertFalse(self.profiles.set_wakeup('front', event_source='frigate', native_shadow=False)['native_shadow'])
        self.assertFalse(any(key in self.stored() for key in SHADOW_KEYS))
        self.profiles.set_wakeup('front', native_shadow=True)
        native = self.profiles.set_wakeup('front', event_source='native')
        self.assertEqual((native['event_source'], native['native_shadow']), ('native', False))
        self.assertFalse(any(key in self.stored() for key in SHADOW_KEYS))

    def test_time_over_or_set_before_6121_counts_as_off(self):
        now = 1_000_000.0
        active = {'native_shadow': True, 'native_shadow_until': now + 60, 'native_shadow_hours': 1}
        self.assertEqual(shadow_until(active, now), now + 60)
        self.assertIsNone(shadow_until({**active, 'native_shadow_until': now - 1}, now))      # time over
        self.assertIsNone(shadow_until({'native_shadow': True}, now))                         # before 6.12.1
        self.assertIsNone(shadow_until({**active, 'native_shadow_until': now + 7300}, now))   # clock moved back
        self.assertIsNone(shadow_until({**active, 'event_source': 'native'}, now))            # FaceID wakes
        self.assertFalse(native_settings({**active, 'native_shadow_until': now - 1}, now)['native_shadow'])

    def test_the_end_time_survives_a_restart(self):
        self.profiles.set_wakeup('front', native_shadow=True, shadow_hours=24)
        restarted = CameraProfiles(self.path)
        self.assertTrue(restarted.get('front')['native_shadow'])
        self.assertEqual(restarted.expire_shadows(), [])
        self.assertEqual(restarted.expire_shadows(now=time.time() + 86400 + 120), ['front'])
        self.assertFalse(CameraProfiles(self.path).get('front')['native_shadow'])

    def test_expiry_removes_only_shadow_keys_and_waits_for_a_running_session(self):
        self.profiles.set_wakeup('front', native_shadow=True)
        self.profiles.add_direct_camera('nvr_ch1', URL)          # FaceID wake-up: never touched
        nvr = self.stored('nvr_ch1')
        later = time.time() + 3700
        self.assertEqual(self.profiles.expire_shadows(now=later, busy={'front'}), [])
        self.assertTrue(self.stored()['native_shadow'])         # keys stay while a session runs...
        self.assertFalse(native_settings(self.stored(), later)['native_shadow'])   # ...but it is already off
        self.assertEqual(self.profiles.expire_shadows(now=later), ['front'])
        stored = self.stored()
        self.assertFalse(any(key in stored for key in SHADOW_KEYS))
        self.assertEqual((stored['observation_source'], stored['min_face_px']), ('frigate_restream', 40))
        self.assertEqual(self.stored('nvr_ch1'), nvr)
        written = self.path.stat().st_mtime_ns
        self.assertEqual(self.profiles.expire_shadows(now=later), [])                     # nothing left: no write
        self.assertEqual(self.path.stat().st_mtime_ns, written)

    def test_a_shadow_set_before_6121_is_turned_off(self):
        data = json.loads(self.path.read_text(encoding='utf-8'))
        data['front']['native_shadow'] = True                    # 6.10.0-6.12.0 format: no end time
        self.path.write_text(json.dumps(data), encoding='utf-8')
        self.assertFalse(self.profiles.get('front')['native_shadow'])
        self.assertEqual(self.profiles.expire_shadows(), ['front'])
        self.assertNotIn('native_shadow', self.stored())

    def test_expiry_stops_only_the_shadow_watcher_and_its_own_reader(self):
        processor = SimpleNamespace(camera_profiles=self.profiles,
                                    frigate=SimpleNamespace(_live_url=lambda camera: f'rtsp://127.0.0.1:8554/{camera}'))
        pool = SimpleNamespace(acquire_observation=Mock(), release_observation=Mock())
        observations = SimpleNamespace(lock=threading.RLock(), sessions={})
        source = NativeSource(observations, processor, pool=pool)
        self.profiles.set_wakeup('front', native_shadow=True)
        self.profiles.add_direct_camera('nvr_ch1', URL)
        source.sync()
        self.assertEqual(sorted(source.watchers), ['front', 'nvr_ch1'])
        observations.sessions = {'e1': {'camera': 'front'}}
        with patch('app.camera_profiles.time.time', return_value=time.time() + 3700):
            self.assertEqual(source.expire_shadows(), [])       # a session runs on front: keys stay
            source.sync()                                       # shadow counts as off: its watcher stops
            self.assertEqual(sorted(source.watchers), ['nvr_ch1'])
            pool.release_observation.assert_called_once_with('front')   # only the shadow watcher's reader
            observations.sessions = {}
            self.assertEqual(source.expire_shadows(), ['front'])
        self.assertEqual(self.profiles.get('nvr_ch1')['event_source'], 'native')


class TrustedAbsenceTests(unittest.TestCase):
    def test_empty_interval_does_not_span_missing_frames_or_reset(self):
        for reason in ('missing_frame', 'stream_generation_changed', 'backend_changed', 'trigger_error'):
            with self.subTest(reason=reason):
                w, source = watcher()
                w.frame([], SHAPE, 1, 1)
                if reason == 'missing_frame':
                    w.no_frame(1.1)
                else:
                    w.end(reason, 1.1)
                w.frame([], SHAPE, 3.1, 3.1)
                self.assertEqual(source.released, [])
                for t in (3.6, 4.1, 4.6, 5.2):
                    w.frame([], SHAPE, t, t)
                self.assertEqual(source.released, ['door'])

import test_stream_observation as stream_base

class StreamStartOutsideLockTests(unittest.TestCase):
    setUp = stream_base.StreamTests.setUp
    face = stream_base.StreamTests.face
    trigger = stream_base.StreamTests.trigger

    def test_history_row_is_written_with_the_stream_lock_free(self):
        seen = []

        def start_event(eid, camera, start_ts):
            free = []

            def probe_lock():
                got = self.m.lock.acquire(timeout=0.5)
                free.append(got)
                if got:
                    self.m.lock.release()
            probe = threading.Thread(target=probe_lock)
            probe.start(); probe.join()
            seen.append((eid, camera, free[0], eid in self.m.sessions))

        self.p.audit = Mock(start_event=Mock(side_effect=start_event))
        session = self.trigger()
        self.assertIsNotNone(session)
        # Written once, outside the lock, before the session can be found (and finished).
        self.assertEqual(seen, [('event-1', 'front', True, False)])

    def test_other_event_states_still_write_their_row_themselves(self):
        self.p.audit = Mock()
        self.p._new_event_state('plain', 'front')
        self.p.audit.start_event.assert_called_once()
        self.p.audit.start_event.reset_mock()
        self.p._new_event_state('deferred', 'front', record=False)
        self.p.audit.start_event.assert_not_called()



class FreshFrameGapTests(unittest.TestCase):
    def test_scheduler_gap_cannot_count_as_continuous_absence(self):
        w, source = watcher()
        w.frame([], SHAPE, 1, 1)
        w.frame([], SHAPE, 10, 10)
        self.assertEqual(source.released, [])
        for t in (10.5, 11, 11.5, 12):
            w.frame([], SHAPE, t, t)
        self.assertEqual(source.released, ['door'])

class ReceiptDuringSampleTests(unittest.TestCase):
    setUp = stream_base.StreamTests.setUp
    face = stream_base.StreamTests.face
    trigger = stream_base.StreamTests.trigger
    frame = stream_base.StreamTests.frame

    def test_receipt_waits_until_confirmed_sample_finishes_publication(self):
        session = self.trigger()
        for n in (1, 2):self.frame(n)
        process = self.p._process_face
        def receive_then_process(eid, st, *args, **kwargs):
            self.m.receipt({'event_id':eid,'stream_proof':dict(st['stream_proof'])}, {'state':'relay_activated'})
            self.assertIs(self.m.sessions.get(eid), session)
            self.assertTrue(self.m.processing_valid(session))
            return process(eid, st, *args, **kwargs)
        self.p._process_face = receive_then_process
        self.frame(3)
        self.assertTrue(session['st']['done'])
        self.p._publish_recognition.assert_called_once()
        self.assertNotIn(session['eid'], self.m.sessions)
        self.assertEqual(session['reason'], 'access1_relay_activated')

class MalformedDetectionTests(unittest.TestCase):
    def test_invalid_boxes_cannot_prove_an_empty_door(self):
        for box in ([float('nan'), 0, 100, 100], [0, 0, float('inf'), 100],
                    [0, 5, 100, 5], [100, 0, 10, 100], [0, 0, 100]):
            with self.subTest(box=box):
                w, source = watcher()
                w.frame([], SHAPE, 1, 1)
                w.frame([SimpleNamespace(bbox=box)], SHAPE, 1.5, 1.5)
                self.assertEqual(w.state, 'error')
                w.frame([], SHAPE, 2, 2)
                w.frame([], SHAPE, 3, 3)
                self.assertEqual(source.released, [])
