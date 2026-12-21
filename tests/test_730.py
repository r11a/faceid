"""7.3.0: two or more people at the door (FaceID wake-up) and door rule A (report others)."""
import time
import unittest
from unittest.mock import Mock

import numpy as np

from app import event_sources, native_source
import test_6100 as native_tests
import test_stream_observation as stream_tests

face, watcher, SHAPE, ONE = native_tests.face, native_tests.watcher, native_tests.SHAPE, native_tests.ONE
LEFT = face(300, 400, 400, 520)
RIGHT = face(1400, 400, 1500, 520)


def kinds(source):
    return [(s['kind'], s['reason']) for s in source.sent]


class DoorFacesTest(unittest.TestCase):
    def test_a_far_or_outside_face_no_longer_ends_the_sighting(self):
        w, source = watcher(roi=[0.3, 0.0, 1.0, 1.0])
        w.frame(ONE, SHAPE, 0, 0); w.frame(ONE, SHAPE, .25, .25)
        small = face(100, 100, 130, 130)                 # 30 px, under the 40 px minimum
        outside = face(50, 400, 150, 520)                # centre outside the door area
        for t in (.5, 1.0, 1.5):
            w.frame(ONE + [small, outside], SHAPE, t, t)
        self.assertEqual([k for k, _ in kinds(source)], ['new'] + ['update'] * 4)
        self.assertEqual(w.state, 'face')

    def test_two_people_get_two_sightings_and_leave_on_their_own(self):
        w, source = watcher()
        for t in (0, .25):
            w.frame([LEFT, RIGHT], SHAPE, t, t)
        news = [s for s in source.sent if s['kind'] == 'new']
        self.assertEqual(len(news), 2)
        self.assertEqual(len({s['id'] for s in news}), 2)          # same frame: unique ids
        self.assertTrue(news[1]['id'].endswith('-2'))
        self.assertEqual(w.report()['people'], 2)
        for t in (1.0, 2.0, 3.0):                                  # the left person leaves
            w.frame([RIGHT], SHAPE, t, t)
        ends = [s for s in source.sent if s['kind'] == 'end']
        self.assertEqual([(s['id'], s['reason']) for s in ends], [(news[0]['id'], 'face_left')])
        self.assertEqual(w.active, news[1]['id'])

    def test_each_update_carries_its_own_box(self):
        w, source = watcher()
        for t in (0, .25, 1.0):
            w.frame([LEFT, RIGHT], SHAPE, t, t)
        updates = {s['id']: s['box']['box'] for s in source.sent if s['kind'] == 'update'}
        news = {s['id']: s['box']['box'] for s in source.sent if s['kind'] == 'new'}
        self.assertEqual(updates, news)

    def test_faces_that_cannot_be_told_apart_end_both_sightings(self):
        w, source = watcher()
        a, b = face(900, 400, 1000, 520), face(1060, 400, 1160, 520)   # 1.6 face widths apart
        for t in (0, .25):
            w.frame([a, b], SHAPE, t, t)
        # Both move to the middle: each face is near both people.
        w.frame([face(960, 400, 1060, 520), face(1000, 400, 1100, 520)], SHAPE, 1.0, 1.0)
        self.assertEqual(sorted(r for k, r in kinds(source) if k == 'end'), ['faces_crossed', 'faces_crossed'])

    def test_a_fourth_face_waits(self):
        w, source = watcher()
        faces = [face(100 + 400 * n, 400, 200 + 400 * n, 520) for n in range(4)]
        for t in (0, .25, .5):
            w.frame(faces, SHAPE, t, t)
        self.assertEqual(sum(s['kind'] == 'new' for s in source.sent), native_source.MAX_PEOPLE)

    def test_end_closes_every_sighting(self):
        w, source = watcher()
        for t in (0, .25):
            w.frame([LEFT, RIGHT], SHAPE, t, t)
        w.no_frame(1.5)
        self.assertEqual([r for k, r in kinds(source) if k == 'end'], ['stream_unavailable'] * 2)
        self.assertIsNone(w.active)

    def test_one_face_that_jumps_requires_a_new_sighting(self):
        # Spatial discontinuity must not inherit the original sighting.
        w, source = watcher()
        w.frame(ONE, SHAPE, 0, 0); w.frame(ONE, SHAPE, .25, .25)
        w.frame([LEFT], SHAPE, 1.0, 1.0)                           # six face widths away
        self.assertEqual([k for k, _ in kinds(source)], ['new', 'update', 'new'])
        self.assertEqual(len({s['id'] for s in source.sent if s['kind'] == 'new'}), 2)

    def test_a_walking_face_stays_one_sighting(self):
        # 7.6.3 dropped a face that moved further than its own width between two checks, so
        # FaceID woke only when the person nearly stood still (2.2 s in 31 recorded walks).
        w, source = watcher()
        for n in range(6):
            w.frame([face(200 + 220 * n, 400, 300 + 220 * n, 520)], SHAPE, n / 2, n / 2)
        self.assertEqual([k for k, _ in kinds(source)], ['new'] + ['update'] * 5)

    def test_two_people_walking_together_keep_their_own_sightings(self):
        w, source = watcher()
        for n in range(5):                                         # 1.8 face widths per check, 6 apart
            x = 200 + 180 * n
            w.frame([face(x, 400, x + 100, 520), face(x + 600, 420, x + 700, 540)], SHAPE, n / 2, n / 2)
        self.assertEqual([k for k, _ in kinds(source)].count('new'), 2)
        self.assertFalse([s for s in source.sent if s['kind'] == 'end'])

    def test_a_wide_move_is_never_guessed_between_two_people(self):
        w, source = watcher()
        w.frame([LEFT, face(700, 400, 800, 520)], SHAPE, 0, 0)
        w.frame([face(500, 400, 600, 520)], SHAPE, .5, .5)         # two widths from both
        self.assertEqual([k for k, _ in kinds(source)], ['new', 'new', 'new'])
        self.assertEqual([person.streak for person in w.people], [0, 0, 1])


