"""7.6.8: somebody who has left may ask for the door again, whoever else stays in view."""
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np

from app.audit import AuditStore
from app.native_source import AWAY_SECONDS, NativeSource
from app.quality import FaceQuality
import test_6100 as native_tests
import test_767 as loop

ONE, SHAPE, face, watcher = native_tests.ONE, native_tests.SHAPE, native_tests.face, native_tests.watcher
CLEAR = FaceQuality(.81, 80, .92, .7, .8, .6, .8, True, .02)      # sharp and frontal


class ClaimTests(unittest.TestCase):
    def test_a_claim_ends_after_ten_seconds_without_its_person(self):
        source = NativeSource(None, SimpleNamespace())
        source.clock = lambda: 100.0
        guard, alice = ('guard', None), ('alice', None)
        self.assertTrue(source.claim('front', 'alice', 'first'))
        self.assertTrue(source.claim('back', 'alice', 'elsewhere'))
        for _ in range(60):
            source.present('front', [guard, alice], .5)             # still there, for half a minute
        for _ in range(60):
            source.present('front', [guard, ('alice', 130.0)], .5)  # turned away and back, not proven again yet
        source.present('front', [guard], AWAY_SECONDS - .5)
        self.assertFalse(source.claim('front', 'alice', 'second'))  # recognized again: the count starts over
        source.present('front', [guard], AWAY_SECONDS - .5)
        self.assertFalse(source.claim('front', 'alice', 'second'))
        source.present('front', [guard, ('alice', 20.0)], AWAY_SECONDS)     # only the portrait that hung there before
        self.assertTrue(source.claim('front', 'alice', 'third'))
        self.assertFalse(source.claim('back', 'alice', 'another'))  # every camera counts for itself

    def test_only_faces_in_view_and_only_video_time_count(self):
        w, source = watcher()
        other = face(100, 100, 200, 220)
        w.frame(ONE + [other], SHAPE, 0, 0)
        source.done.add(w.people[0].event)
        w.frame(ONE + [other], SHAPE, .5, .5)                       # recognized: named from this check on
        w.frame([other], SHAPE, 1.0, 1.0)                           # not in this picture
        w.no_frame(1.4)
        w.frame([other], SHAPE, 60.0, 60.0)                         # a minute without video is no absence
        self.assertEqual(source.here, [([], 0.0), ([True, False], .5), ([False], .5), ([], 0.0)])


