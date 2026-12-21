"""7.6.7: one loop per FaceID wake-up camera. The first picture with a face opens the event and every
check is a sample, the search stays around the followed face, and saving never holds the loop."""
import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from app import native_openvino
from app.audit import AuditStore
from app.live_frames import LiveFrameReader
import test_6100 as native_tests
import test_766 as visits
import test_engine

ONE, SHAPE, face, watcher = native_tests.ONE, native_tests.SHAPE, native_tests.face, native_tests.watcher


class DoorCamera:
    """A door camera with the real trigger, observer and decision."""
    _base = visits.VisitTests
    setUp, face, trigger, use_native = _base.setUp, _base.face, _base.trigger, _base.use_native
    door, see, open_event, queued = _base.door, _base.see, _base.open_event, _base.queued

    def named(self, *people):
        """Who the gallery finds in the next pictures."""
        (self.gallery.persons_dir / 'bob').mkdir(exist_ok=True)
        self.gallery.persons = lambda: {'alice': {'name': 'Alice'}, 'bob': {'name': 'Bob'}}
        self.gallery.match_candidates.side_effect = [
            [(name.lower(), name, .9), ('other', 'Other', .1)] for name in people]

    def virtual_time(self):
        """Everything runs on `self.clock`, so minutes at a door take no time."""
        self.clock = 1000.0
        wall = time.time() - self.clock
        for target, value in (('time.monotonic', lambda: self.clock), ('time.perf_counter', lambda: self.clock),
                              ('time.time', lambda: wall + self.clock),
                              ('app.mqtt_listener.ACCESS1_POST_GATE_SECONDS', 0)):
            patcher = patch(target, value)
            patcher.start(); self.addCleanup(patcher.stop)
        self.m.native.clock, self.m.native.wall = time.monotonic, time.time


