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

    def _gpu_watcher(self):
        w = self._local_watcher()
        self.engine.native_device = 'GPU.0'
        self.reader.gpu_decoding = True
        self.m._quality = lambda *args: self.good
        self.p.timing_diagnostics = True
        return w

    def _send(self, w, n, *faces):
        import numpy as np
        now = time.monotonic()
        self.reader.record = dict(sequence=n, generation=1, arrived=now, pts_ms=1000+n*160,
                                  image=np.full((180, 640, 3), n, np.uint8))
        w._dispatch_detection(self.reader.record, list(faces), 0, self.engine, now)

    def test_rejected_followup_retries_once_and_starts_two_fresh_votes(self):
        w = self._gpu_watcher()
        self._deliver_local(w, 1, 12)
        p = w.people[0]
        p.checks, p.priority_used = 4, True
        st = self.m.sessions[w.active]['st']
        self.m._quality = lambda *a: replace(self.good, usable=False, face_px=59)
        self._deliver_local(w, 2, 14)
        self.assertFalse(st['decision'].observations)
        self.assertFalse(w._priority_candidates())
        self.assertEqual(w.rate(), CONFIRM_FPS)
        self.m._quality = lambda *a: replace(self.good, face_px=40)
        self._deliver_local(w, 3, 16)
        self.assertFalse(st['done'])
        self.assertEqual(w._priority_candidates(), [p])
        self._deliver_local(w, 4, 19)
        self.assertTrue(st['done'])
        self.assertEqual(st['final_decision'].confirmations, 2)
        self.assertEqual(w.wakes, 1)
        self.assertTrue(self.integration._queue.empty())
        self.p._publish_recognition.assert_not_called()

    def test_retry_is_not_rearmed_by_another_rejection_or_missing_face(self):
        w = self._gpu_watcher()
        for n in (1,3):
            self.m._quality = lambda *a: replace(self.good, face_px=40)
            self._deliver_local(w, n, 12)
            p = w.people[0]
            p.checks, p.priority_used = 4, True
            self.m._quality = lambda *a: replace(self.good, usable=False, face_px=39)
            self._deliver_local(w, n+1, 12)
            self.assertEqual(w.rate(), CONFIRM_FPS if n==1 else w.fps)
        self.assertFalse(self.m.sessions[w.active]['st']['decision'].observations)
        self._send(w, 5)
        self.assertFalse(w._confirming())

    def _turn(self, final_degrees, *, delay=0., second=False):
        import numpy as np
        w = self._gpu_watcher()
        self.gallery.match_candidates.side_effect = [
            [('alice','Alice',value),('other','Other',.14)] for value in (.47,.503,.598,.85)]
        from unittest.mock import patch
        start = time.monotonic()
        self.m.native.wall = lambda: time.time()
        self.m.native.clock = lambda: time.monotonic()
        for n, angle in enumerate((0,36,final_degrees),1):
            size = (48,66,76)[n-1]
            face = self.face(n,bbox=[90-size//2,20,90+size//2,20+size])
            face.normed_embedding = np.array([np.cos(np.deg2rad(angle)),np.sin(np.deg2rad(angle))],np.float32)
            self.m._quality = lambda *a: replace(self.good, face_px=size, pitch=.30)
            faces = [face]
            if n == 3 and second:
                faces.append(self.face(8,bbox=[300,20,380,100],other=True))
            offset = .25*n + (delay if n==3 else 0)
            with patch('time.monotonic',return_value=start+offset), patch('time.time',return_value=1700000000+offset):
                self._send(w, n, *faces)
        self.assertTrue(self.integration._queue.empty())
        self.p._publish_recognition.assert_not_called()
        return w, self.m.sessions[w.active]

    def test_one_clear_turn_uses_first_real_vote_not_unmatched_distant_face(self):
        with self.assertLogs('app.stream_observation', level='INFO') as logs:
            w, session = self._turn(56)
        self.assertEqual(w.wakes, 1)
        self.assertTrue(session['st']['done'])
        self.assertEqual(session['st']['final_decision'].confirmations, 2)
        self.assertTrue(any('vote_continuity' in line for line in logs.output))
        self.assertFalse(any(x['reason']=='liveness_unavailable' for x in session['timeline'] if 'reason' in x))

    def test_incompatible_replacement_with_same_gallery_label_never_inherits_vote(self):
        with self.assertLogs('app.stream_observation', level='INFO') as logs:
            w, session = self._turn(124)
        self.assertFalse(session['st']['done'])
        self.assertEqual(len(session['st']['decision'].observations),1)
        self.assertTrue(any('similarity' in line for line in logs.output))

    def test_turn_cannot_recover_after_vote_timeout(self):
        w, session = self._turn(56, delay=.81)
        self.assertFalse(session['st']['done'])

    def test_turn_cannot_recover_with_second_person(self):
        w, session = self._turn(56, second=True)
        self.assertEqual(w.wakes, 2)
        self.assertFalse(any(s['st']['done'] for s in self.m.sessions.values()))

    def test_two_walkers_crossing_then_separating_need_independent_votes(self):
        w = self._gpu_watcher()
        self.gallery.match_candidates.side_effect = lambda emb,limit: (
            [('a','Alice',.9),('b','Bob',.1)] if emb[0]>emb[1] else [('b','Bob',.9),('a','Alice',.1)])
        for n, (a,b) in enumerate(((16,245),(108,122),(245,16),(248,13),(251,10)),1):
            alice = self.face(n, bbox=[a,15,a+60,95])
            bob = self.face(n, bbox=[b,15,b+60,95], other=True)
            self._send(w,n,*([alice,bob] if n<3 else [bob,alice]))
            if n < 5:
                self.assertFalse(any(s['st']['done'] for s in self.m.sessions.values()))
        self.assertCountEqual([s['st']['best_person'] for s in self.m.sessions.values()
                               if s['st']['done']], ['Alice','Bob'])
        self.assertTrue(self.integration._queue.empty())
        self.p._publish_recognition.assert_not_called()

    def test_night_reject_reason_distinguishes_quality_and_pose(self):
        from app.subject_association import usable_faces
        import numpy as np
        p = dict(event_source='native',liveness_mode='local_only',min_face_px=48,night_min_face_px=84)
        for expected, changes in [('pitch',dict(pitch=.32)),('frontal',dict(frontal=.28)),
                                  ('illumination',dict(illumination=.1)),('size',dict(face_px=43)),
                                  ('contrast',dict(contrast=.13)),('sharpness',dict(sharpness=.21)),
                                  ('detection',dict(detection=.63)), ('score', dict(score=.55))]:
            quality = replace(self.good, usable=False, **changes)
            def measure(*a, diagnostics, **kw):
                diagnostics.update(size_rejected=True)
                return quality
            from unittest.mock import patch
            with patch('app.subject_association.measure_face_quality', measure):
                d = {}
                self.assertFalse(usable_faces(np.zeros((100,100,3)),[self.face(1)],p,
                                 min_face_px=48,min_quality=.35,hour=21,local_lighting=True,diagnostics=d))
                self.assertEqual(d['night_gate'], expected)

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

    def test_growing_night_face_schedules_bounded_full_scans_without_votes(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from app.native_source import CONFIRM_CHECKS, CONFIRM_WINDOW

        w = self._gpu_watcher()
        self.profiles.update('front', min_face_px=24, night_min_face_px=40, role='entry')
        self.p.timing_diagnostics = False
        start = time.monotonic()
        with patch('app.subject_association.time.localtime', return_value=SimpleNamespace(tm_hour=22)), \
                patch('time.monotonic') as clock, patch.object(w.source, 'clock', clock), \
                patch('app.subject_association.measure_face_quality') as measure:
            def send(n, px, *, rejected=False):
                clock.return_value = start + n * .16
                def quality(*args, diagnostics, **kwargs):
                    diagnostics.update(size_rejected=True, detection_rejected=rejected)
                    return replace(self.good, face_px=px, usable=False)
                measure.side_effect = quality
                self._send(w, n, self.face(n, bbox=[12,10,12+px,55]))
            send(1, 25)
            send(2, 26)
            person = w.people[0]
            person.checks = CONFIRM_CHECKS
            st = self.m.sessions[w.active]['st']
            self.assertEqual(st.get('night_probe_at'), w.last_frame_at, (st.get('night_probe_px'), measure.call_count))
            self.assertEqual(w.rate(), CONFIRM_FPS)
            self.assertFalse(w._priority_candidates())
            self.assertNotIn('last_grade', st)
            self.reader.gpu_decoding = False
            self.assertFalse(w._confirming())
            self.reader.gpu_decoding = True
            send(3, 25)
            self.assertFalse(w._confirming())
            send(4, 27, rejected=True)
            self.assertFalse(w._confirming())
            send(5, 29)
            send(6, 28)  # one-pixel wobble after sustained growth
            self.assertTrue(w._confirming())
            person.checks = 3 * CONFIRM_CHECKS
            self.assertFalse(w._confirming())
            person.checks = CONFIRM_CHECKS
            person.opened -= 2 * CONFIRM_WINDOW
            self.assertFalse(w._confirming())
            self.assertFalse(st['decision'].observations)
            self.assertFalse(st['done'])
            self.gallery.match_candidates.assert_not_called()
            self.assertTrue(self.integration._queue.empty())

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

    def test_focus_is_only_between_whole_checks_on_a_current_unambiguous_local_approach(self):
        from unittest.mock import patch
        w = self._gpu_watcher()
        self.gallery.match_candidates.return_value = []
        self.m._quality = lambda *args: replace(self.good, face_px=42)
        self._deliver_local(w, 1, 12)
        st = self.m.sessions[w.active]['st']
        self.assertEqual(st['last_grade'], 'distant')
        start = w.searched_at = w.last_frame_at
        now = [start + .18]
        self.m.native.clock = lambda: now[0]
        frame = dict(self.reader.record, sequence=2, pts_ms=1400, arrived=now[0])
        full = ((), True)
        self.assertEqual(w._local_region(frame), ((w.people[0].bbox,), False))
        for bad in (dict(generation=2), dict(sequence=1), dict(pts_ms=1000), dict(pts_ms=float('nan')),
                    dict(pts_ms=None), dict(pts_ms='missing'), dict(pts_ms=True),
                    dict(arrived=start), dict(image=frame['image'][:80])):
            self.assertEqual(w._local_region(dict(frame, **bad)), full)
        self.assertEqual(w._local_region({k:v for k,v in frame.items() if k != 'pts_ms'}), full)
        for name, value in [('local_only', False), ('shadow', True), ('missing_frame', True),
                            ('_single_frame', False), ('last_backend_generation', 2), ('last_pts', None),
                            ('last_pts', 'missing'), ('last_pts', float('nan'))]:
            with patch.object(w, name, value):
                self.assertEqual(w._local_region(frame), full)
        with patch.object(self.reader, 'gpu_decoding', False):
            self.assertEqual(w._local_region(frame), full)
        with patch.dict(st, candidate_starts={'alice': (start,42)}):
            self.assertEqual(w._local_region(frame), full)
        # Engines without the 320 model keep the original call, no callback.
        self.engine.supports_region_selection = False
        self.engine.detect_frame_record = Mock(return_value=(dict(frame), []))
        w._detect(self.engine, confirming=True)
        self.assertEqual(set(self.engine.detect_frame_record.call_args.kwargs), {'admit'})
        self.assertEqual(w.focus_checks, 0)
        self.assertEqual(w.searched_at, now[0])
        w.searched_at = start
        # The image was early enough when queued but the lock took too long.
        now[0] = start + .51
        self.assertEqual(w._local_region(frame), full)

    def test_focus_never_hides_a_second_walker_at_the_due_whole_scan(self):
        w = self._gpu_watcher()
        self.gallery.match_candidates.return_value = []
        self.m._quality = lambda *args: replace(self.good, face_px=40)
        self._deliver_local(w, 1, 12)
        start = w.searched_at = w.last_frame_at
        now = [start + .18]
        self.m.native.clock = lambda: now[0]
        self.engine.supports_region_selection = True
        self.engine.backend_generation = 0
        self.reader.record = dict(self.reader.record, sequence=2, pts_ms=1400,
                                  image=self.reader.record['image']+1, arrived=now[0])

        def detect(reader, *, admit, select_region):
            record = reader.frame_record()
            self.assertTrue(admit(record))
            around, whole = select_region(record)
            self.assertTrue(around)
            self.assertFalse(whole)
            return dict(record, whole_picture=whole), [self.face(2,bbox=[12,10,57,80])]
        self.engine.detect_frame_record = detect
        record, faces, backend = w._detect(self.engine, confirming=True)
        self.assertEqual(w.report()['focus_checks'], 1)
        self.assertEqual(w.searched_at, start)
        from unittest.mock import patch
        with patch('time.monotonic', side_effect=lambda: now[0]):
            w._dispatch_detection(record, faces, backend, self.engine, now[0])
            self.assertEqual(w.rate(), w.fps)
            self.assertEqual(w._local_region(dict(record,sequence=3,pts_ms=1600,arrived=now[0]+.16)),
                             ((), True))
            self.assertIsNone(self.m.sessions[w.active].get('vote_reference'))
            w.stop_event = Mock()
            w.stop_event.wait.side_effect = lambda dt: now.__setitem__(0, now[0]+dt)
            w._wait_next(now[0], lambda: now[0])
            self.assertAlmostEqual(now[0], start + 1/w.fps)
            self._send(w, 3, self.face(3,bbox=[12,10,57,80]), self.face(4,bbox=[310,10,370,80],other=True))
            self.assertEqual(w.wakes, 2)
            self.assertFalse(any(s['st']['done'] for s in self.m.sessions.values()))
        self.assertTrue(self.integration._queue.empty())

    def test_late_pose_or_size_change_gets_only_one_speculative_look(self):
        for mode in ('pose', 'growth'):
            w = self._gpu_watcher()
            self.gallery.match_candidates.return_value = []
            for n in range(1, 7):
                before = n in (1,2,4,5)
                bad_angle = mode == 'pose' and before
                px = 43 if mode == 'growth' and not before else 38
                self.m._quality = lambda *a: replace(self.good, face_px=px, pitch=.5 if bad_angle else .1)
                self._deliver_local(w,n,12)
                if n >= 2:
                    self.assertEqual(w.rate(), CONFIRM_FPS if n == 3 else w.fps)
            st = self.m.sessions[w.active]['st']
            self.assertNotIn('first_seen_quality_offset', st)
            self.assertFalse(st['done'])
            self.assertTrue(self.integration._queue.empty())
            w.end('face_left')
            self.m.native.release('front')

    def test_diagnostic_clocks_survive_reset_without_any_identity_evidence(self):
        w = self._gpu_watcher()
        self.p.record_native_quality = Mock()
        self.p.record_native_frame = Mock()
        self.engine.supports_embedding_timing = True
        def embed(image, face, *, timings):
            timings.update(embedding_scheduler_wait=.007, embedding_compute=.032)
            return face
        self.engine.embed_face = embed
        import numpy as np
        start = time.monotonic()
        self.reader.record = dict(sequence=1, generation=1, pts_ms=1000, arrived=start, detection_blocked_by='faces',
                                  detection_scheduler_wait_ms=13., detection_compute_ms=61.,
                                  image=np.ones((100, 640, 3), np.uint8))
        w._dispatch_detection(self.reader.record, [self.face(1)], 0, self.engine, start)
        self.p.record_native_quality.assert_called_once_with('front', 'ready')
        self.p.record_native_frame.assert_called_once()
        values = dict(self.p.record_native_frame.call_args.kwargs)
        self.assertGreaterEqual(values.pop('age_ms'), 0)
        self.assertEqual(values, dict(detect_wait_ms=13., detect_ms=61., embed_wait_ms=7., embed_ms=32.,
                                      faces=1, detect_blocker='faces'))
        s = self.m.sessions[w.active]
        self.assertTrue(s['st']['decision'].observations)
        self.m.reset(s,'face_track_changed')
        for key in ('candidate_starts','quality_frame_offset','local_sample_at','pose_ready','last_grade'):
            self.assertNotIn(key, s['st'])
        self.assertFalse(s['st']['decision'].observations)
        self._deliver_local(w, 2, 12)
        self.assertFalse(s['st']['done'])
        self.assertEqual(s['st']['first_seen_quality_offset'], 0.)
        self.assertEqual(s['st']['first_usable_offset'], 0.)
        self.assertEqual(len(s['st']['decision'].observations), 1)
        self.assertTrue(self.integration._queue.empty())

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

    def _delayed_first_vote(self, *, match=True, second=False, whole=True):
        """A new frame arrives during detection, then two more during the embed."""
        from types import SimpleNamespace
        from unittest.mock import patch
        import numpy as np
        w = self._gpu_watcher()
        start = time.monotonic()
        now = [start + .18]
        w.source.clock = lambda: now[0]
        def frame(n):
            return dict(sequence=n, generation=1, arrived=start + (n-1)*.14, pts_ms=1000+n*140,
                        image=np.full((100,640,3),n,np.uint8), whole_picture=whole)
        class Reader(SimpleNamespace):
            def record_is_current(self, record):
                return self.generation == record['generation'] and 0 <= now[0]-record['arrived'] < 1
            def frame_key(self):
                return self.generation, self.current['sequence']
            def frame_record(self):
                return self.current
        self.reader = w.reader = Reader(generation=1, current=frame(2), gpu_decoding=True)
        self.m.native.reader.return_value = self.reader
        def slow_embed(image, face):
            now[0] = start + .45
            self.reader.current = frame(4)
            return face
        self.engine.embed_face = slow_embed
        if not match:
            self.gallery.match_candidates.return_value = []
        self.m._quality = lambda *a: replace(self.good, face_px=38)
        faces = [self.face(1, bbox=[15,10,53,82])]
        if second:
            faces.append(self.face(1, bbox=[300,10,342,82], other=True))
        with patch('time.monotonic', side_effect=lambda:now[0]):
            w._dispatch_detection(frame(1), faces, 0, self.engine, now[0])
        self.engine.detect_frame_record = Mock(return_value=(None, []))
        return w, now, frame

    def test_far_walker_next_frame_is_selected_before_slow_embedding_only_once(self):
        w, now, frame = self._delayed_first_vote()
        self.assertTrue(w._priority_candidates())
        w._detect(self.engine, confirming=True)
        preferred = self.engine.detect_frame_record.call_args.kwargs['preferred']
        self.assertEqual(preferred['sequence'], 2)
        self.assertTrue(self.engine.detect_frame_record.call_args.kwargs['admit'](preferred))
        w._detect(self.engine, confirming=True)
        self.assertEqual(self.engine.detect_frame_record.call_args.kwargs['preferred']['sequence'], 4)
        self.assertFalse(self.m.sessions[w.active]['st']['done'])
        self.assertTrue(self.integration._queue.empty())

    def test_held_approach_never_beats_a_fresh_frame_after_its_deadline(self):
        w, now, frame = self._delayed_first_vote()
        now[0] += .22
        self.reader.current = frame(5)
        w._detect(self.engine, confirming=True)
        self.assertEqual(self.engine.detect_frame_record.call_args.kwargs['preferred']['sequence'], 5)

    def test_distant_approach_needs_an_independent_matching_face_in_the_held_frame(self):
        from unittest.mock import patch
        w, now, frame = self._delayed_first_vote()
        st = self.m.sessions[w.active]['st']
        self.assertFalse(st['done'])
        def detect(reader, *, admit, preferred):
            self.assertTrue(admit(preferred))
            self.assertEqual(preferred['sequence'], 2)
            face = self.face(2, bbox=[22,10,61,82])
            return dict(preferred, buffered_followup=True), [face]
        self.engine.detect_frame_record = detect
        with patch('time.monotonic', side_effect=lambda:now[0]):
            record, faces, gen = w._detect(self.engine, confirming=True)
            w._dispatch_detection(record, faces, gen, self.engine, now[0])
        self.assertTrue(st['done'])
        self.assertEqual(st['final_decision'].confirmations, 2)
        self.assertEqual(w.wakes, 1)
        self.assertTrue(self.integration._queue.empty())
        self.p._publish_recognition.assert_not_called()

    def test_approach_reference_is_dropped_on_generation_change(self):
        w, now, frame = self._delayed_first_vote()
        self.assertIsNotNone(w._approach_frame)
        self.reader.generation += 1
        self.reader.current = dict(frame(4), generation=2)
        w._detect(self.engine, confirming=True)
        self.assertNotIn('preferred', self.engine.detect_frame_record.call_args.kwargs)
        self.assertIsNone(w._approach_frame)
        self.assertFalse(self.m.sessions[w.active]['st']['done'])

    def test_approach_hold_excludes_partial_frames(self):
        w, now, frame = self._delayed_first_vote(whole=False)
        self.assertIsNone(w._approach_frame)
        w._detect(self.engine, confirming=True)
        self.assertEqual(self.engine.detect_frame_record.call_args.kwargs['preferred']['sequence'], 4)

    def test_approach_hold_excludes_competing_people(self):
        w, now, frame = self._delayed_first_vote(second=True)
        self.assertIsNone(w._approach_frame)
        w._detect(self.engine, confirming=True)
        self.assertNotIn('preferred', self.engine.detect_frame_record.call_args.kwargs)

    def test_unmatched_approach_does_not_reserve_a_followup(self):
        w, now, frame = self._delayed_first_vote(match=False)
        w._detect(self.engine, confirming=True)
        self.assertNotIn('preferred', self.engine.detect_frame_record.call_args.kwargs)

    def test_local_similarity_split_gets_one_priority_retry_and_keeps_no_votes(self):
        w = self._gpu_watcher()
        self.p.timing_diagnostics = False
        self._deliver_local(w, 1, 12)
        person = w.people[0]
        person.checks, person.priority_used = 4, True
        before = self.m.sessions[w.active]['track']
        original = self.face
        self.face = lambda n,bbox: original(n, bbox=bbox, other=True)
        self._deliver_local(w, 2, 15)
        state = self.m.sessions[w.active]['st']
        self.assertNotEqual(before, self.m.sessions[w.active]['track'])
        self.assertFalse(state['done'])
        self.assertEqual(len(state['decision'].observations), 1)
        self.assertEqual(w._priority_candidates(), [person])
        person.priority_used = True
        self.face = original
        self._deliver_local(w, 3, 19)
        self.assertFalse(w._priority_candidates())
        self.assertFalse(state['done'])
        self.assertEqual(len(state['decision'].observations), 1)
        self._deliver_local(w, 4, 24)
        self.assertTrue(state['done'])
        self.assertEqual(state['final_decision'].confirmations, 2)
        self.assertTrue(self.integration._queue.empty())
        self.p._publish_recognition.assert_not_called()

    def test_reacquired_distant_vote_gets_one_quick_check_without_gpu_priority(self):
        w = self._gpu_watcher()
        self.m._quality = lambda *args: replace(self.good, face_px=29)
        # The original candidate spent the priority turn. A failed follow-up
        # consumed the normal retry, then another track split on approach.
        for n, other in enumerate((False, True, False, True, True), 1):
            self._send(w, n, self.face(n, bbox=[n+20, 12, n+49, 46], other=other))
            p = w.people[0]
            state = self.m.sessions[w.active]['st']
            if n < 5:
                self.assertFalse(state['done'])
                self.assertEqual(len(state['decision'].observations), 1)
            if n <= 2:
                self.assertEqual(w._priority_candidates(), [p])
                p.checks, p.priority_used = 5, True
            elif n == 3:
                self.assertFalse(w._priority_candidates())
                self.assertEqual(w.rate(), CONFIRM_FPS)
                self.assertEqual(w.rate(), CONFIRM_FPS)  # polling must not spend it
            elif n == 4:
                self.assertFalse(w._priority_candidates())
                self.assertEqual(w.rate(), w.fps)
        self.assertTrue(state['done'])
        self.assertEqual(state['final_decision'].confirmations, 2)
        self.assertEqual(w.wakes, 1)
        self.assertTrue(self.integration._queue.empty())
        self.p._publish_recognition.assert_not_called()

    def test_replacement_at_same_box_has_a_fresh_sampling_budget(self):
        w = self._gpu_watcher()
        self._deliver_local(w, 1, 12)
        p = w.people[0]
        p.checks, p.priority_used = 6, True
        self._deliver_local(w, 2, 12)
        old = w.active
        self.assertTrue(self.m.sessions[old]['st']['done'])
        p.compared = time.monotonic() - 2
        self.m.compare = Mock(return_value='other')
        self.gallery.match_candidates.return_value = [('bob','Bob',.92),('other','Other',.1)]
        self._deliver_local(w, 3, 12)
        self.assertNotEqual(w.active, old)
        st = self.m.sessions[w.active]['st']
        self.assertFalse(st['done'])
        self.assertEqual(len(st['decision'].observations), 1)
        self.assertEqual(w._priority_candidates(), [p])
        self.assertEqual(p.checks, 0)
        self._deliver_local(w, 4, 12)
        self.assertEqual(st['best_person'], 'Bob')
        self.assertTrue(self.integration._queue.empty())

    def test_early_split_does_not_spend_the_recovery_scan_during_the_opening_burst(self):
        w = self._gpu_watcher()
        for n in (1, 2, 3, 4, 5):
            self._send(w, n, self.face(n, bbox=[20,15,80,95], other=n in (2,4,5)),
                       self.face(n, bbox=[270,15,330,95], other=n in (1,3)))
            if n == 1:
                for p in w.people:
                    p.priority_used = True
            if n in (2, 3):
                self.assertEqual(w.rate(), CONFIRM_FPS)
                self.assertFalse(w._retry_due())
                self.assertTrue(all(p.reacquired is None for p in w.people))
            if n == 4:
                self.assertTrue(w._retry_due())
                for p in w.people:
                    self.assertEqual(len(self.m.sessions[p.event]['st']['decision'].observations), 1)
        self.assertFalse(w._retry_due())
        self.assertTrue(self.integration._queue.empty())

    def test_two_reacquired_walkers_share_one_scan_and_need_independent_confirmations(self):
        w = self._gpu_watcher()
        self.gallery.match_candidates.side_effect = lambda emb,limit: (
            [('a','Alice',.9),('b','Bob',.1)] if emb[0]>emb[1] else [('b','Bob',.9),('a','Alice',.1)])
        for n in (1, 2, 3):
            # Same two occupied boxes, incompatible faces after the first frame.
            # Each new track must start with a single fresh vote.
            self._send(w, n, self.face(n, bbox=[20,15,80,95], other=n>1),
                       self.face(n, bbox=[270,15,330,95], other=n==1))
            if n == 1:
                self.assertEqual(len(w._priority_candidates()), 2)
                for p in w.people:
                    p.checks, p.priority_used = 5, True
            if n == 2:
                self.assertFalse(w._priority_candidates())
                self.assertTrue(w._retry_due())
                self.assertEqual(w.rate(), CONFIRM_FPS)
                for p in w.people:
                    st = self.m.sessions[p.event]['st']
                    self.assertFalse(st['done'])
                    self.assertEqual(len(st['decision'].observations), 1)
                w.source.clock = lambda: w.last_frame_at + .51
                self.assertFalse(w._retry_due())
                w.source.clock = time.monotonic
        self.assertEqual([self.m.sessions[p.event]['st']['best_person'] for p in w.people], ['Bob','Alice'])
        self.assertFalse(w._retry_due())
        self.assertTrue(self.integration._queue.empty())
        self.p._publish_recognition.assert_not_called()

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
