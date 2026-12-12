"""7.3.1: one Access1 request per person per door, and no sample from a face another face touches."""
import time
import unittest
from types import SimpleNamespace

from app import event_sources
from app.native_source import HOLD_SECONDS, NativeSource
import test_6100 as native_tests
import test_730 as two_people

face, watcher, SHAPE, ONE = native_tests.face, native_tests.watcher, native_tests.SHAPE, native_tests.ONE


class ClaimTest(unittest.TestCase):
    def test_one_event_per_person_and_camera_until_released(self):
        source = NativeSource(None, SimpleNamespace())
        self.assertTrue(source.claim('front', 'alice', 'e1'))
        self.assertTrue(source.claim('front', 'alice', 'e1'))     # the same event again
        self.assertFalse(source.claim('front', 'alice', 'e2'))    # same person, new event
        self.assertTrue(source.claim('front', 'bob', 'e2'))       # someone else
        self.assertTrue(source.claim('back', 'alice', 'e3'))      # another camera
        source.release('front')
        self.assertTrue(source.claim('front', 'alice', 'e2'))

    def test_released_only_after_the_door_area_was_empty_long_enough(self):
        w, source = watcher()
        small = face(900, 400, 920, 420)                         # under min_face_px, still a face
        for t in (0, .25, 1.0):
            w.frame(ONE, SHAPE, t, t)
        for t in (1.5, 2.5, 3.5, 4.5):                           # only a small face at the door
            w.frame([small], SHAPE, t, t)
        self.assertEqual(source.released, [])
        w.frame([], SHAPE, 5.0, 5.0)
        w.frame([], SHAPE, 6.0, 6.0)
        w.frame([], SHAPE, 5.0 + HOLD_SECONDS - .1, 6.9)
        w.frame(ONE, SHAPE, 7.0, 7.0)                            # back before the hold: nothing
        w.frame([], SHAPE, 7.5, 7.5)
        self.assertEqual(source.released, [])
        w.frame([], SHAPE, 8.5, 8.5)
        w.frame([], SHAPE, 7.5 + HOLD_SECONDS, 9.5)
        self.assertEqual(source.released, ['door'])

    def test_no_frames_prove_no_exit(self):
        w, source = watcher()
        for t in (0, .25):
            w.frame(ONE, SHAPE, t, t)
        w.no_frame(5.0)
        self.assertEqual(source.released, [])


class StreamTest(unittest.TestCase):
    _base, _two = two_people.TwoPeopleStreamTest._base, two_people.TwoPeopleStreamTest
    setUp, frame, face, trigger = _base.setUp, _base.frame, _base.face, _base.trigger
    sighting, use_native = _two.sighting, _two.use_native

    def end(self, eid):
        self.m.sighting(event_sources.sighting(source='native', event_id=eid, camera='front', kind='end',
                                               start_time=time.time(), ended=True))

    def requests(self):
        items = []
        while not self.integration._queue.empty():
            items.append(self.integration._queue.get_nowait()['event_id'])
        return items

    def test_the_same_person_asks_access1_once_until_the_door_was_empty(self):
        self.use_native()
        first = self.sighting('native-front-1', [0.0, 0.0, 100.0, 100.0])
        for n in (1, 2, 3):
            self.frame(n)
        self.assertTrue(first['st']['done'])
        self.end('native-front-1')
        second = self.sighting('native-front-2', [0.0, 0.0, 100.0, 100.0])
        for n in (4, 5, 6):
            self.frame(n)
        self.assertTrue(second['st']['done'])                    # still recognized and reported
        self.assertTrue(second['st']['same_person_at_door'])
        self.assertEqual(self.requests(), ['native-front-1'])
        self.end('native-front-2')
        self.m.native.release('front')                           # the door area was empty
        third = self.sighting('native-front-3', [0.0, 0.0, 100.0, 100.0])
        for n in (7, 8, 9):
            self.frame(n)
        self.assertEqual(self.requests(), ['native-front-3'])

    def test_frigate_events_are_not_claimed(self):
        for eid in ('event-1', 'event-2'):
            s = self.trigger(eid)
            for n in (1, 2, 3):
                self.frame(n)
            self.assertTrue(s['st']['done'])
            self.trigger(eid, kind='end', end_time=time.time())
        self.assertEqual(self.requests(), ['event-1', 'event-2'])

    def test_a_face_touched_by_an_unusable_face_is_no_sample(self):
        self.use_native()
        usable = lambda image, f, *a: SimpleNamespace(usable=f.bbox[2] - f.bbox[0] >= 20, score=.9, face_px=40,
                                                      to_dict=lambda: {'score': .9, 'sharpness': 100})
        self.m._quality = usable
        session = self.sighting('native-front-1', [0.0, 0.0, 100.0, 100.0])
        for n in (1, 2, 3):
            self.frame(n, [self.face(n), self.face(n, bbox=[70, 70, 85, 85])])   # 15 px, overlapping
        self.assertFalse(session['st'].get('done'))
        self.assertIn('overlap_or_crossing', {item.get('reason') for item in session['timeline']})
        self.assertEqual(self.requests(), [])
        for n in (4, 5, 6):
            self.frame(n, [self.face(n), self.face(n, bbox=[88, 88, 99, 99])])   # apart again
        self.assertTrue(session['st']['done'])

if __name__ == '__main__':
    unittest.main()