class LoopTests(DoorCamera, unittest.TestCase):
    def test_the_first_three_pictures_ask_access1(self):
        w = self.door()
        session = self.open_event(w)
        self.assertEqual((session['st']['attempts'], session['st']['stream_samples']), (1, 1))
        with patch.object(self.m, 'executor') as sampler:
            self.m.tick()                           # the periodic sampler leaves this camera alone
        sampler.submit.assert_not_called()
        self.see(w, 100)
        self.assertEqual(self.queued(), [])
        self.see(w, 100)
        event, = self.queued()
        self.assertEqual((event['event_id'], event['evidence_source'], event['liveness_frames']),
                         (session['eid'], 'bounded_local_stream', 3))

    def test_the_same_picture_never_counts_twice(self):
        w = self.door()
        session = self.open_event(w)
        self.see(w, 100)
        self.sequence -= 1
        self.see(w, 100)                            # the same pixels once more
        record = dict(self.reader.record, sequence=99, pts_ms=9000, arrived=time.monotonic())
        self.reader.record = record
        w._dispatch_detection(record, [self.face(99, bbox=[100, 20, 140, 70])], 0, self.engine, time.monotonic())
        self.assertEqual(session['st']['stream_samples'], 0)
        self.assertEqual(self.queued(), [])

    def test_a_new_angle_of_the_same_person_keeps_the_samples(self):
        # In 46 real events the tracker re-labelled a walking face 29 times (17 % of the samples).
        w = self.door()
        session = self.open_event(w)
        self.see(w, 100)
        original = self.face
        self.face = lambda n, bbox: original(n, bbox=bbox, other=True)
        self.see(w, 100)
        self.assertIn('face_track_rebound', {item['stage'] for item in session['timeline']})
        self.assertEqual([event['event_id'] for event in self.queued()], [session['eid']])

    def test_somebody_else_in_the_same_place_starts_at_zero(self):
        w = self.door()
        self.named('Alice', 'Alice', 'Bob', 'Alice')
        session = self.open_event(w)
        self.see(w, 100)
        self.see(w, 100)
        self.assertEqual((session['st']['stream_samples'], session['st']['liveness_subject']), (1, 'bob'))
        self.see(w, 100)
        self.assertEqual((session['st']['stream_samples'], session['st']['liveness_subject']), (1, 'alice'))
        self.assertEqual(self.queued(), [])

    def test_the_next_person_in_the_same_place_gets_an_own_request(self):
        w = self.door()
        self.named('Alice', 'Alice', 'Alice', 'Bob', 'Bob', 'Bob', 'Alice', 'Alice', 'Alice')
        requests = []
        for visitor in range(3):
            self.open_event(w); self.see(w, 100); self.see(w, 100)
            requests.append([event['slug'] for event in self.queued()])
            self.see(w)                             # one picture without a face
        self.assertEqual(requests, [['alice'], ['bob'], []])    # Alice is back: already asked at this door
        self.assertEqual(w.wakes, 3)

    def test_the_next_person_is_seen_also_after_the_first_event_left_the_memory(self):
        w = self.door()
        self.named('Alice', 'Alice', 'Alice', 'Bob', 'Bob', 'Bob')
        first = self.open_event(w); self.see(w, 100); self.see(w, 100)
        self.see(w, 100)                                        # Alice waits for the door
        self.m.finish(first, 'access1_accepted')
        self.p.events.pop(first['eid'])                         # the end-of-event worker is done with it
        self.see(w, 100)
        self.assertEqual((w.wakes, w.rate()), (1, 2.0))
        self.see(w)
        for _ in range(3):
            self.see(w, 100)
        self.assertEqual([event['slug'] for event in self.queued()], ['alice', 'bob'])

    def test_a_face_seen_only_once_leaves_no_row(self):
        self.p.audit = AuditStore(self.root / 'events.db')
        self.gallery.match_candidates.return_value = []
        self.gallery.save_unknown = Mock(return_value=None)
        w = self.door()
        for checks in (1, 2):
            session = self.open_event(w)
            for _ in range(checks - 1):
                self.see(w, 100)
            w.end('face_left')
            session['st']['last_try'] = 0
            with patch.object(self.p, '_post_event'):
                self.p._finalize_events()
            self.assertEqual(len(self.p.audit.recent()), checks - 1)

    def test_an_unused_first_picture_does_not_stop_the_event(self):
        w = self.door()
        self.m._quality = lambda *args: SimpleNamespace(usable=False)
        session = self.open_event(w)
        self.assertEqual(session['st']['attempts'], 0)
        self.m._quality = lambda *args: SimpleNamespace(usable=True, score=.9, to_dict=lambda: {'score': .9})
        for _ in range(3):
            self.see(w, 100)
        self.assertEqual([event['event_id'] for event in self.queued()], [session['eid']])


