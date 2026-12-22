"""6.10.0 (from standalone S4): FaceID's own wake-up (native source), FaceID-only cameras, and the native path through
the unchanged stream pipeline."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from app import event_sources, native_source
from app.camera_profiles import CameraProfiles, native_settings
from app.native_source import NativeSource, Watcher
from app.vaapi_source import command
import test_stream_observation as stream_tests

URL = 'rtsp://admin:p%40ss@10.0.0.160:554/Streaming/Channels/101'


def face(x1, y1, x2, y2):
    return SimpleNamespace(bbox=np.array([x1, y1, x2, y2], np.float32))


class Recorder:
    """Stands in for NativeSource: records what a Watcher emits."""
    def __init__(self):
        self.sent = []
        self.released = []
        self.done = set()   # event ids the pipeline recognized
        self.observations = Mock()
        self.here = []      # per check: is each face in view a recognized person; seconds since the last one

    def release(self, camera):
        self.released.append(camera)

    def clock(self):
        return 0.0

    def recognized(self, event_id):
        return event_id in self.done

    def identity(self, event_id):
        return 'person of ' + event_id

    def present(self, camera, people, seconds):
        self.here.append(([since is None for _, since in people], round(seconds, 3)))

    def emit(self, watcher, kind, *, box=None, start_time=None, event_id=None, reason=None, image=None, seen_once=False):
        self.sent.append({'kind': kind, 'id': event_id or watcher.active, 'box': box, 'reason': reason})
        if image is not None:
            self.sent[-1]['image'] = image


def watcher(**profile):
    source = Recorder()
    return Watcher(source, 'door', URL, {'event_source': 'native', 'trigger_fps': 4.0,
                                         'roi': [0.0, 0.0, 1.0, 1.0], 'min_face_px': 40, **profile}), source


SHAPE = (1080, 1920, 3)
ONE = [face(900, 400, 1000, 520)]


class WakeRuleTest(unittest.TestCase):
    def test_local_motion_recovery_refuses_two_plausible_predecessors(self):
        w, _ = watcher(liveness_mode='local_only')
        w.frame([face(300, 400, 400, 520)], SHAPE, 0, 0)
        w.frame([face(700, 400, 800, 520)], SHAPE, .25, .25)
        self.assertEqual([p.streak for p in w.people], [0, 1])
        w.frame([face(500, 400, 600, 520)], SHAPE, .5, .5)
        self.assertEqual([p.streak for p in w.people], [0, 0, 1])

    def test_local_only_starts_separate_tracks_on_first_frame(self):
        w, source = watcher(liveness_mode='local_only')
        w.frame(ONE + [face(400, 400, 500, 520)], SHAPE, 0.0, 100.0)
        self.assertEqual([s['kind'] for s in source.sent], ['new', 'new'])
        self.assertNotEqual(source.sent[0]['id'], source.sent[1]['id'])

    def test_the_first_face_opens_one_sighting_and_every_check_moves_its_box(self):
        # 7.6.7: one loop. The first picture with a face opens the sighting and is its first sample.
        w, source = watcher()
        w.frame(ONE, SHAPE, 0.0, 100.0)
        self.assertEqual([s['kind'] for s in source.sent], ['new'])
        box = source.sent[0]['box']
        self.assertEqual(box['space'], 'stream')
        self.assertEqual(box['box'], [850.0, 340.0, 1050.0, 580.0])   # widened by half on each side
        self.assertTrue(source.sent[0]['id'].startswith('native-door-'))
        w.frame(ONE, SHAPE, 0.25, 100.25)
        w.frame(ONE, SHAPE, 0.5, 100.5)
        self.assertEqual([s['kind'] for s in source.sent], ['new', 'update', 'update'])

    def test_wake_carries_the_face_picture(self):
        w, source = watcher()
        image = np.zeros(SHAPE, np.uint8)
        w.frame(ONE, SHAPE, 0.0, 100.0, image)
        w.frame(ONE, SHAPE, 0.25, 100.25, image)
        self.assertEqual(source.sent[0]['image'].shape, (240, 200, 3))   # the widened box

    def test_checks_are_quick_until_the_person_is_recognized(self):
        w, source = watcher()
        w.reader = SimpleNamespace(gpu_decoding=True)
        self.assertEqual(w.rate(), 4.0)
        w.reader.gpu_decoding = False
        self.assertEqual(w.rate(), 2.0)
        w.frame(ONE, SHAPE, 0.0, 100.0)
        self.assertEqual(w.rate(), native_source.CONFIRM_FPS)
        w.frame([], SHAPE, 0.2, 100.2)                         # a missed face is looked for at once
        self.assertEqual(w.rate(), native_source.CONFIRM_FPS)
        source.clock = lambda: native_source.SAMPLE_SECONDS + .1    # somebody unknown stays at the door
        self.assertEqual(w.rate(), 2.0)
        source.clock = lambda: 1.0
        self.assertEqual(w.rate(), native_source.CONFIRM_FPS)
        source.done.add(w.active)
        self.assertEqual(w.rate(), 2.0)
        source.done.clear()                                    # the finished event left the memory
        self.assertEqual(w.rate(), 2.0)
        shadow, _ = watcher(event_source='frigate', native_shadow=True)
        shadow.reader = SimpleNamespace(gpu_decoding=True)
        shadow.frame(ONE, SHAPE, 0.0, 100.0)
        shadow.frame(ONE, SHAPE, 0.25, 100.25)
        self.assertEqual(shadow.rate(), 4.0)

    def test_face_outside_door_area_or_too_small_does_not_wake(self):
        w, source = watcher(roi=[0.0, 0.0, 0.3, 1.0])
        for t in (0, .25, .5):
            w.frame(ONE, SHAPE, t, t)
        w2, source2 = watcher()
        for t in (0, .25, .5):
            w2.frame([face(900, 400, 930, 430)], SHAPE, t, t)   # 30 px < 40 px
        self.assertEqual((source.sent, source2.sent), ([], []))

    def test_second_separate_face_keeps_original_sighting(self):
        w, source = watcher()
        w.frame(ONE, SHAPE, 0, 0); w.frame(ONE, SHAPE, .25, .25)
        first = source.sent[0]['id']
        second = face(100, 100, 200, 220)
        w.frame(ONE + [second], SHAPE, .5, .5)
        w.frame(ONE + [second], SHAPE, .75, .75)
        self.assertEqual(w.state, 'faces')
        self.assertEqual(len([s for s in source.sent if s['kind'] == 'new']), 2)
        self.assertFalse(any(s['kind'] == 'end' and s['id'] == first for s in source.sent))

    def test_ends_after_two_seconds_of_frames_without_a_face(self):
        w, source = watcher()
        w.frame(ONE, SHAPE, 0, 0); w.frame(ONE, SHAPE, .25, .25)
        w.frame([], SHAPE, 1.5, 1.5)
        self.assertEqual([s['kind'] for s in source.sent], ['new', 'update'])
        w.frame([], SHAPE, 2.3, 2.3)
        self.assertEqual((source.sent[-1]['kind'], source.sent[-1]['reason']), ('end', 'face_left'))

    def test_frozen_stream_ends_the_sighting_at_once(self):
        w, source = watcher()
        w.frame(ONE, SHAPE, 0, 0); w.frame(ONE, SHAPE, .25, .25)
        w.no_frame(.9)
        self.assertEqual([s['kind'] for s in source.sent], ['new', 'update'])
        w.no_frame(1.3)
        self.assertEqual((source.sent[-1]['kind'], source.sent[-1]['reason'], w.state),
                         ('end', 'stream_unavailable', 'unavailable'))

    def test_no_new_wake_for_five_seconds_after_a_recognized_event(self):
        # 6.10.2: looking away and back right after recognition opens no new event when configured.
        w, source = watcher(rewake_seconds=5)
        w.frame(ONE, SHAPE, 0, 0); w.frame(ONE, SHAPE, .25, .25)
        first = source.sent[0]['id']
        source.done.add(first)
        w.frame([], SHAPE, 2.3, 2.3)                       # face left: event ends
        for t in (2.5, 3.0, 4.0, 7.0):
            w.frame(ONE, SHAPE, t, t)
        self.assertEqual([s['kind'] for s in source.sent], ['new', 'update', 'end'])
        w.frame(ONE, SHAPE, 7.4, 7.4)                      # 5 s after the end: wakes again
        self.assertEqual(source.sent[-1]['kind'], 'new')
        self.assertNotEqual(source.sent[-1]['id'], first)

    def test_an_unrecognized_event_does_not_delay_the_next_wake(self):
        w, source = watcher()
        w.frame(ONE, SHAPE, 0, 0); w.frame(ONE, SHAPE, .25, .25)
        w.frame([], SHAPE, 2.3, 2.3)
        w.frame(ONE, SHAPE, 2.5, 2.5)
        self.assertEqual([s['kind'] for s in source.sent], ['new', 'update', 'end', 'new'])

    def test_idle_rate_defaults_to_two_checks_per_second(self):
        w, _ = watcher(trigger_fps=None)
        w.reader = SimpleNamespace(gpu_decoding=True)
        self.assertEqual(w.rate(), 2.0)

    def test_shadow_only_reports_the_wake(self):
        w, source = watcher(event_source='frigate', native_shadow=True)
        self.assertTrue(w.shadow)
        w.frame(ONE, SHAPE, 0, 50.0); w.frame(ONE, SHAPE, .25, 50.25)    # the same rule as the real trigger
        w.frame([], SHAPE, 5, 55)
        self.assertEqual([s['kind'] for s in source.sent], ['new'])
        self.assertEqual(source.sent[0]['id'], 'native-door-50000')
        self.assertEqual(w.report()['wakes'], 1)


class ProfilesTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.profiles = CameraProfiles(self.root / 'camera_profiles.json')

    def test_faceid_only_camera_keeps_its_address_private(self):
        profile = self.profiles.add_direct_camera('nvr_ch1', URL)
        self.assertEqual((profile['event_source'], profile['observation_source'], profile['trust_local_video_network'],
                          profile['direct_rtsp_configured'], profile['native_shadow']),
                         ('native', 'direct_rtsp', True, True, False))
        self.assertNotIn('p%40ss', json.dumps(self.profiles.all()))
        self.assertNotIn('p%40ss', json.dumps(self.profiles.get('nvr_ch1')))
        self.assertEqual(self.profiles.observation_config('nvr_ch1')[1], URL)
        self.assertEqual(self.profiles.direct_cameras(), ['nvr_ch1'])
        with self.assertRaises(ValueError):
            self.profiles.add_direct_camera('bad', 'rtsp://user:pw@8.8.8.8/x')   # public address refused

    def test_wakeup_choice_is_validated_and_survives_a_studio_save(self):
        self.profiles.update('front', min_face_px=40, role='entry', observation_source='frigate_restream')
        self.assertEqual(self.profiles.get('front')['event_source'], 'frigate')
        self.profiles.set_wakeup('front', native_shadow=True, trigger_fps=2)
        self.profiles.update('front', min_face_px=48, role='entry')
        self.assertEqual((self.profiles.get('front')['native_shadow'], self.profiles.get('front')['trigger_fps']), (True, 2.0))
        changed = self.profiles.set_wakeup('front', event_source='native')
        self.assertEqual((changed['event_source'], changed['native_shadow']), ('native', False))
        for bad in ({'event_source': 'motion'}, {'trigger_fps': 20}, {'native_shadow': 'yes'}):
            with self.assertRaises(ValueError):
                self.profiles.set_wakeup('front', **bad)
        with self.assertRaises(LookupError):
            self.profiles.set_wakeup('nobody', event_source='native')
        self.profiles.update('snap', min_face_px=40, role='entry')
        with self.assertRaises(ValueError):
            self.profiles.set_wakeup('snap', event_source='native')    # snapshots have no stream

    def test_only_faceid_only_cameras_can_be_removed(self):
        self.profiles.add_direct_camera('nvr_ch1', URL)
        self.profiles.update('front', min_face_px=40, role='entry')
        with self.assertRaises(LookupError):
            self.profiles.remove_direct_camera('front')
        with self.assertRaises(ValueError):
            self.profiles.add_direct_camera('front', URL)
        self.profiles.remove_direct_camera('nvr_ch1')
        self.assertNotIn('nvr_ch1', self.profiles.all())

    def test_settings_default_to_frigate(self):
        self.assertEqual(native_settings({}), {'event_source': 'frigate', 'native_shadow': False, 'trigger_fps': 2.0,
                                               'direct_camera': False, 'rewake_seconds': 0.0,
                                               'native_shadow_until': None, 'native_shadow_hours': None})   # 6.10.2: 2 checks per second idle
        self.assertEqual(native_settings({'event_source': 'x', 'trigger_fps': 0, 'native_shadow': 1})['event_source'], 'frigate')
    def test_back_to_frigate_leaves_the_file_as_before(self):
        self.profiles.update('front', min_face_px=40, role='entry', observation_source='frigate_restream')
        before = self.profiles.all()['front']
        self.profiles.set_wakeup('front', native_shadow=True)
        self.profiles.set_wakeup('front', event_source='native')
        self.profiles.set_wakeup('front', event_source='frigate', native_shadow=False)
        self.assertEqual(self.profiles.all()['front'], before)

    def test_faceid_only_camera_survives_a_studio_save_and_stays_native(self):
        self.profiles.add_direct_camera('nvr_ch1', URL)
        self.profiles.update('nvr_ch1', min_face_px=48, role='entry')
        profile = self.profiles.get('nvr_ch1')
        self.assertEqual((profile['direct_camera'], profile['event_source']), (True, 'native'))
        self.assertEqual(self.profiles.observation_config('nvr_ch1')[1], URL)
        with self.assertRaises(ValueError):
            self.profiles.set_wakeup('nvr_ch1', event_source='frigate')   # no Frigate events for it
        with self.assertRaises(ValueError):
            self.profiles.add_direct_camera('bad/name', URL)


class SourceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.profiles = CameraProfiles(Path(self.temp.name) / 'p.json')
        self.processor = SimpleNamespace(camera_profiles=self.profiles,
                                         frigate=SimpleNamespace(_live_url=lambda camera: f'rtsp://127.0.0.1:8554/{camera}'))
        self.pool = SimpleNamespace(acquire_observation=Mock(return_value='reader'), release_observation=Mock())
        self.source = NativeSource(Mock(), self.processor, pool=self.pool)

    def test_watches_native_and_shadow_cameras_only(self):
        self.profiles.add_direct_camera('nvr_ch1', URL)
        self.profiles.update('front', min_face_px=40, role='entry', observation_source='frigate_restream',
                             trust_local_video_network=True)
        self.profiles.update('side', min_face_px=40, role='entry', observation_source='frigate_restream',
                             trust_local_video_network=True)
        self.profiles.set_wakeup('front', native_shadow=True)
        self.profiles.set_enabled('side', False)
        wanted = self.source.wanted()
        self.assertEqual(sorted(wanted), ['front', 'nvr_ch1'])
        self.assertEqual((wanted['nvr_ch1'][0], wanted['front'][0]), (URL, 'rtsp://127.0.0.1:8554/front'))
        self.source.sync()
        self.assertEqual((self.source.watchers['nvr_ch1'].shadow, self.source.watchers['front'].shadow), (False, True))
        self.source.watchers['nvr_ch1'].reader = 'reader'
        self.assertEqual(self.source.reader('nvr_ch1', URL), 'reader')
        self.assertIsNone(self.source.reader('nvr_ch1', 'rtsp://10.0.0.160/other'))
        self.assertIsNone(self.source.reader('front', 'rtsp://127.0.0.1:8554/front'))   # shadow: Frigate media
        self.profiles.remove_direct_camera('nvr_ch1')
        self.source.sync()
        self.assertNotIn('nvr_ch1', self.source.watchers)
        self.pool.release_observation.assert_called_with('nvr_ch1')

    def test_at_most_three_cameras(self):
        for n in range(3):
            self.profiles.add_direct_camera(f'nvr_ch{n}', URL)
        with self.assertRaises(ValueError):
            self.profiles.add_direct_camera('nvr_ch3', URL)
        self.assertEqual(len(self.source.wanted()), native_source.MAX_CAMERAS)


class NativePipelineTest(unittest.TestCase):
    """The stream observer's own fixture, with the camera woken by FaceID instead of Frigate."""
    _base = stream_tests.StreamTests
    setUp, face, frame = _base.setUp, _base.face, _base.frame

    def native_sighting(self, eid='native-front-1', kind='new', **extra):
        now = time.time()
        sight = event_sources.sighting(source='native', event_id=eid, camera='front', kind=kind, start_time=now,
                                       ended=kind == 'end',
                                       box={'box': [0.0, 0.0, 100.0, 100.0], 'frame_time': now, 'space': 'stream'})
        sight.update(extra)
        self.m.sighting(sight)
        return self.m.sessions.get(eid)

    def use_native(self):
        self.profiles.set_wakeup('front', event_source='native')
        self.m.native.reader = Mock(return_value=self.reader)

    def _local_watcher(self):
        self.profiles.update('front', min_face_px=24, role='entry', observation_source='frigate_restream',
                             trust_local_video_network=True, liveness_mode='local_only')
        self.use_native()
        w = Watcher(self.m.native, 'front', URL, self.profiles.get('front'))
        w.reader = self.reader
        return w

    def _deliver_local(self, w, n, x):
        now = time.monotonic()
        self.reader.record = dict(sequence=n, generation=1, arrived=now, pts_ms=1000+n*250,
                                  image=np.full((100, 640, 3), n, np.uint8))
        w._dispatch_detection(self.reader.record, [self.face(n, bbox=[x, 10, x+45, 80])], 0, self.engine, now)

    def _moving_walker(self, *, other=False, interrupted=False, competitor=False, distant=False):
        # One second separates the two GPU detections. The intermediate
        # decoded frames are spatial hints, not eligible identity samples.
        w = self._local_watcher()
        self.engine.native_device = 'GPU.0'
        start = time.monotonic()
        if distant:
            self.gallery.match_candidates.side_effect = [
                [('alice','Alice',.35),('other','Other',.1)],
                [('alice','Alice',.9),('other','Other',.1)]]
        rng = np.random.default_rng(758)
        texture = rng.integers(0, 255, (70, 45), dtype=np.uint8)
        path = []
        for i in range(9):
            x = 10 + 30*i
            frame = np.zeros((100, 640), np.uint8)
            frame[10:80, x:x+45] = texture
            if interrupted and i == 4:
                frame[:] = 0
            if competitor and i == 4:
                frame[10:80, x-60:x-15] = texture
            path.append((start+i/8, frame))

        class MotionReader(SimpleNamespace):
            gpu_decoding = True

            def motion_path(self, previous, arrival, generation):
                return path

            def frame_record(self):
                return self.record

        self.reader = w.reader = MotionReader(generation=1)
        self.m.native.reader.return_value = self.reader
        self.m.native.wall = lambda: time.time()
        self.m.native.clock = lambda: time.monotonic()
        for n in (0, 8):
            now, image = path[n]
            x = 10 + 30*n
            record = dict(sequence=n+1, generation=1, arrived=now, pts_ms=1000+n*125,
                          image=np.repeat(image[:, :, None], 3, axis=2))
            self.reader.record = record
            face = self.face(n+1, bbox=[x, 10, x+45, 80], other=other and n == 8)
            with patch('time.monotonic', return_value=now), patch('time.time', return_value=1700000000+n/8):
                w._dispatch_detection(record, [face], 0, self.engine, now)
                if not n and not distant:
                    self.assertTrue(w._pending(w.people[0]))
                    self.assertEqual(w._priority_candidates(), w.people)
                    w.people[0].priority_used = True
                    self.assertFalse(w._priority_candidates())
        self.assertTrue(self.integration._queue.empty())
        self.p._publish_recognition.assert_not_called()
        return w, [self.m.sessions[p.event]['st'] for p in w.people]

    def _approach(self, old, new, duration, *, replace=False, interrupt=False, small=False):
        import cv2
        from app.live_frames import LiveFrameReader

        w = self._local_watcher()
        self.engine.native_device = 'GPU.0'
        if small:
            original = self.m._quality
            self.m._quality = lambda image, face, **kw: (original(image, face, **kw)
                if face.bbox[2]-face.bbox[0] >= new else SimpleNamespace(usable=False, face_px=old))
        start = time.monotonic()
        texture = np.random.default_rng(11).integers(0, 256, (12, 10, 3), dtype=np.uint8)
        path = []

        class MotionReader(SimpleNamespace):
            gpu_decoding = True

            def motion_path(self, previous, arrival, generation):
                return path

            def frame_record(self):
                return self.record

        self.reader = w.reader = MotionReader(generation=1)
        self.m.native.reader.return_value = self.reader
        self.m.native.clock = lambda: time.monotonic()
        self.m.native.wall = lambda: time.time()
        for i in range(10):
            step = min(i, 8)
            t = duration * step/8 + (.4 if i == 9 else 0)
            size = round(old + (new-old)*step/8)
            x, y = 500 + 24*step, 390 + 6*step
            a, b = x-size//2, y-round(.6*size)
            c, d = a+size, y+round(.6*size)
            image = np.full((1080, 1920, 3), 100+i, np.uint8)
            if not interrupt or i != 4:
                image[b:d, a:c] = cv2.resize(texture, (c-a, d-b), interpolation=cv2.INTER_CUBIC)
            now = start + t
            path.append((now, LiveFrameReader._motion_preview(image)))
            if i not in (0, 8, 9):
                continue
            self.reader.record = dict(sequence=i+1, generation=1, arrived=now, pts_ms=1000+t*1000, image=image)
            face = self.face(i+1, bbox=[a,b,c,d], other=replace and i > 0)
            with patch('time.monotonic', return_value=now), patch('time.perf_counter', return_value=now), \
                    patch('time.time', return_value=1700000000+t):
                w._dispatch_detection(self.reader.record, [face], 0, self.engine, now)
                if i == 0:
                    self.assertEqual(w._pending(w.people[0]), not small)
                    w.people[0].priority_used = True
                if i == 8:
                    self.assertFalse(any(s['st']['done'] for s in self.m.sessions.values()))
                    self.assertTrue(w._priority_candidates())
        self.assertTrue(self.integration._queue.empty())
        self.p._publish_recognition.assert_not_called()
        return w

    def test_large_scale_step_needs_full_path_and_two_fresh_votes(self):
        w = self._approach(55, 104, .89)
        self.assertEqual(w.wakes, 1)
        self.assertEqual(self.m.sessions[w.active]['st']['final_decision'].confirmations, 2)

    def test_large_scale_step_cannot_cross_interruption(self):
        interrupted = self._approach(55, 104, .89, interrupt=True)
        self.assertEqual(interrupted.wakes, 2)

    def test_small_unusable_face_can_start_clock_without_starting_identity(self):
        w = self._approach(42, 59, .8742, small=True)
        self.assertEqual(w.wakes, 1)
        state = self.m.sessions[w.active]['st']
        self.assertEqual(state['attempts'], 2)
        self.assertEqual(state['final_decision'].confirmations, 2)
        self.assertEqual(self.p.performance()['native_detection_to_recognition']['front']['p50_ms'], 1274.2)

    def test_growing_walker_keeps_visit_clock_but_needs_two_new_frames(self):
        w = self._approach(43, 64, .7797)
        self.assertEqual(w.wakes, 1)
        state = self.m.sessions[w.active]['st']
        self.assertEqual(state['final_decision'].confirmations, 2)
        self.assertEqual(state['attempts'], 3)
        report = self.p.performance()
        for stage, expected in [('detection',1179.7), ('rebound',400), ('candidate',400)]:
            self.assertEqual(report['native_'+stage+'_to_recognition']['front'],
                             dict(samples=1, p50_ms=expected, p95_ms=expected))

    def test_small_preview_growth_does_not_join_different_embeddings(self):
        w = self._approach(46, 59, .7196, replace=True)
        self.assertEqual(w.wakes, 1)
        self.assertEqual(self.m.sessions[w.active]['st']['final_decision'].confirmations, 2)
        self.assertEqual(self.p.performance()['native_detection_to_recognition']['front']['p50_ms'], 1119.6)

    def test_interrupted_approach_starts_independent_clocks(self):
        w = self._approach(43, 64, .7797, interrupt=True)
        self.assertEqual(w.wakes, 2)
        report = self.p.performance()
        self.assertEqual(report['native_detection_to_recognition']['front']['p50_ms'], 400)
        self.assertFalse(report.get('native_rebound_to_recognition'))

    def test_verified_motion_keeps_one_distant_event_without_converting_weak_vote(self):
        w, states = self._moving_walker(distant=True)
        self.assertEqual(w.wakes, 1)
        self.assertEqual(states[0]['attempts'], 2)
        self.assertFalse(states[0]['done'])
        self.assertTrue(w._pending(w.people[0]))

    def test_lone_walker_motion_path_uses_only_two_real_detections(self):
        w, states = self._moving_walker()
        self.assertEqual(len(states), 1)
        self.assertEqual(states[0]['attempts'], 2)
        self.assertEqual(states[0]['best_person'], 'Alice')
        self.assertEqual(states[0]['final_decision'].confirmations, 2)
        self.assertFalse(w._pending(w.people[0]))

    def test_motion_cannot_override_embedding_disagreement_even_with_same_gallery_hit(self):
        _, states = self._moving_walker(other=True)
        self.assertEqual(len(states), 1)
        self.assertFalse(states[0]['done'])
        self.assertEqual(len(states[0]['decision'].observations), 1)

    def test_no_motion_recovery_over_blank_intermediate_frame(self):
        _, states = self._moving_walker(interrupted=True)
        self.assertEqual(len(states), 2)
        self.assertFalse(any(s['done'] for s in states))

    def test_no_motion_recovery_when_two_patches_match(self):
        _, states = self._moving_walker(competitor=True)
        self.assertEqual(len(states), 2)
        self.assertFalse(any(s['done'] for s in states))

    def test_local_overlapping_confirmations_are_one_visit_and_one_timing(self):
        from app.audit import AuditStore
        w = self._local_watcher()
        self.p.audit = AuditStore(self.root/'local.db')
        for n,x in enumerate((5, 6, 405, 406), 1):
            self._deliver_local(w,n,x)
        states = [self.m.sessions[p.event]['st'] for p in w.people]
        self.assertEqual([s['best_person'] for s in states], ['Alice','Alice'])
        self.assertEqual(states[1]['recognition_occurrence'], 'presence_update')
        self.assertEqual(states[1]['visit_event_id'], w.people[0].event)
        for person, state in zip(w.people, states):
            event = self.p.audit.event_detail(person.event)['event']
            self.assertEqual(event['picture_ts'], state['best_recognized'][state['final_decision'].slug]['taken'])
            self.assertGreaterEqual(event['recognition_ts'], event['picture_ts'])
        self.assertEqual(self.p.performance()['native_live_to_recognition']['front']['samples'], 1)
        self.assertEqual(len(self.p.audit.recent()), 1)
        self.assertEqual(len(self.p.audit.recent(include_presence_updates=True)), 2)
        self.p.dispatcher = Mock()
        self.p._publish_person_state = Mock()
        w.end('face_left')
        self.p._finalize_events(time.time()+60)
        self.p.dispatcher.dispatch.assert_not_called()
        self.p._publish_person_state.assert_not_called()
        self.assertEqual(len(self.p.audit.recent()), 1)
        self.assertEqual(self.p.audit.recent()[0]['visit_count'], 2)
        self.assertFalse(self.m.native.claims)
        self.assertTrue(self.integration._queue.empty())
        self.p._publish_recognition.assert_not_called()

    def test_local_two_people_share_gpu_turn_but_keep_separate_identities(self):
        w = self._local_watcher()
        self.engine.native_device = 'GPU.0'
        self.reader.gpu_decoding = True
        self.engine.supports_embedding_timing = True
        self.engine.embed_local_pair = Mock(return_value=[
            dict(embedding_compute=.1, embedding_scheduler_wait=.2),
            dict(embedding_compute=.1, embedding_scheduler_wait=0)])
        self.engine.embed_face = Mock(side_effect=AssertionError('unexpected single call'))
        self.gallery.match_candidates.side_effect = lambda emb,limit: (
            [('a','Alice',.9),('b','Bob',.1)] if emb[0]>emb[1] else [('b','Bob',.9),('a','Alice',.1)])
        for n in (1,2):
            now = time.monotonic()
            self.reader.record = dict(sequence=n, generation=1, arrived=now, pts_ms=1000+n*250,
                                      image=np.full((100, 300, 3), n, np.uint8), detection_compute_ms=200)
            faces = [self.face(n, bbox=[5,10,50,80]), self.face(n,bbox=[158,10,203,80],other=True)]
            w._dispatch_detection(self.reader.record, faces, 0, self.engine, now)
        self.assertEqual(self.engine.embed_local_pair.call_count, 2)
        self.assertEqual([s['st']['best_person'] for s in self.m.sessions.values()], ['Alice','Bob'])
        self.assertEqual(self.p.performance()['native_model_wait']['p50_ms'], 200)
        self.assertEqual(self.p.performance()['native_model_compute']['p50_ms'], 400)
        self.assertTrue(self.integration._queue.empty())

    def test_local_visits_reset_on_absence_and_do_not_link_cameras_or_people(self):
        native = self.m.native
        self.assertEqual(native.local_visit('a','alice','id1',1), 'id1')
        self.assertEqual(native.local_visit('b','alice','id2',1), 'id2')
        self.assertEqual(native.local_visit('a','bob','id3',1), 'id3')
        self.assertEqual(native.local_visit('a','alice','id4',3), 'id1')
        native.release('a')
        self.assertEqual(native.local_visit('a','alice','id5',4), 'id5')
        self.assertEqual(native.local_visit('a','alice','id6',10), 'id6')

    def test_local_late_start_retries_on_fresh_frame_without_reusing_stale_evidence(self):
        w = self._local_watcher()
        self.assertIsNone(self.native_sighting(local_arrival=time.monotonic()-2))
        w.last_frame_at = time.monotonic()
        self.m.native.emit(w, 'update', event_id='native-front-1',
                           box={'box':[0,0,90,90], 'space':'stream', 'frame_time':time.time()})
        current = self.m.sessions['native-front-1']
        self.assertTrue(current['direct_local'])
        self.assertEqual(current['st']['attempts'],0)
        self.assertFalse(current['st']['done'])

    def test_local_history_writer_does_not_stall_recognition(self):
        import threading
        from app.audit import AuditStore
        w = self._local_watcher()
        self.p.audit = AuditStore(self.root/'async.db')
        self.p.audit_async = True
        original = self.p.audit.start_event
        entered, release = threading.Event(), threading.Event()
        def slow(*args):
            entered.set()
            release.wait(2)
            original(*args)
        self.p.audit.start_event = slow
        try:
            start = time.monotonic()
            self._deliver_local(w,1,10)
            self.assertTrue(entered.wait(1))
            self._deliver_local(w,2,11)
            self.assertTrue(self.m.sessions[w.active]['st']['done'])
            self.assertLess(time.monotonic()-start, 1)
        finally:
            release.set()
            self.p._audit_flush()
            self.p._audit_writer().shutdown(wait=True)
        self.assertTrue(self.p.audit.was_finalized(w.active))
        for key in ('native_history_start','native_history_queue','native_history_lookup','native_start_lock',
                    'native_first_usable_frame','native_first_attempt'):
            self.assertEqual(self.p.performance()[key]['samples'],1)
        # A committed event must still be rejected while another writer is busy.
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=1) as pool, self.p.audit._lock:
            sight = dict(local_arrival=time.monotonic(), source='native')
            self.assertTrue(pool.submit(self.m._was_finalized, sight, w.active).result(timeout=1))
            self.assertFalse(pool.submit(self.m._was_finalized, sight, 'new').result(timeout=1))

    def test_direct_frame_records_wait_and_compute_once_for_two_faces(self):
        self.profiles.update('front', min_face_px=24, role='entry', observation_source='frigate_restream',
                             trust_local_video_network=True, liveness_mode='local_only')
        self.use_native()
        w = Watcher(self.m.native, 'front', URL, self.profiles.get('front'))
        w.reader = self.reader
        self.engine.supports_embedding_timing = True
        def embed(image, face, timings):
            timings.update(embedding_compute=.02, embedding_scheduler_wait=.003)
        self.engine.embed_face = embed
        now = time.monotonic()
        self.reader.record = dict(sequence=1, generation=1, arrived=now, pts_ms=1000,
                                  detection_compute_ms=70., detection_scheduler_wait_ms=5.,
                                  image=np.full((100, 260, 3), 2, np.uint8))
        faces = [self.face(1, bbox=[5,10,50,80]), self.face(1,bbox=[158,10,203,80],other=True)]
        w._dispatch_detection(self.reader.record, faces, 0, self.engine, now)
        report = self.p.performance()
        self.assertEqual(report['native_model_compute'], dict(samples=1,p50_ms=110,p95_ms=110))
        self.assertEqual(report['native_model_wait'], dict(samples=1,p50_ms=11,p95_ms=11))
        self.assertEqual(report['native_live_to_recognition'], {})
        self.assertTrue(self.integration._queue.empty())

    def test_local_walker_moves_past_held_sighting_without_splitting(self):
        self.profiles.update('front', min_face_px=24, role='entry', observation_source='frigate_restream',
                             trust_local_video_network=True, liveness_mode='local_only')
        self.use_native()
        w = Watcher(self.m.native, 'front', URL, self.profiles.get('front'))
        w.reader = self.reader
        def dispatch(n, xs):
            now = time.monotonic()
            self.reader.record = dict(sequence=n, generation=1, arrived=now, pts_ms=1000+n*250,
                                      image=np.full((100, 640, 3), n, np.uint8))
            faces = [self.face(n, bbox=[x, 10, x+45, 80]) for x in xs]
            w._dispatch_detection(self.reader.record, faces, 0, self.engine, now)
        dispatch(1, [5])
        old = self.m.sessions[w.active]['st']
        dispatch(2, [])
        dispatch(3, [320])
        current = self.m.sessions[w.people[-1].event]['st']
        self.assertFalse(current['done'])
        dispatch(4, [405])
        self.assertEqual(w.wakes, 2)
        self.assertFalse(old['done'])
        self.assertEqual(current['attempts'], 2)
        self.assertEqual(current['best_person'], 'Alice')
        self.assertTrue(self.integration._queue.empty())
        self.p._publish_recognition.assert_not_called()

    def test_local_unassigned_face_cannot_open_a_secondary_identity(self):
        self.profiles.update('front', min_face_px=24, role='entry', observation_source='frigate_restream',
                             trust_local_video_network=True, liveness_mode='local_only')
        self.use_native()
        w = Watcher(self.m.native, 'front', URL, self.profiles.get('front'))
        w.reader = self.reader
        with patch.object(self.m, '_box_face', return_value=None), patch.object(self.m, '_camera_face') as fallback, \
                patch('app.stream_observation.ANCHOR_REFRESH_INTERVAL', 0):
            for n in (1, 2):
                now = time.monotonic()
                self.reader.record = dict(sequence=n, generation=1, arrived=now, pts_ms=1000+n*250,
                                          image=np.full((100, 260, 3), n, np.uint8))
                w._dispatch_detection(self.reader.record, [self.face(n)], 0, self.engine, now)
            self.assertEqual(w.wakes, 1)
            self.assertEqual(self.m.sessions[w.active]['st']['attempts'], 0)
            fallback.assert_not_called()

    def test_local_walker_uses_trigger_and_next_distinct_frame_without_redetection(self):
        self.profiles.update('front', min_face_px=24, role='entry', observation_source='frigate_restream',
                             trust_local_video_network=True, liveness_mode='local_only')
        self.use_native()
        w = Watcher(self.m.native, 'front', URL, self.profiles.get('front'))
        w.reader = self.reader
        self.engine.detect_faces = Mock(side_effect=AssertionError('duplicate detector'))
        def dispatch(n, x, pixels):
            now = time.monotonic()
            self.reader.record = dict(sequence=n, generation=1, arrived=now, pts_ms=1000+n*250,
                                      image=np.full((100, 260, 3), pixels, np.uint8))
            w._dispatch_detection(self.reader.record, [self.face(n, bbox=[x, 10, x+45, 80])], 0, self.engine, now)
        dispatch(1, 5, 1)
        st = self.m.sessions[w.active]['st']
        self.assertEqual(st['attempts'], 1)
        self.assertFalse(st['done'])
        dispatch(2, 5, 1)
        self.assertEqual(st['attempts'], 1)
        dispatch(3, 78, 3)
        self.assertFalse(st['done'])  # duplicate reset consensus
        dispatch(4, 152, 4)
        self.assertEqual(len(self.m.sessions), 1)
        self.assertEqual(st['best_person'], 'Alice')
        self.engine.detect_faces.assert_not_called()
        self.p.liveness.analyze.assert_not_called()
        self.p._publish_recognition.assert_not_called()
        self.assertTrue(self.integration._queue.empty())

    def test_local_only_confirms_identity_without_liveness_or_external_actions(self):
        self.profiles.update('front', min_face_px=24, role='entry', observation_source='frigate_restream',
                             trust_local_video_network=True, liveness_mode='local_only')
        self.use_native()
        from app.audit import AuditStore
        self.p.audit = AuditStore(self.root/'local.db')
        session = self.native_sighting()
        self.frame(1)
        self.assertFalse(session['st']['done'])
        self.frame(2)
        self.assertTrue(session['st']['done'])
        self.assertEqual(session['st']['best_person'], 'Alice')
        self.p.liveness.analyze.assert_not_called()
        self.p._publish_recognition.assert_not_called()
        self.p._publish_notification.assert_not_called()
        self.assertTrue(self.integration._queue.empty())

    def test_native_event_runs_the_normal_pipeline_on_the_native_reader(self):
        self.use_native()
        self.m.online = False   # no MQTT, no Frigate: native events do not depend on them
        session = self.native_sighting()
        self.assertEqual((session['source'], session['st'].get('native_event')), ('native', True))
        self.m.native.reader.assert_called_once_with('front', 'rtsp://frigate:8554/front')
        self.frigate.live_frames.acquire_observation.assert_not_called()
        for n in (1, 2, 3):
            self.frame(n)
        self.assertTrue(session['st']['done'])
        event = self.integration._queue.get_nowait()
        self.assertEqual((event['camera'], event['evidence_source']), ('front', 'bounded_local_stream'))
        self.assertEqual(session.get('anchor_attempts'), 0)   # no Frigate anchor fetch

    def test_capture_names_the_faceid_box(self):
        # 6.10.1: the capture calls a FaceID wake-up box faceid_box (label only, same matching).
        self.use_native()
        with patch('app.stream_observation.capture_emit') as emit:
            session = self.native_sighting()
            for n in (1, 2, 3):
                self.frame(n)
        rules = [call.kwargs.get('association_rule') for call in emit.call_args_list if call.args[3] == 'association_box']
        self.assertTrue(rules)
        self.assertEqual(set(rules), {'faceid_box'})
        self.assertTrue(session['st']['done'])

    def test_wake_picture_becomes_the_event_picture(self):
        self.use_native()
        self.p.audit = Mock()
        self.p._audit_later = lambda write, *args, **kwargs: write(
            *args, **{key: value for key, value in kwargs.items() if not key.startswith('_')})
        picture = np.zeros((40, 30, 3), np.uint8)
        self.native_sighting(image=picture)
        # 7.6.11: provisional, so a late one never replaces the recognition's picture.
        self.p.audit.save_evidence.assert_called_once_with('native-front-1', picture, provisional=True)

    def test_two_faces_give_no_identity(self):
        self.use_native()
        session = self.native_sighting()
        for n in (1, 2, 3):
            self.frame(n, [self.face(n), self.face(n, bbox=[10, 10, 50, 50])])
        self.assertFalse(session['st'].get('done'))
        self.assertTrue(self.integration._queue.empty())

    def test_frigate_outage_keeps_native_sessions_and_end_carries_the_reason(self):
        self.use_native()
        self.native_sighting()
        self.m.set_online(False)
        self.assertIn('native-front-1', self.m.sessions)
        self.native_sighting(kind='end', reason='second_face')
        self.assertNotIn('native-front-1', self.m.sessions)
        self.assertEqual(self.m.completed[-1]['reason'], 'second_face')
        self.frigate.live_frames.release_observation.assert_not_called()   # the native source owns the reader

    def test_frigate_event_on_a_native_camera_is_skipped(self):
        self.use_native()
        stream_tests.StreamTests.trigger(self)
        self.assertNotIn('event-1', self.m.sessions)


