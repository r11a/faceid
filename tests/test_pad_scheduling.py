"""Native required-PAD work gets a bounded GPU turn, never extra evidence."""
import time
import threading
from contextlib import nullcontext
import unittest
from unittest.mock import patch

import numpy as np

from app.engine import CONFIRMATION, RECOGNITION, WAKEUP, InferenceLock
from app.liveness import LivenessDetector
import test_767 as doors


class PadSchedulingTests(doors.DoorCamera, unittest.TestCase):
    """Drive the watcher loop, observer, consensus and real inference queue."""
    def setUp(self):
        super().setUp()
        self.profiles.update('front', liveness_mode='required', min_face_px=48, role='entry',
                             observation_source='frigate_restream', trust_local_video_network=True)
        self.p.liveness = LivenessDetector(required_frames=2)
        self.reader.gpu_decoding = True
        self.engine.native_device = 'GPU.0'
        self.lock = InferenceLock()
        self.engine.live_work = self.lock.live_work
        self.engine.wakeup_work = self.lock.wakeup_work
        self.engine.local_gpu_work = self.lock.local_gpu_work
        self.engine.detect_frame_record = self.detect
        self.engine.embed_face = self.embed
        self.checks, self.embeds = [], []
        self.w = self.door()

    def detect(self, reader, *, admit, **options):
        with self.lock('detect'):
            record = reader.frame_record()
            if not admit(record):
                return None, []
            self.checks.append((self.lock._kind(), self.lock._live_reservations,
                                getattr(self.lock._local, 'pending', False), options))
            self.lock.expect_embedding()
            return record, self.faces

    def embed(self, image, face):
        handoff = self.lock._handoff
        with self.lock('embed'):
            self.embeds.append((self.lock._kind(), bool(handoff and handoff[0] is self.lock._local.trial)))
        return face

    def step(self, live, px=90):
        self.sequence += 1
        self.reader.record = dict(generation=1, sequence=self.sequence, pts_ms=1000 + self.sequence * 150,
                                  arrived=time.monotonic(), image=np.full((200, 400, 3), self.sequence, np.uint8))
        self.faces = [self.face(self.sequence, bbox=[100, 20, 100+px, 20+px])]
        state = 'insufficient' if live is None else 'live' if live else 'spoof'
        self.w.stop_event.clear()
        with patch.object(self.p.liveness, 'analyze', return_value=dict(
                state=state, live=live, score=None if live is None else float(live), face_px=px)), \
                patch.object(self.w, '_wait_next', side_effect=lambda *_: self.w.stop_event.set()):
            self.w.run()
        self.assertNotEqual(self.w.state, 'error')
        self.assertIsNone(self.lock._handoff)
        self.assertEqual(self.lock._live_reservations, 0)
        self.assertEqual(self.lock._kind(), RECOGNITION)

    def test_approach_keeps_both_live_checks_and_prioritizes_only_the_real_followup(self):
        self.step(None, 60)
        self.step(True, 94)
        st = self.m.sessions[self.w.active]['st']
        self.assertFalse(st['liveness']['confirmed'])
        self.assertEqual(st['liveness']['live_frames'], 1)
        self.assertFalse(self.queued())
        self.step(True, 105)
        self.assertEqual([c[:3] for c in self.checks],
                         [(WAKEUP, 0, False), (CONFIRMATION, 1, False), (CONFIRMATION, 1, True)])
        self.assertTrue(all('preferred' not in c[3] for c in self.checks))
        self.assertEqual(self.embeds, [(CONFIRMATION, True)] * 3)
        self.assertTrue(st['liveness']['confirmed'])
        self.assertEqual(st['stream_samples'], 2)
        self.assertFalse(self.queued())  # Access1 needs its own three live matching frames

    def test_a_failed_second_check_cannot_use_priority_as_evidence(self):
        self.step(True)
        self.step(False)
        self.assertTrue(self.checks[-1][2])
        self.step(True)
        self.assertFalse(self.checks[-1][2])
        st = self.m.sessions[self.w.active]['st']
        self.assertFalse(st['liveness']['confirmed'])
        self.assertFalse(st['done'])
        self.assertFalse(self.queued())

    def test_no_priority_after_missing_picture(self):
        self.step(True)
        self.w.missing_frame = True
        self.step(True)
        self.assertFalse(self.checks[-1][2])
        self.assertFalse(self.queued())

    def test_followup_requires_a_current_lone_face_and_matching_subject(self):
        self.step(True)
        st = self.m.sessions[self.w.active]['st']
        self.assertEqual(self.w._pad_followup(), self.w.people)
        for obj, key, val in ((self.w, '_single_frame', False), (self.reader, 'generation', 2),
                              (self.engine, 'backend_generation', 1)):
            with patch.object(obj, key, val, create=True):
                self.assertFalse(self.w._pad_followup())
        for changes in ({'liveness_subject': None}, {'stream_samples': 0}, {'local_sample_at': None},
                        {'local_only': True}, {'direct_local': False}, {'done': True}):
            with patch.dict(st, changes):
                self.assertFalse(self.w._pad_followup())
        with patch.object(self.w.source, 'clock', return_value=self.w.last_frame_at + 2):
            self.assertFalse(self.w._pad_followup())
        self.w.people[0].priority_used = True
        self.assertFalse(self.w._pad_followup())
        self.assertFalse(self.queued())

    def test_only_one_prioritized_followup_even_with_a_longer_pad_policy(self):
        self.p.liveness = LivenessDetector(required_frames=3)
        for _ in range(3):
            self.step(True)
        self.assertEqual([c[2] for c in self.checks], [False, True, False])
        self.assertEqual([e['liveness_frames'] for e in self.queued()], [3])

    def test_early_turn_is_bounded_and_keeps_three_live_frames(self):
        self.w.fast_recognition = True
        for live,px in [(None,55),(None,60),(True,82),(True,89)]:
            self.step(live,px)
        self.assertFalse(self.queued())
        self.step(True,95)
        self.assertEqual([c[2] for c in self.checks], [False,True,False,True,True])
        self.assertEqual([e['liveness_frames'] for e in self.queued()], [3])

    def enable_fast(self):
        self.profiles.update('front', min_face_px=48, role='entry', fast_recognition=True,
                             liveness_mode='required', observation_source='frigate_restream',
                             trust_local_video_network=True)
        self.w.fast_recognition=True
        self.engine.liveness_work=lambda service:nullcontext()

    def test_cpu_pad_runs_during_embedding_and_cannot_rescue_a_spoof(self):
        self.enable_fast()
        self.step(True)
        entered=threading.Event()
        embed=self.engine.embed_face
        def overlap(image,face):
            self.assertTrue(entered.wait(1))
            return embed(image,face)
        def cpu(service):
            entered.set()
            return nullcontext()
        with patch.object(self.p.liveness,'providers',return_value=['CPUExecutionProvider']), \
             patch.object(self.engine,'liveness_work',side_effect=cpu) as work, \
             patch.object(self.engine,'embed_face',side_effect=overlap):
            self.step(False)
            work.assert_called_once()
        self.step(True)
        self.assertFalse(self.queued())

    def test_parallel_path_requires_three_results_and_never_counts_small_frames(self):
        self.enable_fast()
        with patch.object(self.p.liveness,'providers',return_value=['CPUExecutionProvider']), \
             patch.object(self.engine,'liveness_work',return_value=nullcontext()) as work, \
             patch.object(self.p,'record_timing',wraps=self.p.record_timing) as timings:
            self.step(None,55)
            self.step(None,63)
            work.assert_not_called()
            self.step(True,70)
            self.step(True,85)
            self.assertFalse(self.queued())
            self.step(True,100)
            self.assertEqual(work.call_count,3)
            self.assertEqual(sum(c.args[0]=='entry_pad_join' for c in timings.call_args_list),3)
        self.assertEqual([e['liveness_frames'] for e in self.queued()],[3])

    def test_busy_worker_and_fallback_use_regular_pad(self):
        self.enable_fast()
        self.step(True)
        with patch.object(self.m._pad_worker,'submit',side_effect=AssertionError('unexpected job')), \
             patch.object(self.p.liveness,'providers',return_value=['CPUExecutionProvider']) as providers:
            with self.m._pad_slot:
                self.step(True)
            providers.return_value=['OpenVINOExecutionProvider']
            self.step(True)
        self.assertEqual([e['liveness_frames'] for e in self.queued()],[3])

    def test_prepared_result_bound_to_one_frame_track_and_subject_history(self):
        from app.stream_observation import _FramePad
        from concurrent.futures import Future
        self.step(True)
        session=self.m.sessions[self.w.active]
        st=session['st']
        record=self.reader.record
        face=self.faces[0]
        def prepare():
            job=_FramePad(session,record,face,self.p.liveness)
            job.future=Future()
            job.future.set_result({'live':True})
            return job
        args=(record['image'],face,self.p.liveness)
        for change in ({'frame_key':(1,55)}, {'decision':object()}, {'stream_proof':{}},
                       {'stream_proof':dict(st['stream_proof'],track='other')}):
            self.assertIsNone(prepare().take(dict(st,**change),*args))
        self.assertIsNone(prepare().take(st,record['image'].copy(),face,self.p.liveness))
        job=prepare()
        self.assertTrue(job.take(st,*args)['live'])
        self.assertIsNone(job.take(st,*args))

    def test_entry_turn_requires_a_live_subject_and_resets(self):
        self.w.fast_recognition = True
        turns = []
        def detect(*args, **kwargs):
            turns.append(getattr(self.lock._local, 'entry', False))
            return self.detect(*args, **kwargs)
        self.engine.detect_frame_record = detect
        for sample, px in [(None, 55), (True, 80), (True, 90), (True, 100)]:
            self.step(sample, px)
            self.assertFalse(self.lock._local.entry)
        self.assertEqual(turns, [False, False, True, True])
        self.assertEqual(len(self.queued()), 1)

    def test_entry_cannot_jump_an_urgent_deferred_or_embedding_turn(self):
        routine = dict(kind=CONFIRMATION, arrived=1, pending=True, urgent_at=2)
        entry = dict(kind=CONFIRMATION, arrived=1, pending=True, entry=True)
        self.lock._queue = {1: routine, 2: entry}
        self.assertEqual(self.lock._priority(1.5), 2)
        self.assertEqual(self.lock._priority(2), 1)
        for option in ({'deferred': True}, {'pair': object()}):
            with patch.dict(routine, option):
                self.assertEqual(self.lock._priority(1.5), 1)
        with patch.dict(entry, pending=False):
            self.assertEqual(self.lock._priority(1.5), 1)

    def test_entry_region_rechecks_scene_after_queueing(self):
        self.w.fast_recognition = True
        self.step(True)
        frame = dict(self.reader.record, sequence=2, pts_ms=1300, arrived=self.w.last_frame_at + .15)
        with patch.object(self.w.source, 'clock', return_value=self.w.searched_at + .01) as clock:
            boxes, whole = self.w._entry_region(frame)
            self.assertEqual(len(boxes), 1)
            self.assertFalse(whole)
            self.assertEqual(self.w._entry_region(dict(frame, generation=2)), ((), True))
            self.assertEqual(self.w._entry_region(dict(frame, image=frame['image'][:100])), ((), True))
            self.assertTrue(self.w._entry_region(dict(frame, pts_ms=None))[1])
            clock.return_value += 1
            self.assertEqual(self.w._entry_region(frame), (boxes, True))
        self.assertFalse(self.queued())

    def test_actual_live_capture_replaces_undersized_gallery_crop(self):
        self.step(None, 58)
        self.step(True, 88)
        st = self.m.sessions[self.w.active]['st']
        self.assertEqual(int(st['best_recognized']['alice']['crop'][0, 0, 0]), 2)
        self.assertEqual(st['stream_samples'], 1)
        self.assertFalse(self.queued())

    def test_fast_entry_prioritizes_last_independent_sample_only(self):
        self.w.fast_recognition = True
        self.step(True)
        self.step(True)
        self.assertFalse(self.queued())
        self.step(True)
        self.assertEqual([c[2] for c in self.checks], [False, True, True])
        self.assertEqual([e['liveness_frames'] for e in self.queued()], [3])

    def test_fast_final_turn_never_converts_a_spoof_to_a_proof(self):
        self.w.fast_recognition = True
        for live in (True, True, False, True):
            self.step(live)
        self.assertFalse(self.queued())
        self.assertEqual([c[2] for c in self.checks], [False, True, True, False])

    def test_cpu_keeps_regular_live_reservation(self):
        self.engine.native_device = 'CPU'
        self.step(True)
        self.step(True)
        self.assertEqual([c[:3] for c in self.checks], [(WAKEUP, 0, False), (RECOGNITION, 1, False)])
        self.assertEqual(self.embeds, [(RECOGNITION, False)] * 2)
        self.assertFalse(self.queued())

    def test_fast_door_poll_requires_one_current_gpu_track_and_expires(self):
        self.step(True)
        now = self.w.source.clock()
        self.assertTrue(self.w._door_burst(now))
        self.assertEqual(self.w.rate(), 8)
        with patch.object(self.w.people[0], 'checks', 4):
            self.assertTrue(self.w._door_burst(now))
        self.assertFalse(self.w._door_burst(now + 2))
        for obj, field, value in ((self.w, 'missing_frame', True), (self.w, '_single_frame', False),
                                  (self.w, 'pad_required', False), (self.w, 'shadow', True),
                                  (self.engine, 'native_device', 'CPU'), (self.w.people[0], 'streak', 0)):
            with patch.object(obj, field, value):
                self.assertFalse(self.w._door_burst(now))
        self.assertFalse(self.queued())

    def test_reader_wakeup_never_grants_a_second_sample(self):
        from app.live_frames import LiveFrameReader
        reader = LiveFrameReader("rtsp://example.invalid/door")
        with patch.object(reader._decoded_changed, 'wait') as wait:
            wait.side_effect = lambda timeout: setattr(reader, 'decoded', dict(generation=1, sequence=1))
            reader.wait_for_change(None, .125)
            wait.assert_called_once()
        self.assertFalse(self.queued())
        reader.decoded = dict(generation=1, sequence=4)
        with patch.object(reader._decoded_changed, 'wait') as wait:
            reader.wait_for_change((1, 3), .125)
            reader.wait_for_change((0, 4), .125)
            wait.assert_not_called()
            wait.side_effect = lambda timeout: reader.decoded.update(sequence=5)
            reader.wait_for_change((1, 4), .125)
            wait.assert_called_once()
        self.assertFalse(self.queued())

    def test_unchanged_door_frame_waits_without_reusing_it(self):
        from app.live_frames import LiveFrameReader
        self.step(True)
        self.w.stop_event.clear()
        reader = LiveFrameReader("rtsp://example.invalid/door")
        with patch.object(LiveFrameReader, 'gpu_decoding', True), \
             patch.object(self.w, 'reader', reader), \
             patch.object(reader, 'frame_key', return_value=self.w.last_frame), \
             patch.object(reader, 'wait_for_change') as wait, \
             patch.object(self.w.stop_event, 'wait', return_value=False):
            self.w._wait_next(self.w.source.clock(), self.w.source.clock)
            wait.assert_called_once_with(self.w.last_frame, .125)
        self.assertEqual(self.m.sessions[self.w.active]['st']['stream_samples'], 1)
        self.assertFalse(self.queued())

    def test_small_stream_face_does_not_reserve_pad_or_earn_live_credit(self):
        with patch.object(self.engine, 'liveness_work', create=True) as work:
            self.step(None, 60)
            work.assert_not_called()
        st = self.m.sessions[self.w.active]['st']
        self.assertEqual(st['liveness']['live_frames'], 0)
        self.assertFalse(self.queued())

    def test_clearer_door_picture_wins_without_counting_as_an_extra_live_sample(self):
        from app.quality import FaceQuality

        washed = FaceQuality(.85, 90, .95, 1, .15, .9, .85, True)
        clear = FaceQuality(.80, 90, .95, .9, .92, .8, .90, True)
        with patch.object(self.m, '_quality', return_value=washed):
            self.step(True)
        st = self.m.sessions[self.w.active]['st']
        self.assertEqual(int(st['best_recognized']['alice']['crop'][0, 0, 0]), 1)
        with patch.object(self.m, '_quality', return_value=clear):
            self.step(True)
        self.assertEqual(int(st['best_recognized']['alice']['crop'][0, 0, 0]), 2)
        self.assertEqual(st['stream_samples'], 2)
        self.assertFalse(self.queued())
        self.step(True)
        self.assertEqual([row['liveness_frames'] for row in self.queued()], [3])