class WalkTests(DoorCamera, unittest.TestCase):
    """Real walks through the real trigger, observer and decision. Every unit test passed while 7.6.3
    to 7.6.6 needed 2.2 s to wake up for a walking person, so this one watches the whole way."""
    CHECK_SECONDS = .15         # detection, face vector and liveness on an N100
    SCALE = 8                   # smaller pictures only make the test quicker

    def test_recorded_walks_reach_the_door_quickly_and_as_one_event(self):
        walks = json.loads((Path(__file__).parent / 'fixtures/door_walks.json').read_text(encoding='utf-8'))['walks']
        self.virtual_time()
        self.m._quality = lambda image, face, *profile: SimpleNamespace(
            usable=face.usable, score=.9, frontal=.8, to_dict=lambda: {'score': .9})
        self.p.liveness.analyze.side_effect = lambda image, face: {
            'state': 'live' if face.live else 'spoof', 'live': face.live, 'score': .9, 'face_px': 80}
        w = self.door()
        w.min_face_px = 0
        self.reader.gpu_decoding = True
        waits = []
        for walk in walks:
            self.clock += 5
            for _ in range(3):                                      # the door area is empty
                self.clock += 1
                self.picture(w, walk['size'], self.clock, [])
            waits.append(self.walk(w, **walk))
        answered = sorted(wait for wait in waits if wait is not None)
        seen = (len(answered), answered[len(answered) // 2], answered[int(len(answered) * .9)], w.wakes / len(walks))
        self.assertEqual(seen[0], len(walks), seen)     # in real time 7.6.6 opened 61 of 62,
        self.assertLess(seen[1], 1.2, seen)             # took 3.1 s,
        self.assertLess(seen[2], 2.2, seen)             # one walk in ten more than 4.4 s,
        self.assertLess(seen[3], 1.25, seen)            # and opened 1.37 events per walk

    def picture(self, w, size, arrived, face):
        self.sequence += 1
        faces = []
        if face:
            faces = [self.face(self.sequence % 90 + 1, bbox=[value / self.SCALE for value in face[:4]])]
            faces[0].usable, faces[0].live = bool(face[4]), bool(face[5])
        pixel = np.array([*divmod(self.sequence, 250), 0], np.uint8)
        self.reader.record = {'sequence': self.sequence, 'generation': 1, 'arrived': arrived, 'pts_ms': arrived * 1000,
                              'image': np.broadcast_to(pixel, (size[1] // self.SCALE, size[0] // self.SCALE, 3))}
        w._dispatch_detection(self.reader.record, faces, 0, self.engine, self.clock)

    def walk(self, w, size, pictures):
        """Seconds from the first usable face until Access1 is asked; every check takes the newest picture."""
        start, shown, asked = self.clock, None, None
        visible = next(start + row[0] for row in pictures if len(row) > 1 and row[5])
        while self.clock < start + pictures[-1][0]:
            began = self.clock
            newest = max((row for row in pictures if start + row[0] <= began), key=lambda row: row[0], default=None)
            self.clock = began + self.CHECK_SECONDS
            if newest is not shown:
                shown = newest
                self.picture(w, size, start + newest[0], newest[1:])
                if self.queued() and asked is None:
                    asked = self.clock - visible
            self.clock = max(self.clock, began + 1 / w.rate())
        return asked


class SavingTests(DoorCamera, unittest.TestCase):
    """The loop never waits for Access1, the disk or MQTT."""
    def setUp(self):
        DoorCamera.setUp(self)
        self.p.audit = AuditStore(self.root / 'events.db')
        self.p.audit_async = True
        self.order, self.gate = [], threading.Event()
        save = self.p.audit.save_evidence
        self.p.audit.save_evidence = lambda *a: (self.order.append('picture'), save(*a))[1]

        def asked(event):
            self.order.append('request')
            return self.gate
        self.integration.enqueue = asked
        self.addCleanup(self.drain)

    def drain(self):
        self.gate.set()
        for name in ('_records_executor', '_audit_executor'):
            writer = self.p.__dict__.pop(name, None)
            if writer is not None:
                writer.shutdown(wait=True)

    def recognize(self, w):
        session = self.open_event(w)
        self.p._audit_flush()                       # the wake-up picture is written before anything else
        self.order.clear()
        started = time.monotonic()
        self.see(w, 100); self.see(w, 100)
        return session, time.monotonic() - started

    def test_the_loop_goes_on_while_the_request_is_still_waiting(self):
        w = self.door()
        with patch('app.mqtt_listener.ACCESS1_POST_GATE_SECONDS', 5):
            session, seconds = self.recognize(w)
            self.assertTrue(session['st']['done'])
            self.assertLess(seconds, 2)             # nobody waited for the request to leave
            self.assertEqual(self.order, ['request'])
            self.gate.set()
            self.drain()
        self.assertEqual(self.order[:2], ['request', 'picture'])
        event = self.p.audit.event_detail(session['eid'])['event']
        self.assertEqual((event['status'], event['person']), ('recognized', 'Alice'))

    def test_a_slow_disk_does_not_hold_the_next_person(self):
        w = self.door()
        blocked, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        finalize = self.p.audit.finalize

        def slow(*args, **kwargs):
            blocked.set()
            release.wait(5)
            return finalize(*args, **kwargs)
        self.p.audit.finalize = slow
        self.gate.set()
        self.recognize(w)
        self.assertTrue(blocked.wait(2))            # Alice is being saved
        self.named('Bob', 'Bob', 'Bob')
        started = time.monotonic()
        for _ in range(3):
            self.see(w, 600)
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(self.order.count('request'), 2)

    def test_the_end_of_event_worker_never_saves_a_recognition_twice(self):
        w = self.door()
        self.p._publish_recognition = Mock()
        hold = threading.Event()
        self.p._save_off_thread({'processing_lock': threading.Lock()}, lambda: hold.wait(5))   # a full records thread
        session, _ = self.recognize(w)
        w.end('face_left')
        session['st']['last_try'] = 0
        with patch.object(self.p, '_post_event'):
            self.p._finalize_events()
        hold.set()
        self.drain()
        self.p._publish_recognition.assert_called_once()
        self.assertEqual(self.p.audit.event_detail(session['eid'])['event']['person'], 'Alice')


class SearchTests(unittest.TestCase):
    """Where each check looks: around the followed faces, and twice a second in the whole picture."""
    def setUp(self):
        self.now = 10.0
        self.w, self.source = watcher(trigger_fps=2)
        self.source.clock = lambda: self.now
        self.w.reader = SimpleNamespace(gpu_decoding=True)

    def frame(self, *faces):
        self.w.frame(list(faces), SHAPE, self.now, self.now)
        self.w.searched_at = self.now

    def look(self):
        selection = self.w._selection(self.w._confirming())
        return selection.get('whole', True), selection.get('around', [])

    def test_the_square_is_enough_until_the_whole_picture_is_due(self):
        self.assertEqual(self.w._selection(False), {})
        self.frame(*ONE)
        self.assertEqual(self.look(), (False, [(900, 400, 1000, 520)]))
        self.now += .49
        self.assertFalse(self.look()[0])
        self.now += .02                             # the whole picture keeps its two searches per second
        self.assertTrue(self.look()[0])
        self.now -= .4
        self.source.done.add(self.w.active)         # recognized: normal rate, but still followed both ways
        self.assertEqual(self.look(), (True, [(900, 400, 1000, 520)]))

    def test_the_whole_picture_is_searched_when_anything_is_unclear(self):
        self.frame(*ONE, face(100, 100, 200, 220))
        self.assertEqual(self.look(), (True, [(900, 400, 1000, 520), (100, 100, 200, 220)]))
        self.w.end('test'); self.frame(*ONE); self.frame()
        self.assertEqual(self.look(), (True, [(900, 400, 1000, 520)]))     # missed: looked for in both
        self.frame(*ONE); self.w.no_frame(self.now)
        self.assertTrue(self.look()[0])             # the video stopped

    def test_local_only_and_shadow_cameras_keep_their_search(self):
        for profile in ({'liveness_mode': 'local_only'}, {'event_source': 'frigate', 'native_shadow': True}):
            self.w, self.source = watcher(**profile)
            self.source.clock = lambda: self.now
            self.frame(*ONE)
            self.assertEqual(self.w._selection(True), {})

    def test_a_slow_camera_is_checked_when_its_next_picture_arrives(self):
        self.now, pictures = 0.0, [(1, 1)]

        class Reader:
            gpu_decoding = True

            def frame_key(reader):
                return pictures[0] if self.now < .2 else (1, 2)     # five pictures per second
        self.w.reader, self.w.last_frame = Reader(), (1, 1)
        self.w.stop_event = Mock()
        self.w.stop_event.wait.side_effect = lambda delay: setattr(self, 'now', self.now + delay)
        self.frame(*ONE)
        self.w._wait_next(0.0, lambda: self.now)
        self.assertTrue(.2 <= self.now < .22, self.now)             # not .33, a whole check later
        self.now, pictures[0] = 0.0, None                           # the video stopped: one more check at most
        self.w.reader.frame_key = lambda: None
        self.w._wait_next(0.0, lambda: self.now)
        self.assertLess(self.now, .36)
        self.now = 0.0
        self.source.done.add(self.w.active)                         # recognized: the normal rate, no waiting
        self.w._wait_next(0.0, lambda: self.now)
        self.assertEqual(self.now, .5)

    def test_only_a_search_of_the_whole_picture_restarts_its_clock(self):
        calls = []

        def detect(reader, *, admit, around=(), whole=True):
            calls.append(whole)
            return {'generation': 1, 'sequence': len(calls), 'arrived': self.now, 'whole_picture': whole}, ONE
        engine = SimpleNamespace(detect_frame_record=detect)
        self.w.reader = SimpleNamespace(gpu_decoding=True)
        for step in (0, .17, .34, .51):
            self.now = 20 + step
            confirming = self.w._confirming()
            _, faces, _ = self.w._detect(engine, confirming=confirming)
            self.w.frame(faces, SHAPE, self.now, self.now)
        self.assertEqual(calls, [True, False, False, True])


class AroundDetectorTests(unittest.TestCase):
    """The engine's search in a square at the camera's own resolution, beside the whole picture."""
    def setUp(self):
        patcher = patch.dict(sys.modules, {'insightface.app.common': SimpleNamespace(
            Face=lambda **fields: SimpleNamespace(embedding=None, **fields))})
        patcher.start(); self.addCleanup(patcher.stop)
        self.engine = test_engine.EngineTests().make_engine()
        self.parts, self.whole = [], []                     # the pictures each detector was given
        self.near, self.far = [], [[100, 300, 200, 420]]    # and what it finds in them
        self.engine.app.det_model = SimpleNamespace(detect=self.detector(self.whole, lambda: self.far))
        self.engine._around_detector = SimpleNamespace(
            detect=self.detector(self.parts, lambda: self.near), session=SimpleNamespace(on_failure=None))
        self.reader = LiveFrameReader('rtsp://fixture/door')
        self.reader.state, self.reader.generation = 'streaming', 1

    @staticmethod
    def detector(calls, boxes):
        def detect(image, max_num, metric):
            calls.append(image.shape)
            found = [box for box in boxes() if box]
            return (np.array([[*box, .9] for box in found], np.float32).reshape(-1, 5),
                    np.array([[[box[0] + 10 * n, box[1] + 5 * n] for n in range(5)] for box in found], np.float32).reshape(-1, 5, 2))
        return detect

    def search(self, *around, whole=False, shape=(1080, 1920, 3)):
        self.sequence = getattr(self, 'sequence', 0) + 1
        self.reader.decoded = {'sequence': self.sequence, 'generation': 1, 'arrived': time.monotonic(),
                               'image': np.zeros(shape, np.uint8), '_structured': True}
        self.parts.clear(); self.whole.clear()
        record, faces = self.engine.detect_frame_record(self.reader, around=around, whole=whole)
        self.assertEqual(record['whole_picture'], bool(self.whole))
        return faces

    PLACE = (900, 400, 1000, 520)       # its square is 320 pixels wide and starts at (790, 300)
    THERE = [110, 100, 210, 220]        # the same place inside that square

    def test_the_square_keeps_native_pixels_and_returns_picture_coordinates(self):
        self.near = [[120, 90, 220, 210]]
        found, = self.search(self.PLACE)
        self.assertEqual((self.parts, self.whole), ([(320, 320, 3)], []))
        self.assertEqual(found.bbox.tolist(), [910, 390, 1010, 510])
        self.assertEqual((found.kps[0].tolist(), found.kps[4].tolist()), ([910, 390], [950, 410]))

    def test_the_square_grows_with_the_face_and_stays_inside_the_picture(self):
        self.search((1500, 700, 1900, 1070))
        self.assertEqual(self.parts, [(1040, 1040, 3)])
        self.near = [[10, 5, 110, 125]]
        found, = self.search((0, 0, 100, 120))
        self.assertEqual(found.bbox.tolist(), [10, 5, 110, 125])     # a corner: no offset, and its edge is no cut
        self.search((10, 10, 110, 130), shape=(200, 300, 3))
        self.assertEqual(self.parts, [(200, 300, 3)])

    def test_anything_but_the_whole_followed_face_needs_the_whole_picture(self):
        for name, near in (('missing', []), ('cut', [[-5, 60, 90, 180]]), ('a neighbour is cut', [self.THERE, [250, 60, 322, 150]]),
                           ('only somebody else', [[5, 5, 60, 70]])):
            with self.subTest(name):
                self.near = near
                faces = self.search(self.PLACE)
                self.assertEqual((len(self.parts), self.whole), (1, [(1080, 1920, 3)]))
                self.assertIn([100, 300, 200, 420], [face.bbox.tolist() for face in faces])

    def test_ambiguous_live_square_expands_and_retains_the_small_neighbour(self):
        self.assertTrue(self.engine.supports_region_selection)
        self.near = [self.THERE, [239, 110, 291, 170]]
        self.far = [[905, 398, 1004, 521]]
        self.reader.decoded = {'sequence': 10, 'generation': 1, 'arrived': time.monotonic(),
                               'image': np.zeros((1080, 1920, 3), np.uint8), '_structured': True}
        def select_region(frame):
            self.assertIn('processing_started_monotonic', frame)
            self.assertEqual(frame['sequence'], 10)
            return (self.PLACE,), False
        record, found = self.engine.detect_frame_record(self.reader, select_region=select_region)
        self.assertTrue(record['whole_picture'])
        self.assertEqual((len(self.parts), len(self.whole)), (1, 1))
        self.assertEqual([f.bbox.tolist() for f in found], [self.far[0], [1029, 410, 1081, 470]])

    def test_a_small_face_the_whole_picture_misses_is_still_followed(self):
        self.near = [self.THERE]
        self.far = []                               # 64 pixel faces: found in 4 of 10 whole pictures, in every square
        found, = self.search(self.PLACE, whole=True)
        self.assertEqual(found.bbox.tolist(), list(self.PLACE))
        self.assertEqual((len(self.whole), len(self.parts)), (1, 1))
        self.far = [[905, 398, 1004, 521]]          # shown by the whole picture: no second search
        found, = self.search(self.PLACE, whole=True)
        self.assertEqual((found.bbox.tolist(), self.parts), (self.far[0], []))

    def test_two_followed_people_are_each_looked_for_and_never_counted_twice(self):
        left, right = self.PLACE, (1030, 400, 1130, 520)
        self.far = [list(right)]
        self.near = [self.THERE, [240, 100, 319, 220]]      # the square of the left one also shows the right one
        faces = self.search(left, right, whole=True)
        self.assertEqual(sorted(face.bbox.tolist() for face in faces), [list(left), list(right)])
        self.assertEqual(len(self.parts), 1)

    def test_only_a_search_of_the_whole_picture_is_remembered_for_others(self):
        self.near = [self.THERE]
        self.search(self.PLACE)
        _, faces = self.engine.detect_frame_record(self.reader)     # the same picture, asked by somebody else
        self.assertEqual((self.whole, faces[0].bbox.tolist()), ([(1080, 1920, 3)], [100, 300, 200, 420]))

    def test_without_the_square_every_search_takes_the_whole_picture(self):
        self.engine._around_detector = None
        self.assertFalse(self.engine.supports_region_selection)
        self.search(self.PLACE)
        self.assertEqual((self.whole, self.parts), ([(1080, 1920, 3)], []))
        self.assertFalse(self.engine.health()['around_face'])

    def test_a_failing_square_costs_only_the_shortcut(self):
        self.engine.app.models['detection'] = SimpleNamespace()
        self.engine._native_cache_dir = '/nowhere'
        with patch('app.native_openvino.prepare_around', side_effect=RuntimeError('no memory')), \
                self.assertLogs('faceid.engine', 'WARNING'):
            self.engine._prepare_around('GPU.0', 'f16')
        self.assertIsNone(self.engine._around_detector)
        prepared = SimpleNamespace(session=SimpleNamespace(on_failure=None))
        with patch('app.native_openvino.prepare_around', return_value=prepared) as prepare:
            self.engine._prepare_around('GPU.0', 'f16')
        self.assertEqual((prepare.call_args.args[1], prepare.call_args.kwargs['precision']), ('GPU.0', 'f16'))
        self.assertIs(self.engine._around_detector, prepared)
        self.assertEqual(prepared.session.on_failure, self.engine._native_failed)

    def test_a_gpu_fault_retires_the_square_too(self):
        square = self.engine._around_detector
        self.engine.native_device, self.engine._native_cpu_devices = 'GPU.0', ()
        self.engine._native_originals = {}
        self.engine._native_failed()
        self.assertIsNone(self.engine._around_detector)
        self.assertIsNone(square.session.on_failure)

    def test_the_square_is_the_same_model_at_320_pixels(self):
        created = []

        class Session:
            def __init__(self, core, model, device, shape, config):
                created.append((model, device, shape, dict(config)))
                self.inputs = [SimpleNamespace(name='x')]

            def run(self, names, feed):
                return [np.ones(1, np.float32)]
        detector = SimpleNamespace(session='whole', input_sizes=[(640, 640)], static_shape_sessions=True)
        with tempfile.TemporaryDirectory() as cache, patch('app.native_openvino.NativeSession', Session), \
                patch.dict(sys.modules, {'openvino': SimpleNamespace(Core=native_tests_core)}):
            view = native_openvino.prepare_around(detector, 'GPU', cache)
        (model, device, shape, config), = created
        self.assertIs(model, detector)
        self.assertEqual((device, shape), ('GPU', (1, 3, 320, 320)))
        self.assertEqual(config, {'INFERENCE_PRECISION_HINT': 'f16', 'GPU_QUEUE_THROTTLE': 'LOW'})
        self.assertEqual((view.input_sizes, view.static_shape_sessions), ([(320, 320)], False))
        self.assertEqual((detector.session, detector.input_sizes), ('whole', [(640, 640)]))


def native_tests_core():
    import test_6120
    return test_6120.FakeCore()


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = AuditStore(self.root / 'audit.db')
        self.addCleanup(self.store.settle, 0)
        self.log = self.root / 'audit.db-wal'

    def events(self, root=None):
        return sorted(event['event_id'] for event in AuditStore((root or self.root) / 'audit.db').recent())

    def test_one_connection_stays_open_only_while_the_history_is_written(self):
        self.store.start_event('a', 'front', 1)
        self.assertFalse(self.log.exists())         # closed, merged and synced after this one row
        self.store.keep_open = True
        self.store.start_event('b', 'front', 2)
        self.assertTrue(self.log.exists())
        self.store.settle()                         # written a moment ago
        self.assertTrue(self.log.exists())
        self.store._held_used -= 6
        self.store.pending_jobs(kind='clip')        # the job queue reads every 2 seconds; that is not use
        self.store.settle()
        self.assertFalse(self.log.exists())
        self.store.pending_jobs(kind='clip')
        self.assertIsNone(self.store._held)
        self.store.start_event('c', 'front', 3)     # and open again
        self.assertTrue(self.log.exists())
        self.assertEqual(self.events(), ['a', 'b', 'c'])

    def test_a_restored_history_never_receives_rows_of_the_old_one(self):
        from app.main import restore_audit
        data = self.root / 'data'; data.mkdir()
        self.store.start_event('restored', 'front', 1)
        shutil.copy(self.root / 'audit.db', data / 'audit.restore-pending')
        old = self.root / 'old'; old.mkdir()
        before = AuditStore(old / 'audit.db')
        before.keep_open = True
        self.addCleanup(before.settle, 0)
        for n in range(40):
            before.start_event(f'old-{n}', 'front', n)
        for name in ('audit.db', 'audit.db-wal', 'audit.db-shm'):       # FaceID was stopped in the middle
            shutil.copy(old / name, data / name)
        restore_audit(data)
        self.assertEqual(self.events(data), ['restored'])
        self.assertFalse((data / 'audit.restore-pending').exists())
        restore_audit(data)                         # nothing pending: nothing changes
        self.assertEqual(self.events(data), ['restored'])


if __name__ == '__main__':
    unittest.main()
