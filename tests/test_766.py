"""7.6.6: one event and one row per visit, a box that follows its face, a retry when nothing was sent,
and less processor time lost around the GPU and the video pipe."""
import io
import os
import subprocess
import sys
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from app import vaapi_source
from app.native_source import CONFIRM_FPS, STALE_SECONDS, Watcher
import test_6100 as native_tests
import test_730 as two_people

URL, SHAPE = native_tests.URL, (100, 900, 3)


class VisitTests(unittest.TestCase):
    """A FaceID wake-up camera with the real trigger, observer and decision."""
    _base = two_people.TwoPeopleStreamTest._base
    setUp, face, trigger = _base.setUp, _base.face, _base.trigger
    use_native = two_people.TwoPeopleStreamTest.use_native

    def door(self):
        self.use_native()
        w = Watcher(self.m.native, 'front', URL, self.profiles.get('front'))
        w.reader = self.reader
        self.m.native.watchers['front'] = w
        self.m.native.on_release = self.integration.journal.release_later       # as start-up connects them
        self.sequence = 0
        return w

    def see(self, w, *places):
        """One picture with a face at each place, checked by the camera's loop."""
        self.sequence += 1
        self.faces = [self.face(self.sequence, bbox=[x, 20, x + 40, 70]) for x in places]
        self.reader.record = {'sequence': self.sequence, 'generation': self.reader.generation,
                              'arrived': time.monotonic(), 'pts_ms': 1000 + self.sequence * 100,
                              'image': np.full(SHAPE, self.sequence, np.uint8)}
        w._dispatch_detection(self.reader.record, self.faces, 0, self.engine, time.monotonic())

    def open_event(self, w, x=100):
        self.see(w, x)
        self.assertIsNotNone(w.active)
        return self.m.sessions[w.active]

    def queued(self):
        items = []
        while not self.integration._queue.empty():
            items.append(self.integration._queue.get_nowait())
        return items

    def test_a_walking_person_keeps_one_event_and_one_proof(self):
        # Match the 100 ms PTS step in see(). CPU speed and the Windows
        # clock resolution must not decide whether two samples are distinct.
        clock = time.monotonic()
        wall = time.time() - clock
        for target, value in [('time.monotonic', lambda: clock), ('time.time', lambda: wall + clock)]:
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.m.native.clock, self.m.native.wall = time.monotonic, time.time
        w = self.door()
        live = {'state': 'live', 'live': True, 'score': .9, 'face_px': 80}
        self.p.liveness.analyze.return_value = {**live, 'state': 'spoof', 'live': False}
        session = self.open_event(w, 20)
        for step in range(1, 9):                 # 90 px between two checks of a 40 px face
            clock += .1
            if step == 6:
                self.p.liveness.analyze.return_value = live
            self.see(w, 20 + 90 * step)
            if step < 8:
                self.assertFalse(session['st']['done'])
                self.assertTrue(self.integration._queue.empty())
        self.assertEqual(w.wakes, 1)
        self.assertEqual(list(self.m.sessions), [session['eid']])
        self.assertTrue(session['st']['done'])
        self.assertEqual([event['event_id'] for event in self.queued()], [session['eid']])
        self.assertNotIn('association_ambiguous', {item.get('reason') for item in session['timeline']})

    def test_the_box_moves_only_with_its_own_face(self):
        w = self.door()
        session = self.open_event(w)
        self.see(w, 130)
        self.assertEqual(session['frigate_box']['box'], [110.0, 0.0, 190.0, 95.0])
        self.see(w, 600)                         # a face elsewhere is somebody else
        self.assertEqual(session['frigate_box']['box'], [110.0, 0.0, 190.0, 95.0])
        self.assertEqual(session['st']['stream_samples'], 0)
        self.assertEqual(w.wakes, 2)

    def test_an_older_trigger_box_never_moves_the_box_back(self):
        w = self.door()
        session = self.open_event(w)
        self.see(w, 130)
        followed = session['frigate_box']
        self.m.native.emit(w, 'update', event_id=session['eid'],
                           box={**followed, 'box': [0, 0, 1, 1], 'frame_time': followed['frame_time'] - .2})
        self.assertIs(session['frigate_box'], followed)

    def test_a_face_outside_the_door_area_opens_no_second_row(self):
        w = self.door()
        w.roi = [0.0, 0.0, 0.5, 1.0]
        with patch('app.stream_observation.ANCHOR_REFRESH_INTERVAL', 0):
            for _ in range(3):
                self.see(w, 100, 600)
        self.assertEqual(w.wakes, 1)
        self.assertFalse(self.m.camera_sightings)

    def test_a_short_video_restart_keeps_the_event_and_drops_its_evidence(self):
        w = self.door()
        session = self.open_event(w)
        self.see(w, 100)
        self.assertEqual(session['st']['stream_samples'], 2)
        self.reader.generation = 2
        self.see(w, 100)
        self.assertEqual((w.wakes, w.active), (1, session['eid']))
        self.assertEqual(session['st']['stream_samples'], 1)
        self.assertEqual(self.queued(), [])
        self.see(w, 100); self.see(w, 100)
        self.assertEqual([event['event_id'] for event in self.queued()], [session['eid']])

    def test_a_restart_without_new_video_still_ends_the_event(self):
        w = self.door()
        session = self.open_event(w)
        self.reader.generation = 2
        w._dispatch_detection(None, [], None, self.engine, time.monotonic() + STALE_SECONDS)
        self.assertIsNone(w.active)
        self.assertNotIn(session['eid'], self.m.sessions)

    def test_the_trigger_returns_to_its_normal_rate_after_recognition(self):
        w = self.door()
        self.reader.gpu_decoding = True
        self.open_event(w)
        self.assertEqual(w.rate(), CONFIRM_FPS)
        self.see(w, 100)
        self.assertEqual(w.rate(), CONFIRM_FPS)     # named, but the door still needs its third picture
        self.see(w, 100)
        self.assertEqual(w.rate(), w.fps)

    def submit(self, event):
        """What the connector's worker does with one queued request."""
        return self.integration.present(event)

    def test_a_request_blocked_before_sending_is_asked_again_at_once(self):
        w = self.door()
        first = self.open_event(w)
        self.see(w, 100); self.see(w, 100)
        event, = self.queued()
        self.reader.generation = 2                # the video restarts before the request leaves
        result = self.submit(event)
        self.assertEqual((result['state'], result['reason']), ('blocked', 'stream_association_changed'))
        self.integration.transport.call.assert_not_called()
        self.assertNotIn(first['eid'], self.m.sessions)
        self.see(w, 100)                          # the next picture opens the retry
        self.assertNotEqual(w.active, first['eid'])
        self.see(w, 100); self.see(w, 100)
        retry, = self.queued()
        self.assertEqual(self.submit(retry)['state'], 'relay_activated')
        self.integration.transport.call.assert_called_once()

    def test_a_sent_or_refused_request_is_not_repeated(self):
        w = self.door()
        for status in ('relay_activated', 'denied'):
            with self.subTest(status=status):
                self.integration.transport.call.return_value = {'status': status, 'reason': 'policy'}
                w.end('test'); self.m.native.release('front')
                session = self.open_event(w)
                self.see(w, 100); self.see(w, 100)
                event, = self.queued()
                self.assertEqual(self.submit(event)['state'], status)
                self.see(w, 100)
                self.assertEqual(w.active, session['eid'])
                self.assertFalse(self.m.native.claim('front', 'alice', 'another'))

    def test_a_lasting_fault_is_not_retried(self):
        w = self.door()
        session = self.open_event(w)
        self.see(w, 100); self.see(w, 100)
        event, = self.queued()
        event['person_id'] = 'somebody-else'
        self.assertEqual(self.submit(event)['reason'], 'identity_changed')
        self.see(w, 100)
        self.assertEqual(w.active, session['eid'])