class DoorTests(loop.DoorCamera, unittest.TestCase):
    """Minutes at a real door camera: the real trigger, observer, decision and claims."""
    WHO = {'alice': 0, 'bob': 1, 'stranger': 2}

    def setUp(self):
        loop.DoorCamera.setUp(self)
        self.virtual_time()
        self.named()                                                # alice and bob have an Access1 identity
        self.gallery.match_candidates.side_effect = self.recognize
        self.p.liveness.analyze.side_effect = lambda image, face: {
            'state': 'live' if face.live else 'spoof', 'live': face.live, 'score': .9, 'face_px': 80}
        self.p._save_off_thread = self.save
        self.w, self.requests = self.door(), []

    @staticmethod
    def save(st, save, gate=None, optional=False):
        with st['processing_lock']:
            save()

    def recognize(self, vector, limit):
        name = max(self.WHO, key=lambda who: vector[self.WHO[who]])
        return [(name, name.title(), .9 if name != 'stranger' else .2), ('other', 'Other', .1)]

    def look(self, seconds, *people, video=True):
        """Four pictures per second of (name, place, live); returns who Access1 was asked for."""
        before = len(self.requests)
        # Required PAD needs an actual 80 px sample. Scale the entire scene so
        # the relative distance between two walkers never changes.
        scale = 2 if self.w.pad_required else 1
        for _ in range(int(seconds * 4)):
            self.clock += .25
            if not video:
                self.w.no_frame(self.clock)
                continue
            self.sequence += 1
            faces = []
            for name, x, live in people:
                vector = np.zeros(4, np.float32)
                vector[self.WHO[name]], vector[3] = 1, self.sequence % 90 / 400
                faces.append(SimpleNamespace(bbox=np.array([x, 20, x + 40, 70], np.float32) * scale, det_score=.99, live=live,
                                             normed_embedding=vector / np.linalg.norm(vector)))
            self.reader.record = {'sequence': self.sequence, 'generation': 1, 'arrived': self.clock,
                                  'pts_ms': self.clock * 1000,
                                  'image': np.full((100 * scale, 900 * scale, 3), [*divmod(self.sequence, 250), 0], np.uint8)}
            self.w._dispatch_detection(self.reader.record, faces, 0, self.engine, self.clock)
            self.m.tick()
            for eid, st in list(self.p.events.items()):             # FaceID's sampler saves what had to wait
                self.p._schedule_held_records(eid, st)
            self.requests += [event['slug'] for event in self.queued()]
        return self.requests[before:]

    ALICE = ('alice', 100, True)
    POSTER = ('stranger', 600, False)
    GUARD = ('bob', 600, True)

    def test_a_poster_in_view_does_not_use_up_the_door(self):
        self.look(60, self.POSTER)
        for _ in range(3):                                          # until 7.6.7 only the first visit opened
            self.assertEqual(self.look(3, self.ALICE, self.POSTER), ['alice'])
            self.assertEqual(self.look(30, self.POSTER), [])

    def test_a_guard_in_view_is_asked_for_once_and_blocks_nobody(self):
        self.assertEqual(self.look(60, self.GUARD), ['bob'])
        for _ in range(2):
            self.assertEqual(self.look(3, self.ALICE, self.GUARD), ['alice'])
            self.assertEqual(self.look(30, self.GUARD), [])

    def test_somebody_who_stays_is_asked_for_once(self):
        self.assertEqual(self.look(120, self.ALICE, self.POSTER), ['alice'])
        for _ in range(4):                                          # looking away now and then
            self.assertEqual(self.look(AWAY_SECONDS - 2, self.POSTER), [])
            self.assertEqual(self.look(3, self.ALICE, self.POSTER), [])
        self.assertEqual(self.look(AWAY_SECONDS + .5, self.POSTER), [])
        self.assertEqual(self.look(3, self.ALICE, self.POSTER), ['alice'])

    def test_the_own_portrait_on_the_wall_does_not_count_as_being_there(self):
        portrait = ('alice', 600, False)
        self.look(20, portrait)
        for _ in range(2):
            self.assertEqual(self.look(3, self.ALICE, portrait), ['alice'])
            self.assertEqual(self.look(30, portrait), [])

    def test_a_stranger_who_takes_the_place_is_noticed_on_clear_pictures_only(self):
        self.p.audit = AuditStore(self.root / 'events.db')
        self.gallery.save_unknown = lambda *args, **kwargs: None
        turned = replace(CLEAR, frontal=.3)
        for pictures, sightings in (((turned, turned), 1), ((CLEAR, CLEAR), 2), ((CLEAR, turned), 2)):
            with self.subTest(frontal=[quality.frontal for quality in pictures]):
                self.look(15)
                self.m._quality = lambda *args: pictures[int(self.clock) % 2]       # this second and the next
                before = self.w.wakes
                self.assertEqual(self.look(3, self.ALICE), ['alice'])
                self.look(1, ('stranger', 110, True)); self.look(2, self.ALICE)     # one odd picture is no reason
                self.assertEqual(self.w.wakes - before, 1)
                self.assertEqual(self.look(5, ('stranger', 110, True)), [])
                self.assertEqual(self.w.wakes - before, sightings)
        # Alice may come back: she is away since the first strange picture, at most 2 of these 12.5 seconds.
        self.assertEqual(self.look(7.5, ('stranger', 110, True)), [])
        self.assertEqual(self.look(3, ('alice', 600, True), ('stranger', 110, True)), ['alice'])

    def test_an_ignored_face_stays_one_sighting_until_somebody_takes_its_place(self):
        self.m._quality = lambda *args: CLEAR
        self.gallery.match_ignored_detail.side_effect = lambda vector: (
            (.55, None, 'poster') if vector[self.WHO['stranger']] > .5 else (0.0, None, None))
        self.assertEqual(self.look(3, self.ALICE, self.POSTER), ['alice'])
        self.look(60, self.POSTER)
        self.assertEqual(self.w.wakes, 2)
        self.assertEqual([self.p.events[person.event]['final_decision'].status for person in self.w.people], ['ignored'])
        self.assertEqual(self.look(3, ('alice', 610, True)), ['alice'])

    def test_a_guest_who_waits_stays_one_sighting(self):
        self.m._quality = lambda *args: CLEAR
        self.p.guest_access = SimpleNamespace(
            threshold=.62, margin=.12, evaluate=Mock(return_value={'authorized': False}),
            candidates=lambda vector, **kwargs: [('guest:1', 'Guest', .9 if vector[self.WHO['stranger']] > .5 else .1)])
        self.look(60, ('stranger', 100, True))
        self.p.guest_access.evaluate.assert_called_once()
        self.assertEqual(self.w.wakes, 1)

    def test_a_face_that_was_never_live_is_examined_on_and_opens_once_it_is(self):
        self.assertEqual(self.look(45, ('alice', 100, False)), [])          # named at once, longer than one lease
        self.assertEqual(self.look(2, self.ALICE), ['alice'])

    def test_a_camera_without_video_proves_nobody_left(self):
        self.assertEqual(self.look(3, self.ALICE, self.POSTER), ['alice'])
        self.look(60, video=False)
        self.assertEqual(self.look(5, self.ALICE, self.POSTER), [])

    def test_somebody_who_waits_is_examined_all_the_time_and_opens_when_they_look_up(self):
        waiting = ('stranger', 100, True)                           # not recognizable for now
        for _ in range(9):
            before = self.p.liveness.analyze.call_count
            self.look(10, waiting)
            self.assertGreaterEqual(self.p.liveness.analyze.call_count - before, 38)
            self.assertTrue(all(session['direct_local'] for session in self.m.sessions.values()))
        self.assertEqual(self.w.wakes, 1)
        self.assertEqual(self.look(2, self.ALICE), ['alice'])

    def test_the_next_person_may_try_right_after_somebody_failed(self):
        self.p.audit = AuditStore(self.root / 'events.db')
        for gap in (0, .5, 1.5, 3):                                 # seconds without a face in between
            with self.subTest(gap=gap):
                self.look(15)
                self.assertEqual(self.look(5, ('alice', 100, False)), [])       # recognized, never live
                first = self.m.sessions[self.w.active]
                self.look(gap)
                self.assertEqual(self.look(3, ('bob', 110, True)), ['bob'])
                self.assertEqual((first['st']['best_person'], first['state']), ('Alice', 'finished'))

    def test_the_next_in_the_queue_is_seen_the_moment_the_first_one_leaves(self):
        # Bob stood hidden right behind Alice: no picture shows both of them, none shows nobody.
        self.assertEqual(self.look(3, self.ALICE), ['alice'])
        self.assertEqual(self.look(3, ('bob', 120, True)), ['bob'])
        self.assertEqual(self.look(30, ('bob', 120, True)), [])

    def test_a_face_in_view_all_day_keeps_its_history_small(self):
        self.p.audit = AuditStore(self.root / 'events.db')
        self.look(600, self.POSTER)
        with self.p.audit._connection() as con:
            events, details = (con.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0] for table in ('events', 'observations'))
        self.assertEqual(events, 1)
        self.assertLessEqual(details, 64 + 30 * 4)                  # the newest 64, and one lease of 30 seconds

    def test_an_empty_door_area_still_frees_everybody_after_two_seconds(self):
        self.assertEqual(self.look(3, self.ALICE), ['alice'])
        self.look(1.5)
        self.assertEqual(self.look(3, self.ALICE), [])
        self.look(2.5)
        self.assertEqual(self.look(3, self.ALICE), ['alice'])

    def test_a_hiccup_of_the_video_does_not_restart_that_count(self):
        self.assertEqual(self.look(3, self.ALICE), ['alice'])
        for _ in range(2):
            self.look(1.25)
            self.look(.5, video=False)
        self.assertEqual(self.look(3, self.ALICE), ['alice'])


if __name__ == '__main__':
    unittest.main()