class SetupApiTest(unittest.TestCase):
    def setUp(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app import setup_api
        from app.access1_admin import require_setup_admin
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.profiles = CameraProfiles(root / 'camera_profiles.json')
        self.profiles.update('front', min_face_px=40, role='entry', observation_source='frigate_restream',
                             trust_local_video_network=True)
        running = SimpleNamespace(is_set=Mock(return_value=True))
        native = SimpleNamespace(sync=Mock(), report=Mock(return_value={}), running=running)
        frigate = SimpleNamespace(config=Mock(return_value={'cameras': {'front': {}, 'garage': {}}}))
        processor = SimpleNamespace(frigate=frigate, camera_profiles=self.profiles,
                                    stream_observations=SimpleNamespace(native=native))
        self.native = native
        app = FastAPI()
        setup_api.register(app, {}, None, None, processor, root)
        app.dependency_overrides[require_setup_admin] = lambda: 'a' * 32
        self.client = TestClient(app)

    def post(self, path, body):
        return self.client.post(path, json=body, headers={'X-FaceID-Setup': '1'})

    def test_faceid_only_camera_add_and_remove(self):
        self.assertEqual(self.post('/api/setup/native', {'name': 'nvr_ch1', 'url': URL}).json(), {'camera': 'nvr_ch1'})
        self.assertEqual(self.post('/api/setup/native', {'name': 'garage', 'url': URL}).status_code, 409)
        self.assertEqual(self.post('/api/setup/native', {'name': 'x', 'url': 'rtsp://a:b@8.8.8.8/x'}).status_code, 400)
        status = self.client.get('/api/setup/native').json()
        self.assertEqual(status['direct_cameras'], ['nvr_ch1'])
        self.assertEqual(status['wakeup']['front']['event_source'], 'frigate')
        self.assertNotIn('p%40ss', json.dumps(status))
        self.native.sync.assert_called()
        self.assertEqual(self.client.delete('/api/setup/native/nvr_ch1', headers={'X-FaceID-Setup': '1'}).status_code, 200)
        self.assertEqual(self.client.delete('/api/setup/native/front', headers={'X-FaceID-Setup': '1'}).status_code, 404)

    def test_capacity_and_delay_through_setup_api(self):
        for name in ('a', 'b', 'c'):
            self.assertEqual(self.post('/api/setup/native', {'name': name, 'url': URL}).status_code, 200)
        conflict = self.post('/api/setup/cameras/front/wakeup', {'event_source': 'frigate', 'native_shadow': True})
        self.assertEqual(conflict.status_code, 400)
        self.assertIn('3 cameras', conflict.json()['detail'])
        self.assertEqual(self.post('/api/setup/cameras/b/wakeup', {'rewake_seconds': 5}).status_code, 200)
        for invalid in (31, -1, True):
            self.assertEqual(self.post('/api/setup/cameras/b/wakeup', {'rewake_seconds': invalid}).status_code, 400)
        status = self.client.get('/api/setup/native').json()
        self.assertEqual(status['max_cameras'], 3)
        self.assertEqual(status['wakeup']['b']['rewake_seconds'], 5)
        self.assertEqual(status['wakeup']['a']['rewake_seconds'], 0)

    def test_wakeup_choice(self):
        result = self.post('/api/setup/cameras/front/wakeup', {'native_shadow': True})
        payload = result.json()
        until = payload.pop('native_shadow_until')
        self.assertGreater(until, time.time() + 3500)
        self.assertLess(until, time.time() + 3700)
        self.assertEqual(payload, {'camera': 'front', 'event_source': 'frigate', 'native_shadow': True,
                                  'trigger_fps': 2.0, 'rewake_seconds': 0.0, 'native_shadow_hours': 1})
        self.assertEqual(self.post('/api/setup/cameras/front/wakeup', {'event_source': 'x'}).status_code, 400)
        self.assertEqual(self.post('/api/setup/cameras/none/wakeup', {'event_source': 'native'}).status_code, 404)


class EffectiveConfigTest(unittest.TestCase):
    def test_wakeup_appears_only_when_set(self):
        from app.setup_wizard import effective_config
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        profiles = CameraProfiles(Path(temp.name) / 'p.json')
        profiles.update('front', min_face_px=40, role='entry', observation_source='frigate_restream')
        processor = SimpleNamespace(camera_profiles=profiles, cameras=set())
        self.assertNotIn('wakeup', effective_config({}, processor)['cameras']['front'])
        profiles.set_wakeup('front', native_shadow=True)
        self.assertEqual(effective_config({}, processor)['cameras']['front']['wakeup'],
                         {'event_source': 'frigate', 'native_shadow': True, 'trigger_fps': 2.0, 'rewake_seconds': 0.0})
        profiles.set_wakeup('front', native_shadow=False)
        self.assertNotIn('wakeup', effective_config({}, processor)['cameras']['front'])


class ProcessorDecodeTest(unittest.TestCase):
    def test_without_gpu_ffmpeg_thins_before_handing_frames_over(self):
        args = command(URL, width=1920, step=3, device=None, checksum_option=False)
        self.assertNotIn('-hwaccel', args)
        self.assertEqual(args[args.index('-vf') + 1], 'framestep=3,scale=w=1920:h=-2,showinfo')
        gpu = command(URL, width=1920, step=3, device='/dev/dri/renderD128')
        self.assertIn('-hwaccel', gpu)
        self.assertEqual(gpu[gpu.index('-vf') + 1],
                         'scale_vaapi=w=1920:h=-2,hwdownload,format=nv12,framestep=3,showinfo=checksum=0')


if __name__ == '__main__':
    unittest.main()


class NativeActivityTest(unittest.TestCase):
    """6.10.2: a FaceID wake-up with no face check leaves no Activity entry or picture."""

    def setUp(self):
        from app.audit import AuditStore
        from app.mqtt_listener import EventProcessor
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.audit = AuditStore(Path(self.temp.name) / 'audit.db')
        self.p = EventProcessor({'faceid': {}}, SimpleNamespace(faces=lambda image: []), None,
                                SimpleNamespace(snapshot=lambda *a, **k: np.zeros((80, 80, 3), np.uint8)))
        self.p.clip_analysis = False
        self.p.audit = self.audit
        self.posted = []
        self.p._post_event = lambda eid, *a, **k: self.posted.append(eid)

    def event(self, eid, **extra):
        st = self.p._new_event_state(eid, 'nvr', end_time=1, clip_analyzed=True, **extra)
        self.p.events[eid] = st
        self.audit.save_evidence(eid, np.zeros((40, 30, 3), np.uint8))
        return st

    def statuses(self):
        with self.audit._connection() as con:
            return dict(con.execute('SELECT event_id, status FROM events').fetchall())

    def test_native_wake_without_a_face_check_is_not_recorded(self):
        self.event('native-nvr-1', native_event=True)
        self.p._finalize_events()
        self.assertEqual(self.statuses(), {})
        self.assertFalse(self.audit.evidence_path('native-nvr-1').exists())
        self.assertEqual(self.posted, [])
        self.assertNotIn('native-nvr-1', self.p.events)

    def test_checked_native_events_and_frigate_events_are_kept(self):
        self.event('native-nvr-2', native_event=True, liveness_blocked=True)
        self.event('native-nvr-3', native_event=True)['liveness_history'].append({'state': 'live'})
        self.event('frigate-1')
        self.p._finalize_events()
        self.assertEqual(self.statuses(), {'native-nvr-2': 'liveness_unconfirmed', 'native-nvr-3': 'no_face',
                                           'frigate-1': 'no_face'})
        self.assertTrue(self.audit.evidence_path('native-nvr-2').exists())
        self.assertEqual(sorted(self.posted), ['frigate-1', 'native-nvr-2', 'native-nvr-3'])

    def test_discard_never_touches_a_finalized_event(self):
        self.audit.start_event('native-nvr-4', 'nvr', 1.0)
        self.audit.finalize('native-nvr-4', 'no_face', end_ts=2.0)
        self.assertFalse(self.audit.discard_event('native-nvr-4'))
        self.assertEqual(self.statuses(), {'native-nvr-4': 'no_face'})