class VisitRowTests(unittest.TestCase):
    _base = two_people.TwoPeopleStreamTest._base
    setUp, frame, face, trigger = _base.setUp, _base.frame, _base.face, _base.trigger

    def test_a_camera_track_beside_a_recognized_event_shares_its_visit(self):
        session = self.trigger()
        self.frame(1); self.frame(2)                            # recognized, waiting for the door proof
        with patch('app.stream_observation.ANCHOR_REFRESH_INTERVAL', 0):
            for n in (3, 4):
                self.frame(n, [self.face(n, other=True)])       # no longer matches the event: a camera track
        track, = self.m.camera_sightings['front'].values()
        self.assertEqual((session['st']['best_person'], track['best_person']), ('Alice', 'Alice'))
        self.assertEqual(session['st']['recognition_occurrence'], 'arrival')
        self.assertEqual(track['recognition_occurrence'], 'presence_update')    # lists show a visit once
        self.assertEqual(track['visit_event_id'], session['eid'])


class ProcessorTimeTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == 'linux', 'Linux pipes')
    def test_the_video_pipe_holds_a_megabyte(self):
        import fcntl
        sizes = []

        def launch(args, **kwargs):
            process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)'], **kwargs)
            sizes.append(process)
            return process
        capture = vaapi_source.VaapiCapture('rtsp://x', popen=launch)
        self.addCleanup(capture.release)
        self.assertEqual(fcntl.fcntl(sizes[0].stdout.fileno(), fcntl.F_GETPIPE_SZ), vaapi_source.PIPE_BYTES)

    def test_a_pipe_that_cannot_grow_is_used_as_it_is(self):
        vaapi_source._widen_pipe(io.BytesIO())
        read, write = os.pipe()
        os.close(write)
        stream = os.fdopen(read, 'rb')
        stream.close()
        vaapi_source._widen_pipe(stream)


if __name__ == '__main__':
    unittest.main()
