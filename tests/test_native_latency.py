"""Native latency begins at local session creation and ends at confirmation."""
import time
import unittest
from dataclasses import replace
from unittest.mock import Mock

from app.native_source import CONFIRM_FPS
from app.quality import FaceQuality
from app.subject_association import local_frame_grade

from app.mqtt_listener import STREAM_SOURCE
import test_6100 as native


class NativeLatencyTests(unittest.TestCase):
    _base = native.NativePipelineTest
    setUp, face, frame = _base.setUp, _base.face, _base.frame
    use_native, native_sighting = _base.use_native, _base.native_sighting

    _local_watcher, _deliver_local = _base._local_watcher, _base._deliver_local
    good = FaceQuality(.81, 80, .92, .7, .8, .6, .8, True, .02)

    def test_night_lighting_requires_isolated_clear_face_and_day_floor(self):
        import numpy as np
        from types import SimpleNamespace
        from unittest.mock import patch
        from app.quality import measure_face_quality
        from app.subject_association import usable_faces

        profile = dict(event_source='native', liveness_mode='local_only', min_face_px=48, night_min_face_px=84)
        image = np.random.default_rng(762).integers(32, 225, (144,144,3), dtype=np.uint8)
        face = SimpleNamespace(bbox=[8,8,61,73], det_score=.94,
                               kps=[[20,24],[48,24],[34,39],[23,54],[45,54]])
        def accepted(img=image, p=profile, local=True, faces=None, hour=21):
            with patch('app.subject_association.measure_face_quality', measure_face_quality):
                return usable_faces(img, [face] if faces is None else faces, p, min_face_px=24,
                                    min_quality=.35, hour=hour, local_lighting=local)
        self.assertEqual(len(accepted()), 1)
        self.assertTrue(accepted()[0][1].usable)
        self.assertFalse(accepted(local=False))
        self.assertFalse(accepted(p=dict(profile, liveness_mode='required')))
        self.assertFalse(accepted(p=dict(profile, event_source='frigate')))
        self.assertFalse(accepted(faces=[face,face]))
        self.assertFalse(accepted(image//5))
        self.assertFalse(accepted(255-image//5))
        self.assertFalse(accepted(np.full_like(image,120)))
        self.assertFalse(accepted(p=dict(profile,min_face_px=54)))
        face.det_score = .58
        self.assertFalse(accepted())
        face.det_score = .94
        face.kps = None
        self.assertFalse(accepted())
        self.assertEqual(len(accepted(hour=18)),1)
        face.bbox = [8,8,96,99]
        self.assertEqual(len(accepted()),1)

    def test_illuminated_night_visit_still_needs_two_independent_matches(self):
        import numpy as np
        from types import SimpleNamespace
        from unittest.mock import patch
        from app.quality import measure_face_quality

        self.profiles.update('front', min_face_px=48, night_min_face_px=84, role='entry',
                             observation_source='frigate_restream', trust_local_video_network=True,
                             liveness_mode='local_only')
        self.use_native()
        w = native.Watcher(self.m.native, 'front', native.URL, self.profiles.get('front'))
        w.reader = self.reader
        images = [np.random.default_rng(i).integers(20,235,(130,240,3),dtype=np.uint8) for i in (1,2)]
        for n in (1,2):
            now = time.monotonic()
            self.reader.record = dict(generation=1,sequence=n,arrived=now,pts_ms=n*150,image=images[n-1])
            face = self.face(n, bbox=[8,8,61,73])
            face.kps = [[20,24],[48,24],[34,39],[23,54],[45,54]]
            with patch('app.subject_association.measure_face_quality', measure_face_quality), \
                    patch('app.subject_association.time.localtime', return_value=SimpleNamespace(tm_hour=21)):
                w._dispatch_detection(self.reader.record, [face], 0, self.engine, now)
            state = self.m.sessions[w.active]['st']
            self.assertEqual(state['attempts'], n)
            self.assertEqual(state['done'], n == 2)
        self.assertEqual(state['final_decision'].confirmations, 2)
        self.assertTrue(self.integration._queue.empty())
        self.p._publish_recognition.assert_not_called()

    def test_expired_held_followup_cannot_supply_a_second_vote(self):
        import numpy as np
        from unittest.mock import patch

        w = self._local_watcher()
        self._deliver_local(w, 1, 12)
        now = time.monotonic()
        self.reader.record = dict(sequence=2, generation=1, arrived=now, pts_ms=1500,
                                  image=np.full((100,640,3), 2, np.uint8), buffered_followup=True)
        clock = [now]
        def slow_embed(image, face):
            clock[0] += 1.1
            return face
        self.engine.embed_face = slow_embed
        with patch('time.monotonic', side_effect=lambda:clock[0]):
            w._dispatch_detection(self.reader.record, [self.face(2,bbox=[12,10,57,80])], 0, self.engine, now)
        state = self.m.sessions[w.active]['st']
        self.assertFalse(state['done'])
        self.assertFalse(state['decision'].observations)
        self.assertTrue(self.integration._queue.empty())

    def test_quality_grade_uses_geometry_and_image_only(self):
        self.assertEqual(local_frame_grade(replace(self.good, face_px=64)), 'ready')
        self.assertEqual(local_frame_grade(replace(self.good, face_px=63)), 'distant')
        for bad in (dict(score=.59), dict(sharpness=.1), dict(frontal=.3), dict(pitch=.4), dict(usable=False)):
            self.assertEqual(local_frame_grade(replace(self.good, **bad)), 'weak')
        for missing in (None, float('nan')):
            self.assertIsNone(local_frame_grade(replace(self.good, pitch=missing)))

    def test_local_clocks_keep_same_window_and_never_make_up_a_quality_time(self):
        state = dict(native_event=True, camera='front', local_only=True, direct_local=True,
                     mqtt_received_monotonic=2, confirmed_monotonic=4, detection_lead=1.5)
        for offset in (1.2, None, -1, 2.1, float('nan')):
            self.p._record_recognition_timing('visit', dict(state, quality_frame_offset=offset), STREAM_SOURCE, True)
        report = self.p.performance()
        self.assertEqual(report['native_detection_to_recognition']['front'],
                         dict(samples=5, p50_ms=3500, p95_ms=3500))
        self.assertEqual(report['native_quality_to_recognition']['front'],
                         dict(samples=1, p50_ms=800, p95_ms=800))
        for _ in range(124):
            self.p._record_recognition_timing('visit', state, STREAM_SOURCE, True)
        self.assertEqual(self.p.performance()['native_quality_to_recognition'], {})

    def test_approach_clock_does_not_supply_identity_evidence(self):
        w = self._local_watcher()
        w.min_face_px = 40
        now = time.monotonic() - .4
        w.frame([self.face(1, bbox=[12, 10, 44, 75])], (100, 640, 3), now, time.time()-.4, arrived=now)
        self.assertFalse(w.people)
        self._deliver_local(w, 2, 12)
        self.assertFalse(self.p.performance()['native_live_to_recognition'])
        self._deliver_local(w, 3, 12)
        report = self.p.performance()
        self.assertGreaterEqual(report['native_detection_to_recognition']['front']['p50_ms']
                                - report['native_live_to_recognition']['front']['p50_ms'], 399)
        self.assertEqual(report['native_quality_to_recognition'], {})
        self.assertTrue(self.integration._queue.empty())

    def test_ambiguous_approach_discards_clock(self):
        w = self._local_watcher()
        now = time.monotonic() - .4
        small = self.face(1, bbox=[12, 10, 34, 75])
        w.frame([small], (100, 640, 3), now, time.time()-.4)
        self.assertIsNotNone(w._approach)
        w.frame([small, self.face(2, bbox=[92, 10, 114, 75])], (100, 640, 3), now+.2, time.time()-.2)
        self.assertIsNone(w._approach)

    def test_fast_growth_keeps_acquisition_at_burst_rate(self):
        w = self._local_watcher()
        self.engine.native_device = 'GPU.0'
        self.reader.gpu_decoding = True
        self.gallery.match_candidates.return_value = []
        for i, size in enumerate((39, 52), 1):
            self.m._quality = lambda *args: replace(self.good, face_px=size)
            self._deliver_local(w, i, 12)
            self.assertEqual(w.rate(), CONFIRM_FPS)
        self.assertFalse(self.p.performance()['native_live_to_recognition'])

    def test_late_quality_renews_gpu_burst_without_single_sample_confirmation(self):
        w = self._local_watcher()
        self.engine.native_device = 'GPU.0'
        self.engine.prefer_local_embedding = Mock()
        self.reader.gpu_decoding = True
        self.m._quality = lambda *args: replace(self.good, face_px=45)
        self.gallery.match_candidates.return_value = [('alice', 'Alice', .32), ('other', 'Other', .1)]
        self._deliver_local(w, 1, 12)
        self.assertEqual(w.rate(), CONFIRM_FPS)
        self._deliver_local(w, 2, 12)
        self.assertEqual(w.rate(), w.fps)
        self.engine.prefer_local_embedding.assert_not_called()
        self._deliver_local(w, 3, 12)
        self.m._quality = lambda *args: self.good
        self._deliver_local(w, 4, 12)
        self.assertEqual(w.rate(), CONFIRM_FPS)
        self.assertFalse(self.p.performance()['native_live_to_recognition'])
        self.gallery.match_candidates.return_value = [('alice', 'Alice', .92), ('other', 'Other', .1)]
        self._deliver_local(w, 5, 12)
        self.assertFalse(self.p.performance()['native_live_to_recognition'])
        self._deliver_local(w, 6, 12)
        self.engine.prefer_local_embedding.assert_called_once()
        report = self.p.performance()
        self.assertEqual(report['native_quality_to_recognition']['front']['samples'], 1)
        self.assertLess(report['native_quality_to_recognition']['front']['p50_ms'],
                        report['native_detection_to_recognition']['front']['p50_ms'])
        self.assertTrue(self.integration._queue.empty())

    def test_camera_adapts_from_confirmed_size_without_changing_quality_clock(self):
        w = self._local_watcher()
        self.engine.native_device = 'GPU.0'
        self.reader.gpu_decoding = True
        self.m._quality = lambda *a: replace(self.good, face_px=36)
        # Independent visits. Do not learn from follow-ups or from a single vote.
        for n in (1, 3, 5):
            self._deliver_local(w, n, 12)
            self.assertFalse(self.m.sessions[w.active]['st'].get('quality_burst_at'))
            self._deliver_local(w, n+1, 12)
            w.end('face_left')
            self.m.native.release('front')
        self._deliver_local(w, 7, 12)
        st = self.m.sessions[w.active]['st']
        self.assertEqual(st.get('quality_burst_at'), w.last_frame_at)
        self.assertFalse(st['done'])
        report = self.p.performance()
        self.assertFalse(report['native_quality_to_recognition'])
        self.assertEqual(report['native_candidate_to_recognition']['front']['samples'], 3)
        self.assertTrue(self.integration._queue.empty())

    def test_fast_approach_can_renew_after_initial_burst_under_64_pixels(self):
        w = self._local_watcher()
        self.engine.native_device = 'GPU.0'
        self.reader.gpu_decoding = True
        self.gallery.match_candidates.return_value = []
        for i, size in enumerate((25, 26, 27, 36), 1):
            self.m._quality = lambda *args: replace(self.good, face_px=size)
            self._deliver_local(w, i, 12)
        self.assertEqual(w.rate(), CONFIRM_FPS)
        self.assertFalse(self.m.sessions[w.active]['st']['done'])
        self._deliver_local(w, 5, 12)
        self.assertEqual(w.rate(), w.fps)

    def test_same_position_after_exit_requires_fresh_identity_even_after_confirmation(self):
        w = self._local_watcher()
        self._deliver_local(w, 1, 12)
        self._deliver_local(w, 2, 12)
        original = w.active
        self.assertEqual(self.m.sessions[original]['st']['best_person'], 'Alice')
        now = time.monotonic()
        w.frame([], (100,640,3), now, time.time())
        self.gallery.match_candidates.return_value = [('bob','Bob',.92),('other','Other',.1)]
        self._deliver_local(w, 4, 12)
        self.assertNotEqual(w.active, original)
        self.assertFalse(self.m.sessions[w.active]['st']['done'])
        self._deliver_local(w, 5, 12)
        self.assertEqual(self.m.sessions[w.active]['st']['best_person'], 'Bob')
        self.assertTrue(self.integration._queue.empty())

    def test_same_box_cannot_combine_votes_across_incompatible_faces(self):
        w = self._local_watcher()
        self._deliver_local(w, 1, 12)
        old = self.face
        self.face = lambda n,bbox: old(n, bbox=bbox, other=True)
        self._deliver_local(w, 2, 12)
        st = self.m.sessions[w.active]['st']
        self.assertEqual(w.wakes, 1)
        self.assertFalse(st['done'])
        self.assertEqual(len(st['decision'].observations), 1)
        self._deliver_local(w, 3, 12)
        self.assertTrue(st['done'])
        self.assertEqual(self.p.performance()['native_candidate_to_recognition']['front']['samples'], 1)

    def test_real_vote_waits_for_new_sequence_not_a_fixed_tick(self):
        w = self._local_watcher()
        self.engine.native_device = 'GPU.0'
        self.reader.gpu_decoding = True
        self._deliver_local(w, 1, 12)
        now = [0.]
        class Reader:
            gpu_decoding = True
            def frame_key(self):
                return (1, 1) if now[0] < .04 else (1, 2)
        w.reader = Reader()
        w.stop_event = Mock()
        w.stop_event.wait.side_effect = lambda delay: now.__setitem__(0, now[0]+delay)
        w._wait_next(0.,lambda:now[0])
        self.assertTrue(.04 <= now[0] < .065)
        self.assertFalse(self.p.performance()['native_live_to_recognition'])

    def test_confirmation_without_mqtt_preserves_access_submission(self):
        self.use_native()
        self.m.online = False
        state = self.native_sighting()['st']
        self.frame(1)
        self.assertEqual(self.p.performance()['native_live_to_recognition'], {})
        self.frame(2)
        elapsed = round((state['confirmed_monotonic'] - state['mqtt_received_monotonic']) * 1000, 2)
        self.frame(3)
        report = self.p.performance()
        self.assertEqual(report['native_live_to_recognition'], {
            'front': {'samples': 1, 'p50_ms': elapsed, 'p95_ms': elapsed}})
        self.assertNotIn('mqtt_to_recognition', report)
        self.assertEqual(self.integration._queue.qsize(), 1)

    def test_archived_and_invalid_samples_do_not_enter_native_statistics(self):
        state = dict(native_event=True, camera='front', mqtt_received_monotonic=4, confirmed_monotonic=5)
        record = self.p._record_recognition_timing
        record('ended', state, STREAM_SOURCE, False)
        record('archive', state, 'archive_event_crop', True)
        record('clip', state, 'clip', True)
        for start in (None, float('nan'), 6):
            record('invalid', dict(state, mqtt_received_monotonic=start), STREAM_SOURCE, True)
        record('mqtt', dict(state, native_event=False), 'snapshot', True)
        report = self.p.performance()
        self.assertEqual(report['native_live_to_recognition'], {})
        self.assertEqual(report['mqtt_to_recognition']['samples'], 1)

    def test_rolling_windows_are_per_camera_and_bounded(self):
        def sample(camera, seconds):
            state = dict(native_event=True, camera=camera, mqtt_received_monotonic=0, confirmed_monotonic=seconds)
            self.p._record_recognition_timing('event', state, STREAM_SOURCE, True)

        sample('retired', 10)
        sample('lobby', .5)
        sample('side', .25)
        for n in range(129):
            sample('front', n / 1000)
        self.assertEqual(self.p.performance()['native_live_to_recognition'], {
            'lobby': {'samples': 1, 'p50_ms': 500, 'p95_ms': 500},
            'side': {'samples': 1, 'p50_ms': 250, 'p95_ms': 250},
            'front': {'samples': 128, 'p50_ms': 64.5, 'p95_ms': 122}})