class TwoPeopleStreamTest(unittest.TestCase):
    _base = stream_tests.StreamTests
    setUp, frame = _base.setUp, _base.frame
    face = _base.face

    def sighting(self, eid, box):
        now = time.time()
        self.m.sighting(event_sources.sighting(source='native', event_id=eid, camera='front', kind='new',
                                               start_time=now, ended=False,
                                               box={'box': box, 'frame_time': now, 'space': 'stream'}))
        return self.m.sessions.get(eid)

    def use_native(self):
        self.profiles.set_wakeup('front', event_source='native')
        self.m.native.reader = Mock(return_value=self.reader)

    def two_faces(self, n):
        return [self.face(n, bbox=[2, 30, 42, 70]), self.face(n, bbox=[58, 30, 98, 70])]

    def test_each_person_is_bound_to_the_face_in_its_own_box(self):
        self.use_native()
        left = self.sighting('native-front-1', [0.0, 0.0, 49.0, 100.0])
        right = self.sighting('native-front-1-2', [51.0, 0.0, 100.0, 100.0])
        for n in (1, 2, 3, 4):
            self.frame(n, self.two_faces(n))
        self.assertTrue(left['st']['done'])
        self.assertTrue(right['st']['done'])
        self.assertNotEqual(left['track'], right['track'])
        # Door rule A: each request goes out; the others at the door are reported.
        self.assertEqual((left['st']['others_at_door'], right['st']['others_at_door']), (1, 1))
        self.assertEqual(self.p._others_at_door('native-front-1', left['st'])['others_at_door']['count'], 1)

    def test_two_people_swapping_places_reset_both(self):
        self.use_native()
        left = self.sighting('native-front-1', [0.0, 0.0, 100.0, 100.0])
        right = self.sighting('native-front-1-2', [51.0, 0.0, 100.0, 100.0])
        left['frigate_box']['box'] = [0.0, 0.0, 49.0, 100.0]
        a, b = [2, 30, 42, 70], [58, 30, 98, 70]
        self.frame(1, [self.face(1, bbox=a), self.face(1, bbox=b, other=True)])
        self.frame(2, [self.face(2, bbox=a), self.face(2, bbox=b, other=True)])
        self.frame(3, [self.face(3, bbox=b), self.face(3, bbox=a, other=True)])   # swapped
        self.assertFalse(left['st'].get('done') or right['st'].get('done'))
        reasons = {item.get('reason') for item in left['timeline'] + right['timeline']}
        self.assertTrue(reasons & {'overlap_or_crossing', 'face_track_changed'})

    def test_a_face_inside_two_boxes_binds_to_neither(self):
        self.use_native()
        whole = self.sighting('native-front-1', [0.0, 0.0, 100.0, 100.0])
        right = self.sighting('native-front-1-2', [51.0, 0.0, 100.0, 100.0])
        for n in (1, 2, 3, 4):
            self.frame(n, self.two_faces(n))
        self.assertFalse(whole['st'].get('done'))
        self.assertFalse(right['st'].get('done'))
        self.assertTrue(self.integration._queue.empty())

    def test_a_face_outside_the_box_no_longer_blocks_a_lone_person(self):
        self.use_native()
        session = self.sighting('native-front-1', [0.0, 0.0, 60.0, 60.0])
        for n in (1, 2, 3):
            self.frame(n, [self.face(n, bbox=[0, 0, 40, 40]), self.face(n, bbox=[88, 88, 99, 99])])   # a passer-by's face
        self.assertTrue(session['st']['done'])
        self.assertEqual(session['st']['others_at_door'], 1)

    def test_one_person_alone_reports_no_others(self):
        self.use_native()
        session = self.sighting('native-front-1', [0.0, 0.0, 100.0, 100.0])
        for n in (1, 2, 3):
            self.frame(n)
        self.assertTrue(session['st']['done'])
        self.assertFalse(session['st'].get('others_at_door'))
        self.assertEqual(self.p._others_at_door('native-front-1', session['st']), {})

if __name__ == '__main__':
    unittest.main()
